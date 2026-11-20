"""Same-journal operator continuation, using only an offline fake broker."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_gateway_sim import Sim, Clock, A, DAY
from v12 import operations as daily
from v12.config import digest
from v12.execute import DEFAULT_CONFIG, execute
from v12.gate.order_loop import Stop
from v12.publish import publish


class BuyContinuationTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.cfg={'run_root':root/'runs','plans':root/'plans','notices':root/'notices.json'}
        self.clock=Clock(14,20)
        self.sim=Sim(self.clock,{A:-1000,'512100.SH':-1000})
        self.sim.hold.add(A)
        self.plan=self.sim.plan()
        self.path=self.cfg['plans']/(DAY+'.json')
        publish(self.path,self.plan)
        self.cfg['notices'].write_text(json.dumps(self.sim.notices))
        raw=json.loads(DEFAULT_CONFIG.read_text())
        raw.update(buy_wait_seconds=300,deadline='14:30')
        result=execute(self.path,self.cfg['run_root']/'execution',lambda:self.sim.client(),
                       mode='send',config=raw,now=self.clock.now,sleep=self.clock.sleep,
                       notices=self.sim.notices)
        folder=self.cfg['run_root']/DAY
        folder.mkdir(parents=True)
        (folder/'execution_result.json').write_text(json.dumps(result))
        state_folder=self.cfg['run_root']/'execution'/DAY
        (state_folder/'execution_config.json').write_text(json.dumps(raw))
        self.gate=self.sim.client()
        original=self.gate._call
        def call(method,path,*args,**kwargs):
            if path.startswith('/trading_calendar'):
                return {'calendar':[DAY.replace('-','')]}
            return original(method,path,*args,**kwargs)
        self.gate._call=call
        for name,value in (
            ('authorize',lambda *a,**kw:None),('calendar',lambda *a:[DAY]),
            ('client',lambda *a,**kw:self.gate),('scan',lambda *a,**kw:{'pending':[]}),
            ('current_time',self.clock.now),
        ):
            p=patch.object(daily,name,value)
            p.start();self.addCleanup(p.stop)
        p=patch.object(daily.wallclock,'sleep',self.clock.sleep)
        p.start();self.addCleanup(p.stop)

    def test_continuation_keeps_original_journal_and_does_not_rebuy_completed_leg(self):
        self.sim.hold.remove(A)
        before=len(self.sim.submitted)
        result=daily.continue_buys(self.cfg,self.clock.now(),[A])
        self.assertEqual(result['status'],'COMPLETE')
        self.assertEqual(len(self.sim.submitted),before+1)
        request=self.sim.submitted[-1][1]
        self.assertEqual(request['stock_code'],A)
        self.assertTrue(request['request_id'].endswith(':2'))
        payload=json.loads(Path(result['report']).read_text())
        self.assertEqual(payload['reconciliation']['status'],'RECONCILED')
        self.assertEqual(len(payload['requests']),3)
        with self.assertRaisesRegex(Stop,'already recorded'):
            daily.continue_buys(self.cfg,self.clock.now(),[A])
        self.assertEqual(len(self.sim.submitted),before+1)

    def test_active_original_order_cannot_get_a_second_buy(self):
        original=next(x for x in self.sim.intents.values() if x['security']==A)
        original.update(state='WORKING',fees_confirmed=False)
        count=len(self.sim.submitted)
        with self.assertRaisesRegex(Stop,'unresolved'):
            daily.continue_buys(self.cfg,self.clock.now(),[A])
        self.assertEqual(len(self.sim.submitted),count)

    def test_continuation_does_not_modify_original_configuration_identity(self):
        self.sim.hold.remove(A)
        state_path=self.cfg['run_root']/'execution'/DAY/'execution_state.json'
        before=json.loads(state_path.read_text())['identity']
        daily.continue_buys(self.cfg,self.clock.now(),[A])
        after=json.loads(state_path.read_text())['identity']
        self.assertEqual(before,after)
        snapshot=json.loads((state_path.parent/'execution_config.json').read_text())
        self.assertEqual(digest(snapshot),after['config'])

    def test_explicit_second_continuation_requires_latest_terminal_intent(self):
        cancel_at=self.clock.now()+timedelta(minutes=1)
        def confirm_operator_cancel(seconds):
            self.clock.sleep(seconds)
            if self.clock.now()>=cancel_at:
                for intent in self.sim.intents.values():
                    if intent['state']!='DONE':
                        intent.update(state='DONE',fees_confirmed=True,final_fee_cents=0)
        with patch.object(daily.wallclock,'sleep',confirm_operator_cancel):
            daily.continue_buys(self.cfg,self.clock.now(),[A])
        self.clock.time=self.clock.time.replace(hour=14,minute=40)
        state_path=self.cfg['run_root']/'execution'/DAY/'execution_state.json'
        state=json.loads(state_path.read_text())
        latest=state['requests'][state['legs'][A+'B'][-1]]['intent_id']
        self.sim.hold.remove(A)
        count=len(self.sim.submitted)
        with self.assertRaisesRegex(Stop,'identity differs'):
            daily.continue_buys(self.cfg,self.clock.now(),[A],after_intent='wrong-intent')
        self.assertEqual(len(self.sim.submitted),count)
        result=daily.continue_buys(self.cfg,self.clock.now(),[A],after_intent=latest)
        self.assertEqual(result['status'],'COMPLETE')
        self.assertTrue(self.sim.submitted[-1][1]['request_id'].endswith(':3'))
        self.assertEqual(len(self.sim.submitted),count+1)
        with self.assertRaisesRegex(Stop,'already recorded'):
            daily.continue_buys(self.cfg,self.clock.now(),[A],after_intent=latest)
