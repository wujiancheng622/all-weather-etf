"""First-session cash allocation, actual timestamps, ordinary-close path unchanged."""
import json
from copy import deepcopy
from datetime import datetime,time
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
import pandas as pd
from v12 import announcements as ann
from v12.config import CODES
from v12.events import CN
from v12.publish import build_plan,prepare_market,publish,load_plan
from v12.risk import target
from v12.gate.order_loop import Stop
from test_notices_and_plan import PublicSource
from test_gateway_sim import Sim,Clock

NOW=datetime(2026,11,8,19,tzinfo=CN)
DAY='2026-11-09';REF='2026-11-06'

class OpeningTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.dates=pd.bdate_range(end=DAY,periods=65).strftime('%Y-%m-%d').tolist()
        source=PublicSource()
        self.notices=ann.scan(self.root/'notices.json',REF,'2026-11-05',source.fetch,NOW)
        self.settings=dict(start=DAY,calendar=self.dates)
        def bars(code,first,last):
            return [dict(time=datetime.combine(pd.Timestamp(d).date(),time(15),CN).timestamp()*1000,
                         open=5+.04*(i%2),close=5+.04*(i%2),low=5+.04*(i%2),high=5+.04*(i%2),
                         preClose=5+.04*(max(0,i-1)%2),volume=200)
                    for i,d in enumerate(self.dates[:-1])]
        self.inputs=self.root/'inputs'
        prepare_market(self.settings,self.notices,DAY,self.inputs,fetch=bars,now=NOW)
        sim=Sim(Clock(),{});sim.q=dict.fromkeys(CODES.values(),0);sim.cash=Decimal(500000)
        self.view=sim.view();self.view['broker_observation_at']=NOW.timestamp()
        self.receipt=dict(kind='NEW_CASH_ALLOCATION',gateway='http://127.0.0.1:8001',strategy='v12',asset_type='ETF',
                          transfer_id='add-strategy:v12',cash='500000',funded_at='2026-11-08T18:00:00+08:00',
                          first_execution_date=DAY)
    def build(self,view=None,receipt=None):
        return build_plan(self.inputs,self.notices,view or self.view,NOW,
                          opening_receipt=self.receipt if receipt is None else receipt)
    def test_weekend_cash_opening_uses_real_timestamp_and_frozen_target(self):
        plan=self.build()
        self.assertEqual(plan['view_asof'],NOW.isoformat())
        self.assertEqual(plan['decision_date'],REF)
        self.assertEqual(plan['reference_kind'],'INITIAL_CASH')
        self.assertEqual(plan['reference_nav'],'500000')
        self.assertEqual(plan['weights'],target(pd.read_csv(self.inputs/'returns.csv',index_col=0))['weights'])
        self.assertEqual(set(plan['sides'].values()),{'BUY'})
        p=self.root/'plan.json';publish(p,plan);self.assertEqual(load_plan(p,DAY),plan)
    def test_ordinary_path_still_rejects_weekend_close(self):
        with self.assertRaises(ValueError):build_plan(self.inputs,self.notices,self.view,NOW)
    def test_existing_holding_cannot_be_opening(self):
        view=deepcopy(self.view);view['positions']=[dict(security=CODES['gold'],quantity=100,sellable=100,blocked=False,
            position_mode="shared",symbol_busy=False,cost_amount="500",account_quantity=100,broker_quantity=100)]
        view.update(accounting_cash='499496',available_cash='499496',market_value='504',economic_equity='500000')
        # Use the exact reference close so this reaches opening rejection, rather than only a marking mismatch.
        price=json.loads((self.inputs/'session.json').read_text())['prices'][CODES['gold']]
        value=Decimal(str(price))*100
        view.update(accounting_cash=str(Decimal(500000)-value),available_cash=str(Decimal(500000)-value),market_value=str(value))
        with self.assertRaises(ValueError):self.build(view=view)
    def test_wrong_balance_and_reserves_rejected(self):
        for change in [dict(accounting_cash='499999',available_cash='499999',economic_equity='499999'),
                       dict(reserved_cash='10',available_cash='499990')]:
            with self.subTest(change=change),self.assertRaises((ValueError,Stop)):
                self.build(view={**self.view,**change})
    def test_unverified_or_blocked_account_rejected(self):
        for change in [dict(broker_account_verified=False),dict(blocked=True)]:
            with self.subTest(change=change),self.assertRaises((ValueError,Stop)):
                self.build(view={**self.view,**change})
    def test_receipt_identity_and_amount_rejected(self):
        for change in [dict(strategy='etf_r5'),dict(gateway='http://127.0.0.1:8003'),dict(cash='600000'),dict(transfer_id='manual')]:
            with self.subTest(change=change),self.assertRaises((ValueError,Stop)):
                self.build(receipt={**self.receipt,**change})
    def test_cannot_reuse_on_a_later_session_or_backdate_funding(self):
        for change in [dict(first_execution_date='2026-11-10'),dict(funded_at='2026-11-05T18:00:00+08:00'),
                       dict(funded_at='2026-11-08T20:00:00+08:00')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.build(receipt={**self.receipt,**change})
    def test_publish_loader_checks_opening_scope_even_with_consistent_new_hash(self):
        from v12.config import digest
        plan=self.build();plan['opening_reference']['allocation']['first_execution_date']='2026-11-10'
        plan['plan_id']=digest({k:v for k,v in plan.items() if k!='plan_id'})
        p=self.root/'bad.json';publish(p,plan)
        with self.assertRaises(ValueError):load_plan(p,DAY)
    def test_pending_entitlement_is_not_pristine_cash(self):
        view={**self.view,'dividend_receivable':'1'}
        with self.assertRaises(ValueError):self.build(view=view)

if __name__=='__main__':unittest.main()
