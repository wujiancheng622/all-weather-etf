"""Exercise the real close entry with a shared view and a temporary v1 ledger."""
import json
import socket
import sqlite3
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from qmt_bridge.app.services.shared_account import SharedAccountLedger, OpeningHolding
from scripts import capture_sim_close as capture
from v12.events import CN


@pytest.fixture
def closing(monkeypatch, tmp_path):
    now=datetime.now(CN).replace(hour=15,minute=20,second=0,microsecond=0)
    started=time.monotonic()
    monkeypatch.setattr(time,"time",lambda:now.timestamp()+time.monotonic()-started)
    def no_network(*args,**kwargs):
        raise AssertionError("offline close test attempted a real connection")
    monkeypatch.setattr(socket,"create_connection",no_network)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(capture,"datetime",Clock)
    root=tmp_path/"gate"
    path=root/"data"/"shared_account.sqlite3"
    book=SharedAccountLedger(path,"closing-test")
    code="510300.SH"
    native=[dict(account_id="closing-test",stock_code=code,volume=1000,can_use_volume=1000)]
    book.initialize({"v12":1000000,"other":1000000},3000000,
                    (OpeningHolding(code,"v12",1000,1000,"ETF"),),
                    observed_at=now.timestamp()-2,trading_enabled=True)
    book.enable_shared_strategy("v12",[code],{code:dict(quantity=1000,cost_cents=300000,source="fixture")},
                                native,"shared close fixture")
    book.enable_shared_strategy("other",[code],{},native,"second shared holder")
    day=now.strftime("%Y%m%d")
    book.reserve("other","buy",code,"BUY",2000,400,500,intent_id="buy",trade_day=day)
    book.claim_dispatch("buy")
    book.bind_child("buy",day,"SH","buy",2000)
    book.fill(day,"SH","buy","fill",2000,640000)
    book.observe_child(day,"SH","buy",56,2000)
    book.mark_send_complete("buy",full_child_set_verified=True)
    book.settle("buy",500)
    class Gate:
        views=0
        def health(self):
            return {"write_ready":True}
        def view(self):
            self.views+=1
            view=book.view("v12")
            for row in view["positions"]:
                row["broker_quantity"]=3000
            view.update(market_value="4000",economic_equity=str(Decimal(view["accounting_cash"])+4000))
            return view
        def intents(self):
            return book.pending_intents("v12")
        def positions(self):
            raise AssertionError("close must not compare own shares with a separate global query")
        def _call(self,method,path,**kwargs):
            assert method=="GET"
            if path=="/orders?cancelable_only=false":
                return {"orders":[]}
            assert path=="/assets"
            return {"cash":"23595"}
    gate=Gate()
    credentials=tmp_path/"fixture_credentials.json"
    credentials.write_text(json.dumps({"broker_account":"closing-test"}),encoding="utf-8")
    cfg={"gate_root":str(root),"credentials_file":credentials}
    target=tmp_path/"close"/"closing_view.json"
    monkeypatch.setattr(capture,"configuration",lambda _:cfg)
    monkeypatch.setattr(capture,"authorize",lambda *_:None)
    monkeypatch.setattr(capture,"closing_file",lambda *_:target)
    monkeypatch.setattr(capture,"client",lambda _:gate)
    price_calls=[]
    def bars(code,start,end,**options):
        assert start==end==now.date().isoformat() and options=={"download":True}
        price_calls.append(code)
        return [{"time":int(now.timestamp()*1000),"close":4,"volume":1000}]
    real_price=capture.final_close_price
    monkeypatch.setattr(capture,"final_close_price",lambda code,day:real_price(code,day,fetch=bars))
    monkeypatch.setattr(sys,"argv",["capture_sim_close.py","--settings","fixture","--date",now.date().isoformat()])
    return book,path,target,gate,price_calls


def test_complete_shared_close_keeps_economic_state_and_writes_new_view(closing):
    book,path,target,gate,price_calls=closing
    with book.read_only() as db:
        before_cash=[tuple(r) for r in db.execute("SELECT strategy_id,cash_cents FROM strategies ORDER BY strategy_id")]
        before_positions=[tuple(r) for r in db.execute("SELECT * FROM strategy_positions ORDER BY strategy_id,security")]
    capture.main()
    saved=json.loads(target.read_text(encoding="utf-8"))
    assert saved["position_mode"]=="shared"
    assert saved["positions"][0]["quantity"]==1000
    assert saved["positions"][0]["broker_quantity"]==3000
    assert gate.views==2 and len(price_calls)==10
    with book.read_only() as db:
        assert [tuple(r) for r in db.execute("SELECT strategy_id,cash_cents FROM strategies ORDER BY strategy_id")]==before_cash
        assert [tuple(r) for r in db.execute("SELECT * FROM strategy_positions ORDER BY strategy_id,security")]==before_positions
    capture.main()
    assert gate.views==3  # existing shared close is validated, not overwritten


def test_economic_state_detects_cost_changes_in_new_position_table(closing):
    _,path,_,_,_=closing
    before=capture.economic_state(path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE strategy_positions SET cost_cents=cost_cents+1 WHERE strategy_id='v12'")
    assert capture.economic_state(path)!=before


def test_economic_state_remains_one_snapshot_during_concurrent_commit(closing, monkeypatch):
    _,path,_,_,_=closing
    connect=sqlite3.connect
    with connect(path) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
    before=capture.economic_state(path)
    committed=[]
    class ObservedConnection(sqlite3.Connection):
        def execute(self,sql,*args,**kwargs):
            cursor=super().execute(sql,*args,**kwargs)
            if sql.startswith("SELECT strategy_id,cash_cents") and not committed:
                with connect(path) as writer:
                    writer.execute("UPDATE strategies SET cash_cents=cash_cents+1 WHERE strategy_id='v12'")
                    writer.execute("UPDATE instruments SET sellable=sellable+1")
                    writer.execute("UPDATE strategy_positions SET quantity=quantity+1,cost_cents=cost_cents+1 WHERE strategy_id='v12'")
                    writer.execute("UPDATE intents SET state='ACTIVE' WHERE intent_id='buy'")
                committed.append(True)
            return cursor
    def observed_connect(*args,**kwargs):
        assert kwargs.get("uri") and str(args[0]).endswith("?mode=ro")
        return connect(*args,factory=ObservedConnection,**kwargs)
    monkeypatch.setattr(capture.sqlite3,"connect",observed_connect)
    assert capture.economic_state(path)==before
    assert committed
    after=capture.economic_state(path)
    assert all(a!=b for a,b in zip(before,after))
