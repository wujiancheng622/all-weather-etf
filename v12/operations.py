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
from .announcements import read,save,scan
from .config import CODES,BASE,digest
from .events import CN
from .gate.account import Account
from .gate.client import GateClient,Refused,Transport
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
    if now.time()>=time(14,30):return {'status':'DEADLINE','orders_sent':0}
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
    with marker.open('x',encoding='utf8') as f:
        json.dump({'date':day,'plan_id':loaded['plan_id'],'at':now.isoformat(),'source':'explicit daily simulation authorization'},f)
    print('DAILY_EXECUTOR_STARTED: simulation v12 '+day,flush=True)
    result=execute(plan,cfg['run_root']/'execution',lambda:g,mode='send',notices=cfg['notices'],
                   admission_check=lambda:authorize(cfg,day,execution=True))
    save(folder/'execution_result.json',result)
    if result['status']=='STOPPED':
        mail(cfg,folder/'alert_execute',day,'STOPPED','执行安全停止。请检查原委托身份、预留及本地报告。',summary=False)
    return {'status':result['status'],'execute_date':day,'report':str(folder/'execution_result.json')}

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
    raw=read(DEFAULT_CONFIG)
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

def dispatch(settings_path,phase,*,now=None):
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
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('phase',choices=['nightly','execute','close','discover','review-alert','status'])
    p.add_argument('--settings',default='runtime/daily_sim/settings.json');a=p.parse_args()
    try:print(json.dumps(dispatch(a.settings,a.phase),ensure_ascii=False))
    except Exception:print('DAILY_OPERATION_STOPPED: inspect private phase report; no exception details or secrets printed');raise SystemExit(1)

if __name__=='__main__':main()
