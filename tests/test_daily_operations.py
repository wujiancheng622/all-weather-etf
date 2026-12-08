import json,tempfile,unittest
from pathlib import Path
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from v12 import operations as daily
from v12.config import CODES,BASE,digest
from v12.events import CN
from v12.gate.order_loop import Stop
from v12.execute import NoticeBlocked,execute
from test_gateway_sim import Sim,Clock
from v12.publish import publish

class DailyOperationTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.cfg={'authorization_file':self.root/'auth.json','market_settings':self.root/'market.json',
                  'run_root':self.root/'runs','plans':self.root/'plans','close_root':self.root/'closes',
                  'calendar_valid_through':'2026-12-31','mail':{'enabled':False}}
        self.auth={'kind':'DAILY_SIMULATION','strategy':'v12','gateway':'http://127.0.0.1:8001',
                   'allow_daily_execution':True,'first_execution_date':'2026-11-10',
                   'frozen_digest':digest([CODES,BASE,63,.25,.12,.05,100])}
        self.cfg['authorization_file'].write_text(json.dumps(self.auth))
        self.cfg['market_settings'].write_text(json.dumps({'calendar':['2026-11-09','2026-11-10','2026-11-11']}))

    def test_today_and_deadline_do_not_create_gateway(self):
        with patch.object(daily,'client',side_effect=AssertionError('gateway should not be created')):
            first=daily.run_execution(self.cfg,datetime(2026,11,9,9,5,tzinfo=CN))
            late=daily.run_execution(self.cfg,datetime(2026,11,10,14,55,tzinfo=CN))
        self.assertEqual(first['status'],'BEFORE_FIRST_AUTHORIZED_SESSION')
        self.assertEqual(late['status'],'DEADLINE')

    def test_duplicate_start_cannot_launch_another_executor(self):
        folder=self.cfg['run_root']/'2026-11-10';folder.mkdir(parents=True)
        (folder/'execution_started.json').write_text('{}')
        with patch.object(daily,'client',side_effect=AssertionError('duplicate gateway')):
            r=daily.run_execution(self.cfg,datetime(2026,11,10,9,10,tzinfo=CN))
        self.assertEqual(r['status'],'ALREADY_STARTED_USE_ORIGINAL_JOURNAL')

    def test_prepare_today_rejects_missing_plan_with_prior_execution(self):
        folder=self.cfg['run_root']/'2026-11-10';folder.mkdir(parents=True)
        (folder/'execution_started.json').write_text('{}')
        with patch.object(daily,'client',side_effect=AssertionError('must not connect')):
            with self.assertRaisesRegex(Stop,'prior execution records'):
                daily.prepare_today(self.cfg,datetime(2026,11,10,9,40,tzinfo=CN))

    def test_prepare_today_existing_plan_only_validates_without_replacing(self):
        self.cfg['plans'].mkdir();path=self.cfg['plans']/'2026-11-10.json';path.write_text('immutable')
        with patch.object(daily,'load_plan',return_value={'plan_id':'existing'}),\
             patch.object(daily,'client',side_effect=AssertionError('must not connect')):
            result=daily.prepare_today(self.cfg,datetime(2026,11,10,9,40,tzinfo=CN))
        self.assertEqual(result['status'],'ALREADY_PREPARED')
        self.assertEqual(path.read_text(),'immutable')

    def test_local_status_distinguishes_not_started_running_and_finished(self):
        day='2026-11-10';folder=self.cfg['run_root']/day
        self.assertEqual(daily.execution_status(self.cfg,day)['status'],'NOT_STARTED')
        folder.mkdir(parents=True);(folder/'execution_started.json').write_text('{}')
        with patch.object(daily,'exclusive_run',side_effect=Stop('Another executor owns this run')):
            self.assertEqual(daily.execution_status(self.cfg,day)['status'],'RUNNING')
        (folder/'execution_result.json').write_text('{"status":"COMPLETE"}')
        self.assertEqual(daily.execution_status(self.cfg,day)['status'],'COMPLETE')

    def test_absent_plan_does_not_fall_back_to_first_opening(self):
        fake=SimpleNamespace(_call=lambda *a,**k:{'calendar':['20261110']})
        with patch.object(daily,'client',return_value=fake),patch.object(daily,'execute',side_effect=AssertionError('no plan')),\
             patch.object(daily,'prepare_today',side_effect=Stop('No reconciled close available')):
            with self.assertRaisesRegex(Stop,'No reconciled close'):
                daily.run_execution(self.cfg,datetime(2026,11,10,9,5,tzinfo=CN))

    def test_missing_plan_is_recovered_before_starting_executor(self):
        now=datetime(2026,11,10,9,40,tzinfo=CN)
        fake=SimpleNamespace(_call=lambda *a,**k:{'calendar':['20261110']})
        plan={'plan_id':'recovered-daily-plan','decision_date':'2026-11-09'}
        self.cfg['notices']=self.root/'notices.json'
        with patch.object(daily,'client',return_value=fake),\
             patch.object(daily,'load_plan',side_effect=[None,plan]),\
             patch.object(daily,'prepare_today',return_value={'status':'READY'}) as recover,\
             patch.object(daily,'scan',return_value={'pending':[]}),\
             patch.object(daily,'current_time',return_value=now),\
             patch.object(daily,'execute',return_value={'status':'COMPLETE'}) as run:
            result=daily.run_execution(self.cfg,now)
        self.assertEqual(result['status'],'COMPLETE')
        recover.assert_called_once_with(self.cfg,now)
        self.assertEqual(run.call_count,1)
        marker=json.loads((self.cfg['run_root']/'2026-11-10'/'execution_started.json').read_text())
        self.assertEqual(marker['plan_id'],plan['plan_id'])

    def test_replacement_request_requires_live_capable_executor_and_writes_once(self):
        now=datetime(2026,11,10,14,30,tzinfo=CN)
        day=now.date().isoformat()
        run=self.cfg['run_root']/day
        journal=self.cfg['run_root']/'execution'/day
        original='f'*32
        marker=run/'execution_started.json'
        daily.save(marker,{'date':day,'plan_id':'planned'})
        with patch.object(daily,'execution_status',return_value={'status':'RUNNING'}),\
             patch.object(daily,'client',side_effect=AssertionError('old runner must not submit')):
            with self.assertRaisesRegex(Stop,'does not support'):
                daily.request_simulation_replacement(self.cfg,now,original)

        daily.save(marker,{'date':day,'plan_id':'planned','simulation_replacement':True})
        daily.save(journal/'execution_config.json',daily.read(daily.DEFAULT_CONFIG))
        daily.save(journal/'execution_state.json',{'requests':{
            'original':{'intent_id':original,'request':{'stock_code':'513500.SH'}}}})
        self.cfg['notices']=self.root/'notices.json'
        plan={'plan_id':'planned','sides':{'513500.SH':'SELL'}}
        fake=SimpleNamespace(health=lambda: {'simulation_order_replacement_enabled':True},
            order=lambda i: {'strategy_id':'v12','trade_day':'20261110','security':'513500.SH',
                             'side':'SELL','state':'CANCEL_PENDING'})
        with patch.object(daily,'execution_status',return_value={'status':'RUNNING'}),\
             patch.object(daily,'load_plan',return_value=plan),patch.object(daily,'client',return_value=fake),\
             patch.object(daily,'current_time',return_value=now),patch.object(daily,'check_notices'):
            self.assertEqual(daily.request_simulation_replacement(self.cfg,now,original)['status'],'QUEUED')
            self.assertEqual(daily.request_simulation_replacement(self.cfg,now,original)['status'],'ALREADY_REQUESTED')
        self.assertEqual(daily.read(journal/'simulation_replacements'/(original+'.json')),
                         {'date':day,'plan_id':'planned','original_intent':original})

    def test_replacement_takeover_refuses_live_controller_and_extra_requests(self):
        now=datetime(2026,11,10,14,30,tzinfo=CN)
        day=now.date().isoformat()
        original='f'*32
        run=self.cfg['run_root']/day
        journal=self.cfg['run_root']/'execution'/day
        daily.save(run/'execution_started.json',{'date':day,'plan_id':'plan'})
        raw=daily.read(daily.DEFAULT_CONFIG)
        daily.save(journal/'execution_config.json',raw)
        daily.save(journal/'execution_state.json',
                   {'identity':{'day':day,'strategy':'v12','config':digest(raw),'plan_id':'plan'},
                    'opening':{},'requests':{'parent':{'intent_id':original,'request':{}},
                                             'other':{'intent_id':None,'request':{}}}})
        with patch.object(daily,'client',side_effect=AssertionError('must not contact gateway')),\
             patch.object(daily,'load_plan',return_value={'plan_id':'plan'}),\
             patch.object(daily,'execution_status',return_value={'status':'RUNNING'}) as status:
            with self.assertRaisesRegex(Stop,'must already have stopped'):
                daily.take_over_simulation_replacement(self.cfg,now,original)
            status.return_value={'status':'STARTED_WITHOUT_RUNNING_EXECUTOR'}
            with self.assertRaisesRegex(Stop,'requires exactly one known original intent'):
                daily.take_over_simulation_replacement(self.cfg,now,original)
        self.assertFalse((run/'execution_result.json').exists())

    def test_prior_replacement_review_keeps_both_late_and_zero_fill_rows(self):
        fake=SimpleNamespace(health=lambda: {'simulation_replacement_rollover_version':1},
            simulation_replacement_review=lambda d, *, reconcile: {'event_day':d,'orders':[
                {'security':'513500.SH','side':'SELL','late_original_filled':100,'replacement_filled':300},
                {'security':'511260.SH','side':'BUY','late_original_filled':0,'replacement_filled':100}]})
        rows=daily.review_previous_replacements(self.cfg,fake,'2026-11-11','2026-11-10')
        self.assertEqual([row['late_original_filled'] for row in rows],[100,0])

    def test_replacement_close_reconstruction_uses_all_confirmed_fills(self):
        today='2026-11-10'
        prior='2026-11-09'
        now=datetime(2026,11,10,9,20,tzinfo=CN)
        sim=Sim(Clock(),{})
        code='513500.SH'
        expected=sim.q.copy()
        sim.q[code]-=200
        initial_cash=sim.cash
        sim.cash+=990
        records={}
        details={}
        trades=[]
        for rid,iid in [('parent','p'),('replacement','r')]:
            records[rid]={'intent_id':iid,'refused':None,'request':{'stock_code':code,
                'direction':24,'volume':100,'limit_price':'5'}}
            details[iid]={'intent_id':iid,'strategy_id':'v12','request_id':rid,'trade_day':'20261109',
                          'state':'DONE','filled':100,'fees_confirmed':True,'final_fee_cents':500}
            trades.append({'intent_id':iid,'order_id':iid,'traded_id':iid,
                           'traded_volume':100,'traded_amount':'500','commission':5})
        daily.save(self.cfg['run_root']/'execution'/prior/'execution_state.json',
                   {'opening':{'quantities':expected,'cash_plus_receivable':str(initial_cash)},
                    'requests':records})
        pair={'original_intent_id':'p','replacement_intent_id':'r','original_state':'DONE','replacement_state':'DONE'}
        gateway=SimpleNamespace(events=lambda d:{'trades':trades if d=='20261109' else [],'orders':[]},
                                intents=lambda:[],view=sim.view,order=lambda i:details[i],
                                _call=lambda method,path,**kwargs:{path[1:]:[]})
        with patch.object(daily,'review_previous_replacements',return_value=[pair]),\
             patch.object(daily,'current_time',return_value=now):
            view, observed=daily.reconstruct_after_replacement(self.cfg,gateway,today,prior)
        self.assertEqual(observed,now)
        self.assertEqual(next(x['quantity'] for x in view['positions'] if x['security']==code),expected[code]-200)
        self.assertEqual(daily.read(self.cfg['run_root']/today/'reconstructed_replacement_close.json')
                         ['reconciliation']['status'],'RECONCILED')

    def test_unconfirmed_future_calendar_is_not_guessed(self):
        with self.assertRaisesRegex(Stop,'expired'):daily.calendar(self.cfg,'2027-01-04')
        with self.assertRaisesRegex(Stop,'No confirmed next'):daily.next_session(['2026-12-31'],'2026-12-31')

    def test_closing_reconciliation_queries_original_requests_without_new_orders(self):
        clock=Clock();sim=Sim(clock,{"510300.SH":-2000})
        self.cfg['plans'].mkdir();path=self.cfg['plans']/'2026-11-05.json';publish(path,sim.plan())
        execute(path,self.cfg['run_root']/'execution',lambda:sim.client(),mode='send',notices=sim.notices,
                now=clock.now,sleep=clock.sleep)
        count=len(sim.submitted);clock.time=clock.time.replace(hour=15,minute=5)
        with patch.object(daily,'client',return_value=sim.client()):
            r=daily.settle_existing_orders(self.cfg,'2026-11-05',clock.now())
        self.assertEqual(r['status'],'ORIGINAL_ORDERS_RECONCILED')
        self.assertEqual(r['new_orders'],0);self.assertEqual(len(sim.submitted),count)

    def test_nightly_and_closing_cannot_run_early(self):
        with patch.object(daily,'capture_close',side_effect=AssertionError('no early capture')):
            self.assertEqual(daily.nightly(self.cfg,datetime(2026,11,9,16,59,tzinfo=CN))['status'],'WAIT_UNTIL_1700')
            self.assertEqual(daily.close_day(self.cfg,datetime(2026,11,9,14,59,tzinfo=CN))['status'],'WAIT_FOR_CLOSE')

    def test_closing_uses_saved_settings_after_default_changes(self):
        clock=Clock();sim=Sim(clock,{"510300.SH":-2000})
        self.cfg['plans'].mkdir();path=self.cfg['plans']/'2026-11-05.json';publish(path,sim.plan())
        raw=json.loads(daily.DEFAULT_CONFIG.read_text());raw['buy_wait_seconds']=300
        execute(path,self.cfg['run_root']/'execution',lambda:sim.client(),mode='send',notices=sim.notices,
                now=clock.now,sleep=clock.sleep,config=raw)
        snapshot=self.cfg['run_root']/'execution'/'2026-11-05'/'execution_config.json'
        snapshot.write_text(json.dumps(raw))
        clock.time=clock.time.replace(hour=15,minute=5)
        with patch.object(daily,'client',return_value=sim.client()):
            result=daily.settle_existing_orders(self.cfg,'2026-11-05',clock.now())
        self.assertEqual(result['status'],'ORIGINAL_ORDERS_RECONCILED')
        self.assertEqual(result['new_orders'],0)

    def test_revoked_or_changed_authorization_stops_before_gateway(self):
        self.auth['allow_daily_execution']=False;self.cfg['authorization_file'].write_text(json.dumps(self.auth))
        with self.assertRaises(NoticeBlocked):daily.authorize(self.cfg,'2026-11-10',execution=True)

    def test_admission_callback_is_checked_before_gateway_creation(self):
        clock=Clock();sim=Sim(clock,{});path=self.root/'plan.json';publish(path,sim.plan())
        def stop():raise NoticeBlocked('SIM_AUTOMATION_AUTHORIZATION_BLOCKED')
        with self.assertRaises(NoticeBlocked):
            execute(path,self.root/'out',lambda:self.fail('gateway created'),mode='send',
                    notices=sim.notices,now=clock.now,admission_check=stop)
        self.assertFalse(sim.submitted)

    def test_revocation_after_first_submit_stops_further_orders_and_keeps_journal(self):
        clock=Clock();sim=Sim(clock,{"510300.SH":-2000,"513100.SH":-2000})
        path=self.root/'revoke_plan.json';publish(path,sim.plan())
        allowed=[True];original=sim.open
        def call(req,timeout):
            answer=original(req,timeout)
            if req.method=='POST' and req.full_url.endswith('/orders'):allowed[0]=False
            return answer
        def admit():
            if not allowed[0]:raise NoticeBlocked('SIM_AUTOMATION_AUTHORIZATION_BLOCKED')
        sim.open=call
        with self.assertRaises(NoticeBlocked):
            execute(path,self.root/'revoke_run',lambda:sim.client(),mode='send',
                    notices=sim.notices,now=clock.now,sleep=clock.sleep,admission_check=admit)
        self.assertEqual(len(sim.submitted),1)
        self.assertTrue((self.root/'revoke_run'/'2026-11-05'/'execution_state.json').exists())

    def test_nightly_uses_times_after_discovery_and_preparation(self):
        self.cfg['notices']=self.root/'notices.json'
        close=self.root/'close.json';close.write_text('{}')
        start=datetime(2026,11,9,18,0,0,tzinfo=CN)
        after_scan=datetime(2026,11,9,18,0,6,tzinfo=CN)
        after_data=datetime(2026,11,9,18,0,9,tzinfo=CN)
        observed=datetime(2026,11,9,18,0,5,tzinfo=CN)
        def prepare(*args,now,**kwargs):self.assertGreaterEqual(now,observed)
        def build(*args):
            self.assertEqual(args[-1],after_data)
            return {'plan_id':'offline-clock-receipt','sides':{}}
        with patch.object(daily,'capture_close',return_value=close),\
             patch.object(daily,'close_day',return_value={'status':'CLOSE_RECONCILED'}),\
             patch.object(daily,'scan',return_value={'pending':{},'observed_at':observed.isoformat()}),\
             patch.object(daily,'current_time',side_effect=[after_scan,after_data]),\
             patch.object(daily,'prepare_market',side_effect=prepare),\
             patch.object(daily,'build_plan',side_effect=build),patch.object(daily,'publish'):
            result=daily.nightly(self.cfg,start)
        self.assertEqual(result['status'],'READY')

    def test_nightly_cannot_use_cached_close_when_order_reconciliation_fails(self):
        with patch.object(daily,'close_day',side_effect=Stop('closing unresolved')),\
             patch.object(daily,'prepare_market',side_effect=AssertionError('must not prepare')):
            with self.assertRaisesRegex(Stop,'closing unresolved'):
                daily.nightly(self.cfg,datetime(2026,11,9,18,0,tzinfo=CN))

if __name__=='__main__':unittest.main()
