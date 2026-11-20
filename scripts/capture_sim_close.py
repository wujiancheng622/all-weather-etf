"""Windows-side close capture for the authorized simulation daily controller.
Uses the existing conservative cash-observation API; never trades or transfers.
"""
from pathlib import Path
from datetime import datetime,time
from decimal import Decimal as D,ROUND_FLOOR
import argparse,json,sqlite3,sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from v12.operations import configuration,authorize,native_path,closing_file,client
from v12.events import CN
from v12.gate.account import Account
from v12.publish import history_bars

def final_close_price(code,day,fetch=history_bars):
    # QMT may retain a zero-volume current-day placeholder even after close.
    # Refresh its history cache before validation; never replace it with a tick.
    rows=fetch(code,day,day,download=True)
    if len(rows)!=1 or str(datetime.fromtimestamp(rows[0]['time']/1000,CN).date())!=day:
        raise ValueError(f'{code}: final daily history missing or dated incorrectly after refresh')
    price=D(str(rows[0]['close']))
    if rows[0]['volume']<=0 or not price.is_finite() or price<=0:
        raise ValueError(f'{code}: final daily history still invalid after refresh (zero volume or invalid close)')
    return price

def economic_state(path):
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
        db.execute("BEGIN")  # compare one consistent read snapshot
        return (db.execute('SELECT strategy_id,cash_cents,asset_type,position_mode,shared_since_day FROM strategies ORDER BY strategy_id').fetchall(),
                db.execute('SELECT security,asset_type,position_mode,owner,sellable,blocked,unassigned_quantity FROM instruments ORDER BY security').fetchall(),
                db.execute("SELECT COUNT(*) FROM intents WHERE state!='DONE'").fetchone()[0],
                db.execute('SELECT strategy_id,security,quantity,cost_cents FROM strategy_positions ORDER BY strategy_id,security').fetchall())

def main():
    p=argparse.ArgumentParser();p.add_argument('--settings',required=True);p.add_argument('--date',required=True);a=p.parse_args()
    now=datetime.now(CN)
    if a.date!=now.date().isoformat() or now.time()<time(15,5):raise ValueError('Wait for a real current-day closing observation after15:05')
    cfg=configuration(a.settings);authorize(cfg,a.date)
    target=closing_file(cfg,a.date);target.parent.mkdir(parents=True,exist_ok=True)
    gate=client(cfg);h=gate.health();assert h['write_ready'] is True,'Broker link must be verified online'
    view=gate.view();account=Account.parse(view)
    assert not gate.intents() and not account.reserved and not account.unsettled
    native=gate._call('GET','/orders?cancelable_only=false',scoped=False)['orders']
    assert all(r.get('order_status') in (53,54,56,57) for r in native)
    if target.exists():
        saved=Account.parse(json.loads(target.read_text(encoding='utf8')))
        assert saved.quantities==account.quantities and saved.cash==account.cash
        print('ALREADY_CAPTURED');return
    gate_root=native_path(cfg['gate_root']);db=gate_root/'data/shared_account.sqlite3'
    sys.path.insert(0,str(gate_root/'src'))
    from qmt_bridge.app.services.shared_account import SharedAccountLedger
    private=json.loads(cfg['credentials_file'].read_text(encoding='utf8'))
    assert db.is_file();before=economic_state(db);assert before[2]==0
    backup=target.parent/('before_observation_'+now.strftime('%H%M%S')+'.sqlite3')
    with sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True) as s,sqlite3.connect(backup) as d:s.backup(d)
    ledger=SharedAccountLedger(db,private['broker_account']);guard=ledger.observation_token()
    assets=gate._call('GET','/assets',scoped=False);received=datetime.now(CN)
    cash=D(str(assets['cash']));assert cash.is_finite() and cash>=0
    ledger.broker_observation(int((cash*100).to_integral_value(rounding=ROUND_FLOOR)),observed_at=received.timestamp(),expected_token=guard,reconciled=False)
    assert economic_state(db)==before
    closing=gate.view();end=Account.parse(closing)
    assert end.cash==account.cash and end.quantities==account.quantities and not gate.intents()
    prices={}
    for code in end.quantities:
        prices[code]=final_close_price(code,a.date)
    assert abs(sum((end.quantities[c]*prices[c] for c in prices),D(0))-end.market_value)<=D('.10')
    with target.open('x',encoding='utf8') as f:json.dump(closing,f,ensure_ascii=False,indent=2)
    print('REAL_CLOSING_REFERENCE_CAPTURED; no cash/share transfer or order')

if __name__=='__main__':main()
