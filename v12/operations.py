"""Daily simulation operations using the frozen planner and executor.

Three explicit phases, no account transfers/adoption, no real gateway, no
parameter search. A local scheduler invokes these commands; normal halts stay
inside the existing order loop. Credentials and journals stay outside Git.
"""
from datetime import datetime,time
from pathlib import Path
from decimal import Decimal as D
import argparse,json,os,shutil,subprocess,traceback
import time as wallclock
from dataclasses import replace
from .announcements import read,save,scan
from .config import CODES,BASE,digest
from .events import CN
from .gate.account import Account
from .gate.client import GateClient,Refused,Transport,is_terminal
from .gate.order_loop import Stop,exclusive_run,StateFile,OrderLoop
from .execute import execute,check_health,NoticeBlocked,Planner,Settings,DEFAULT_CONFIG
from . import report
from .publish import prepare_market,build_plan,publish,load_plan
from .report import notify
from .sessions import checked_calendar

ROOT=Path(__file__).resolve().parents[1]

def current_time():return datetime.now(CN)

def native_path(value):
    value=str(value)
    if os.name!='nt' and len(value)>2 and value[1]==':':
        value='/mnt/'+value[0].lower()+value[2:].replace('\\','/')
    elif os.name=='nt' and value.startswith('/mnt/') and len(value)>7:
        value=value[5].upper()+':/'+value[7:]
    p=Path(value)
    return p if p.is_absolute() else ROOT/p

def windows_path(value):
    p=native_path(value)
    if os.name=='nt':return str(p)
    return subprocess.check_output(['wslpath','-w',str(p)],text=True).strip()

def configuration(path):
    cfg=read(native_path(path))
    for key in ('authorization_file','credentials_file','market_settings','notices','run_root','plans','close_root'):
        cfg[key]=native_path(cfg[key])
    cfg['mail']=dict(cfg['mail']);cfg['mail']['env_file']=str(native_path(cfg['mail']['env_file']))
    return cfg

def authorize(cfg,day,*,execution=False):
    a=read(cfg['authorization_file'])
    if (a.get('kind')!='DAILY_SIMULATION' or a.get('strategy')!='v12'
            or a.get('gateway')!='http://127.0.0.1:8001' or a.get('allow_daily_execution') is not True
            or a.get('frozen_digest')!=digest([CODES,BASE,63,.25,.12,.05,100])):
        raise NoticeBlocked('SIM_AUTOMATION_AUTHORIZATION_BLOCKED')
    if execution and day<a['first_execution_date']:
        raise NoticeBlocked('DAILY_EXECUTION_NOT_YET_AUTHORIZED')
    return a

def calendar(cfg,day):
    dates=checked_calendar(read(cfg['market_settings'])['calendar'])
    if day>cfg['calendar_valid_through']:raise Stop('Confirmed trading calendar expired; review official next-year schedule')
    return dates

def client(cfg,*,write=False):
    c=read(cfg['credentials_file'])
    if c.get('gateway')!='http://127.0.0.1:8001' or c.get('strategy_id')!='v12':
        raise Stop('Simulation identity differs from the approved account')
    g=GateClient(c['gateway'],c['strategy_id'],c['token'],write=write)
    h=g.health();check_health(g,write)
    normalized=lambda p:str(p).replace('\\','/').lower().rstrip('/')
    if normalized(h.get('server_package_dir',''))!=normalized(cfg['expected_server_package_dir']):
        raise Stop('Simulation QMT deployment path changed; verify account identity before execution')
    positions=g.positions()
    if not positions or any(p.get('account_id')!=c['broker_account'] for p in positions):
        raise Stop('Native broker identity does not match the approved simulation account')
    return g

def mail(cfg,folder,day,status,message,*,summary=True,payload=None,error=True):
    data=dict(payload or {},execute_date=day,status=status,mode='daily-simulation',message=message)
    settings=dict(cfg['mail'],summary_enabled=summary,error_enabled=error)
    result=notify(folder,data,settings)
    if result=='UNCONFIRMED':raise Stop('Notification delivery unconfirmed; inspect the private mail marker')
    return result

def next_session(dates,day):
    i=dates.index(day)
    if i+1>=len(dates):raise Stop('No confirmed next trading session; do not guess a weekday')
    return dates[i+1]

def closing_file(cfg,day):return cfg['close_root']/day/'closing_view.json'

def capture_close(cfg,day):
    path=closing_file(cfg,day)
    if path.exists():
        v=read(path);stamp=datetime.fromtimestamp(v['broker_observation_at'],CN)
        if stamp.date().isoformat()!=day or stamp.time()<time(15,5):raise Stop('Invalid saved closing observation')
        return path
    script=ROOT/'scripts/capture_sim_close.py'
    cmd=[str(native_path(cfg['windows_python'])),'-B',windows_path(script),'--settings',windows_path(cfg['_settings_path']),'--date',day]
    answer=subprocess.run(cmd,capture_output=True,text=True,encoding='utf8',errors='replace')
    log=cfg['run_root']/day/'close_operator.log';log.parent.mkdir(parents=True,exist_ok=True)
    log.write_text(answer.stdout+'\n'+answer.stderr,encoding='utf8')
    if answer.returncode or not path.exists():raise Stop('Closing snapshot capture failed; inspect close_operator.log')
    return path

def nightly(cfg,now):
    day=now.date().isoformat();dates=calendar(cfg,day)
    if day not in dates:return {'status':'NON_TRADING_DAY'}
    if now.time()<time(17):return {'status':'WAIT_UNTIL_1700','orders_sent':0}
    tomorrow=next_session(dates,day);authorize(cfg,tomorrow)
    plan_path=cfg['plans']/(tomorrow+'.json')
    if plan_path.exists():
        load_plan(plan_path,tomorrow)
        return {'status':'ALREADY_PREPARED','execute_date':tomorrow,'plan':str(plan_path)}
    close_day(cfg,now) # A cached view must not bypass unresolved closing checks.
    close=capture_close(cfg,day)
    state=scan(cfg['notices'],day,'2026-11-04')
    if state['pending']:
        items=[p['item'].get('title',p['id']) for p in state['pending'].values()]
        raise NoticeBlocked('Announcements require review: '+'; '.join(items[:12]))
    # A failed/preliminary attempt never overwrites the input directory for a
    # successful published plan. Each attempt gets its own temporary revision.
    inputs=cfg['run_root']/day/('inputs_'+now.strftime('%H%M%S'))
    prepare_market(read(cfg['market_settings']),state,tomorrow,inputs,now=current_time())
    plan=build_plan(inputs,state,read(close),current_time())
    publish(plan_path,plan)
    save(cfg['run_root']/day/'nightly_result.json',{'status':'READY','execute_date':tomorrow,'plan_id':plan['plan_id'],'inputs':str(inputs),'plan':str(plan_path)})
    return {'status':'READY','execute_date':tomorrow,'plan':str(plan_path),'trade_intents':{c:s for c,s in plan['sides'].items() if s!='HOLD'}}

def run_execution(cfg,now):
    day=now.date().isoformat();approval=authorize(cfg,day)
    if day<approval['first_execution_date']:return {'status':'BEFORE_FIRST_AUTHORIZED_SESSION','orders_sent':0}
    dates=calendar(cfg,day)
    if day not in dates:return {'status':'NON_TRADING_DAY'}
    if now.time()>=Settings.load(read(DEFAULT_CONFIG)).deadline:return {'status':'DEADLINE','orders_sent':0}
    folder=cfg['run_root']/day;folder.mkdir(parents=True,exist_ok=True)
    marker=folder/'execution_started.json'
    if marker.exists():return {'status':'ALREADY_STARTED_USE_ORIGINAL_JOURNAL','date':day}
    g=client(cfg,write=True)
    actual=g._call('GET',f'/trading_calendar?market=SH&start_time={day.replace("-","")}&end_time={day.replace("-","")}',scoped=False)
    if day.replace('-','') not in actual.get('calendar',[]):raise Stop('QMT does not confirm today as a trading session')
    plan=cfg['plans']/(day+'.json');loaded=load_plan(plan,day)
    if loaded is None:raise Stop('No published daily plan; do not reuse the first-opening plan')
    # Catch changes since the prior evening. Pending or changed economic terms
    # block execution rather than silently recalculating today's fixed target.
    state=scan(cfg['notices'],loaded['decision_date'],'2026-11-04')
    if state['pending']:raise NoticeBlocked('Morning announcement review pending; no daily orders sent')
    execution_config=cfg['run_root']/'execution'/day/'execution_config.json'
    raw=read(execution_config) if execution_config.exists() else read(DEFAULT_CONFIG)
    Settings.load(raw)
    save(execution_config,raw)
    with marker.open('x',encoding='utf8') as f:
        json.dump({'date':day,'plan_id':loaded['plan_id'],'at':now.isoformat(),'source':'explicit daily simulation authorization'},f)
    print('DAILY_EXECUTOR_STARTED: simulation v12 '+day,flush=True)
    result=execute(plan,cfg['run_root']/'execution',lambda:g,mode='send',notices=cfg['notices'],config=raw,
                   admission_check=lambda:authorize(cfg,day,execution=True))
    save(folder/'execution_result.json',result)
    if result['status']=='STOPPED':
        mail(cfg,folder/'alert_execute',day,'STOPPED','执行安全停止。请检查原委托身份、预留及本地报告。',summary=False)
    return {'status':result['status'],'execute_date':day,'report':str(folder/'execution_result.json')}

def continue_buys(cfg,now,codes,after_intent=None):
    """Explicit operator continuation of confirmed terminal buys in the same journal."""
    day=now.date().isoformat()
    authorize(cfg,day,execution=True)
    if not codes or len(set(codes))!=len(codes):raise Stop('Explicit unique buy codes required')
    if day not in calendar(cfg,day):return {'status':'NON_TRADING_DAY'}
    settings=Settings.load(read(DEFAULT_CONFIG))
    if now.time()>=settings.deadline:return {'status':'DEADLINE','orders_sent':0}
    folder=cfg['run_root']/day
    state_folder=cfg['run_root']/'execution'/day
    plan=load_plan(cfg['plans']/(day+'.json'),day)
    if plan is None:raise Stop('Original daily plan required')
    approval=folder/('buy_continuation.json' if after_intent is None
                     else 'buy_continuation-after-'+digest(after_intent)[:24]+'.json')
    with exclusive_run(state_folder):
        if approval.exists():raise Stop('Continuation already recorded; inspect original journal')
        payload=read(folder/'execution_result.json')
        if payload.get('status')!='INCOMPLETE' or payload.get('plan_id')!=plan['plan_id']:
            raise Stop('Continuation requires the original incomplete daily result')
        for code in codes:
            leg=payload['legs'].get(code+'B',{})
            if plan['sides'].get(code)!='BUY' or leg.get('status')!='INCOMPLETE':
                raise Stop('Continuation code is not an incomplete planned buy')
        raw=read(state_folder/'execution_config.json')
        state=StateFile(state_folder/'execution_state.json',dict(
            day=day,strategy='v12',plan_id=plan['plan_id'],config=digest(raw)))
        if after_intent is not None:
            if len(codes)!=1 or not isinstance(after_intent,str):
                raise Stop('Explicit repricing must identify one original buy intent')
            attempts=state.data['legs'].get(codes[0]+'B',[])
            if not attempts or state.data['requests'][attempts[-1]].get('intent_id')!=after_intent:
                raise Stop('Repricing identity differs from the last original buy')
        g=client(cfg,write=True)
        qmt_day=day.replace('-','')
        if qmt_day not in g._call('GET',f'/trading_calendar?market=SH&start_time={qmt_day}&end_time={qmt_day}',scoped=False).get('calendar',[]):
            raise Stop('QMT does not confirm today as a trading session')
        current=scan(cfg['notices'],plan['decision_date'],'2026-11-04')
        if current['pending']:raise NoticeBlocked('Announcement review pending')
        from .execute import check_notices
        def admission(request=None):
            authorize(cfg,day,execution=True)
            check_notices(cfg['notices'],plan,current_time)
        admission()
        checker=OrderLoop(g,state,None,now=current_time,sleep=wallclock.sleep)
        for entry in state.data['requests'].values():
            if entry['refused']:continue
            if not entry.get('intent_id') or not is_terminal(checker.refresh(entry) or {}):
                raise Stop('Original order is unresolved; continuation refused')
        if g.intents():raise Stop('Strategy still has unsettled intents; continuation refused')
        planner=Planner(g,plan,replace(Settings.load(raw),
                        deadline=settings.deadline,buy_wait_seconds=None,
                        buy_price_reference=settings.buy_price_reference),current_time)
        account=planner.account()
        payload['requests']=state.data['requests']
        report.reconcile(payload,g.trades())
        report.closing_check(state.data['opening'],account,payload['rows'])
        planner.shares=account.quantities.copy()
        legs=[leg for leg in planner.legs() if leg.side=='BUY' and leg.code in codes]
        save(folder/('execution_before_'+approval.stem+'.json'),payload)
        save(approval,dict(date=day,plan_id=plan['plan_id'],codes=codes,
                          authorized_at=now.isoformat(),deadline=settings.deadline.isoformat(),
                          after_intent=after_intent,buy_price_reference=settings.buy_price_reference,
                          source='User explicitly requested same-day buy continuation and extended waiting'))
        payload['status']='RUNNING'
        save(folder/'execution_result.json',payload)
        print('DAILY_BUY_CONTINUATION_STARTED: simulation v12 '+day,flush=True)
        try:
            results=OrderLoop(g,state,planner.make_request,now=current_time,sleep=wallclock.sleep,
                retry_seconds=settings.qdii_poll_seconds,quote_age=settings.quote_max_age_seconds,
                cancel_check=planner.cancel_check,submit_check=admission,shared_positions=True).run(legs)
            for key,r in results.items():
                payload['legs'][key]=dict(code=r.leg.code,side='BUY',reference_quantity=r.leg.quantity,
                    requested=r.requested,filled=r.filled,status=r.status,reason=r.reason,intents=r.intents)
            payload['requests']=state.data['requests']
            report.reconcile(payload,g.trades())
            end=planner.account()
            payload['reconciliation']=report.closing_check(state.data['opening'],end,payload['rows'])
            payload['strategy_cash']=str(end.cash)
            marks,sources=planner.marks(end)
            payload['marked_equity']=str(end.cash+end.receivable+sum(marks.values()))
            payload['position_deviation']={c:dict(shares=end.quantities[c],actual_yuan=str(v),
                target_yuan=str(planner.goals[c]),actual_minus_target_yuan=str(v-planner.goals[c]),
                valuation=sources[c]) for c,v in marks.items()}
            payload['cash_floor_shortfall']=str(max(D(0),D(str(plan['cash_weight']))*max(end.nav,D(payload['marked_equity']))-end.available))
            payload['deviation_shares']={c:str(planner.goals[c]/planner.reference[c]-q) for c,q in end.quantities.items()}
            payload['status']='COMPLETE' if all(x['status'] in ('FILLED','SATISFIED') for x in payload['legs'].values()) else 'INCOMPLETE'
            if any(x['status']=='UNRESOLVED' for x in payload['legs'].values()):payload['status']='STOPPED'
        except Exception:
            payload['status']='STOPPED'
            payload['requests']=state.data['requests']
            save(folder/'execution_result.json',payload)
            raise
        save(folder/'execution_result.json',payload)
        save(folder/'execute_status.json',dict(status=payload['status'],execute_date=day))
        if payload['status']=='STOPPED':
            mail(cfg,folder/'alert_continue-buy',day,'STOPPED','补仓委托状态未确认，请检查原委托与预留。',summary=False)
        return {'status':payload['status'],'execute_date':day,'report':str(folder/'execution_result.json')}


def close_day(cfg,now):
    day=now.date().isoformat();dates=calendar(cfg,day)
    if day not in dates:return {'status':'NON_TRADING_DAY'}
    if now.time()<time(15,5):return {'status':'WAIT_FOR_CLOSE','orders_sent':0}
    settlement=settle_existing_orders(cfg,day,now)
    if settlement is None and day>=read(cfg['authorization_file'])['first_execution_date']:
        today_plan=load_plan(cfg['plans']/(day+'.json'),day)
        if today_plan is None:raise Stop('No daily plan/journal to prove unchanged closing funds; review required')
        Planner(client(cfg),today_plan,Settings.load(read(DEFAULT_CONFIG)),current_time).preflight()
    path=capture_close(cfg,day);view=read(path)
    execution=cfg['run_root']/day/'execution_result.json'
    payload=read(execution) if execution.exists() else {}
    status=payload.get('status','CLOSING_RECONCILED')
    if (cfg['run_root']/day/'execution_started.json').exists() and not execution.exists():
        raise Stop('Daily executor did not finish; reconcile its original journal before continuing')
    if not execution.exists() and day>=read(cfg['authorization_file'])['first_execution_date']:
        status='NOT_STARTED'
    quantities={p['security']:p['quantity'] for p in view['positions'] if p['quantity']}
    nav=D(view['accounting_cash'])+D(view['market_value'])+D(view['dividend_receivable'])
    summary='收盘对账完成。\n收盘净资产：'+str(nav)+'元；现金：'+view['accounting_cash']+'元。\n持仓：'+str(quantities)+'\n执行结果：'+status
    if status=='NOT_STARTED':summary+='\n未发现当日自动执行记录，请检查电脑、Codex及定时任务在开盘前是否运行。'
    if status=='INCOMPLETE':summary+='\n存在未完成目标：未成交买入资金保留，未成交卖出持仓保留；不挪用其他资产额度。'
    mail(cfg,cfg['run_root']/day/'summary',day,status,summary,payload=payload,error=False)
    return {'status':'CLOSE_RECONCILED','execution_status':status,'settlement':settlement,
            'closing_view':str(path),'mail_summary':'SENT_OR_ALREADY_RECORDED'}

def settle_existing_orders(cfg,day,now,*,clock=None,sleep=None):
    """Reconcile original daily requests at close, never create an order."""
    path=cfg['run_root']/'execution'/day/'execution_state.json'
    if not path.exists():return None
    plan=load_plan(cfg['plans']/(day+'.json'),day)
    if plan is None:raise Stop('Original plan missing for closing reconciliation')
    execution_config=path.parent/'execution_config.json'
    raw=read(execution_config) if execution_config.exists() else read(DEFAULT_CONFIG)
    identity=dict(day=day,strategy='v12',plan_id=plan['plan_id'],config=digest(raw))
    state=StateFile(path,identity);g=client(cfg,write=True)
    def deny_submit(request):raise Stop('Closing reconciliation cannot submit a new order')
    g.submit=deny_submit
    clock=clock or current_time;sleep=sleep or wallclock.sleep
    planner=Planner(g,plan,Settings.load(raw),clock)
    with exclusive_run(path.parent):
        OrderLoop(g,state,None,now=clock,sleep=sleep,
                  cancel_check=planner.cancel_check).drain(datetime.combine(now.date(),time(14,30),CN))
        account=planner.account()
        if g.intents() or account.reserved or account.unsettled:raise Stop('Closing orders remain unresolved')
        payload={'requests':state.data['requests']};report.reconcile(payload,g.trades())
        check=report.closing_check(state.data['opening'],account,payload['rows'])
    result={'status':'ORIGINAL_ORDERS_RECONCILED','requests':len(state.data['requests']),'new_orders':0,'reconciliation':check}
    save(cfg['run_root']/day/'settlement_result.json',result)
    return result

def discover(cfg,now):
    day=now.date().isoformat();dates=calendar(cfg,day)
    if day not in dates:return {'status':'NON_TRADING_DAY'}
    reference=day if now.time()>=time(17) else dates[dates.index(day)-1]
    state=scan(cfg['notices'],reference,'2026-11-04')
    pending=[dict(revision=r,**p) for r,p in state['pending'].items()]
    return {'status':'REVIEW_PENDING' if pending else 'DISCOVERY_COMPLETE',
            'reference_date':reference,'entries':len(state['entries']),'pending':pending}

def review_alert(cfg,now):
    state=read(cfg['notices']);day=now.date().isoformat()
    pending=state.get('pending',{})
    if not pending:return {'status':'NO_REVIEW_REQUIRED'}
    brief_file=cfg['notices'].parent/'review_brief.json'
    briefs=read(brief_file) if brief_file.exists() else {}
    rows=[]
    for revision,item in pending.items():
        raw=item['item']
        detail='审核编号：'+revision+'\n标的：'+raw['code']+'\n事项：'+str(raw.get('title',raw.get('kind')))+'\n来源：'+raw['source']
        brief=briefs.get(revision,{})
        for key,label in [('reason','需要决定的原因'),('proposal','建议处理'),('impact','对计划/账户的影响'),('official_source','已核对原文')]:
            if brief.get(key):detail+='\n'+label+'：'+str(brief[key])
        rows.append(detail)
    message='以下新增事项需要确认，相关计划保持阻塞，不会擅自交易。\n\n'+'\n\n'.join(rows)+'\n\n请在原对话回复审核编号及决定；核对官方条款后再恢复。'
    folder='alert_review_'+digest(sorted(pending))[:12]
    mail(cfg,cfg['run_root']/day/folder,day,'STOPPED',message,summary=False)
    return {'status':'REVIEW_REQUIRED','items':len(pending),'mail':'SENT_OR_ALREADY_RECORDED'}

def execution_status(cfg,day):
    folder=cfg['run_root']/day
    if (folder/'execution_result.json').exists():
        result=read(folder/'execution_result.json')
        return {'status':result['status'],'date':day,'report':str(folder/'execution_result.json')}
    if not (folder/'execution_started.json').exists():return {'status':'NOT_STARTED','date':day}
    try:
        with exclusive_run(cfg['run_root']/'execution'/day):
            return {'status':'STARTED_WITHOUT_RUNNING_EXECUTOR','date':day,'requires_review':True}
    except Stop as exc:
        if str(exc)=='Another executor owns this run':return {'status':'RUNNING','date':day}
        raise

def dispatch(settings_path,phase,*,now=None,codes=None,after_intent=None):
    cfg=configuration(settings_path);cfg['_settings_path']=str(native_path(settings_path))
    now=now or datetime.now(CN);day=now.date().isoformat()
    if phase=='status':return execution_status(cfg,day)
    authorize(cfg,day)
    if cfg.get('announcement_proxy'):
        os.environ['HTTPS_PROXY']=cfg['announcement_proxy'];os.environ['HTTP_PROXY']=cfg['announcement_proxy']
    try:
        with exclusive_run(cfg['run_root']/'controllers'/(day+'-'+phase)):
            if phase=='nightly':result=nightly(cfg,now)
            elif phase=='execute':result=run_execution(cfg,now)
            elif phase=='close':result=close_day(cfg,now)
            elif phase=='discover':result=discover(cfg,now)
            elif phase=='review-alert':result=review_alert(cfg,now)
            elif phase=='continue-buy':result=continue_buys(cfg,now,codes,after_intent)
            else:raise ValueError('Explicit phase required')
            save(cfg['run_root']/day/(phase+'_status.json'),result)
            return result
    except Exception as exc:
        if isinstance(exc,Stop) and str(exc)=='Another executor owns this run':
            return {'status':'ALREADY_RUNNING','phase':phase}
        text=str(exc) if isinstance(exc,(Stop,NoticeBlocked,ValueError,Refused,Transport)) else type(exc).__name__
        folder=cfg['run_root']/day;folder.mkdir(parents=True,exist_ok=True)
        (folder/(phase+'_error.log')).write_text(traceback.format_exc(),encoding='utf8')
        result={'status':'STOPPED','phase':phase,'date':day,'reason':text,'new_plan_or_order_requires_review':True}
        save(folder/(phase+'_status.json'),result)
        pending=[]
        journal=cfg['run_root']/'execution'/day/'execution_state.json'
        if journal.exists():
            try:
                for rid,entry in read(journal)['requests'].items():
                    last=entry.get('last') or {}
                    if not (last.get('state')=='DONE' and (last.get('filled')==0 or last.get('fees_confirmed') is True)):
                        request=entry['request'];pending.append(str(request['stock_code'])+' '+str(request['volume'])+'份；请求编号 '+rid+'；本地状态 '+str(last.get('state','待确认')))
            except (OSError,ValueError,KeyError,TypeError):pending=['本地委托状态暂不可读，请保留原文件核对。']
        message='交易日：'+day+'；阶段：'+phase+'\n原因：'+text
        if pending:message+='\n以下仅为本地最后记录，实时结果待核实；预留不得自行释放：\n'+'\n'.join(pending)
        message+='\n请在原对话给出决定；系统不会擅自跳过审核或换号重发。'
        mail(cfg,folder/('alert_'+phase),day,'STOPPED',message,summary=False)
        raise

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('phase',choices=['nightly','execute','close','discover','review-alert','status','continue-buy'])
    p.add_argument('--settings',default='runtime/daily_sim/settings.json');p.add_argument('--codes',nargs='+')
    p.add_argument('--after-intent');a=p.parse_args()
    try:print(json.dumps(dispatch(a.settings,a.phase,codes=a.codes,after_intent=a.after_intent),ensure_ascii=False))
    except Exception:print('DAILY_OPERATION_STOPPED: inspect private phase report; no exception details or secrets printed');raise SystemExit(1)

if __name__=='__main__':main()
