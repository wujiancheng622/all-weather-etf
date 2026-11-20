"""Reproduce live ETF IsTrading=False without weakening actual trading evidence."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from v12.events import CN
from v12.announcements import read
from v12.execute import quote,Settings,DEFAULT_CONFIG
from v12.gate.order_loop import Wait

class LiveQuoteContractTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,11,9,9,31,tzinfo=CN)
        self.detail=dict(InstrumentStatus=0,VolumeMultiple=1,IsTrading=False,PriceTick=.001,UpStopPrice=6.,DownStopPrice=4.)
        self.tick=dict(time=int(self.now.timestamp()*1000),stockStatus=3,openInt=13,open=5.,
                       bidPrice=[4.999],askPrice=[5.],bidVol=[100],askVol=[100])
        self.cfg=Settings.load(read(DEFAULT_CONFIG))
    def call(self):
        gate=SimpleNamespace(instrument=lambda c:self.detail,tick=lambda c:self.tick)
        return quote(gate,'518880.SH','BUY',self.cfg,lambda:self.now)
    def test_false_static_flag_does_not_veto_verified_live_etf(self):
        price,facts=self.call();self.assertEqual(str(price),'5.015')
        self.assertEqual(facts['source_at'],self.now.isoformat())
    def test_buy_uses_current_ask_after_price_moves_above_open(self):
        self.detail.update(UpStopPrice=2.1,DownStopPrice=1.7)
        self.tick.update(open=1.865,bidPrice=[1.879],askPrice=[1.880])
        price,facts=self.call()
        self.assertEqual(str(price),'1.885')
        self.assertEqual(facts['reference_price'],'1.880')
        self.assertEqual(facts['market_open'],1.865)
        self.assertEqual(facts['anchor_kind'],'counterparty')
        self.assertGreaterEqual(price,1.880)
    def test_legacy_buy_settings_keep_open_reference(self):
        self.detail.update(UpStopPrice=2.1,DownStopPrice=1.7)
        self.tick.update(open=1.865,bidPrice=[1.879],askPrice=[1.880])
        self.cfg=replace(self.cfg,buy_price_reference='open')
        price,facts=self.call()
        self.assertEqual(str(price),'1.871')
        self.assertEqual(facts['anchor_kind'],'open')
    def test_sell_uses_current_bid_after_price_moves_below_open(self):
        self.detail.update(UpStopPrice=2.1,DownStopPrice=1.7)
        self.tick.update(open=1.95,bidPrice=[1.879],askPrice=[1.880])
        gate=SimpleNamespace(instrument=lambda c:self.detail,tick=lambda c:self.tick)
        price,facts=quote(gate,'518880.SH','SELL',self.cfg,lambda:self.now)
        self.assertEqual(str(price),'1.861')
        self.assertEqual(facts['reference_price'],'1.879')
        self.assertEqual(facts['anchor_kind'],'counterparty')
    def test_true_flag_cannot_override_suspension_or_noncontinuous_session(self):
        for change in [dict(InstrumentStatus=48),dict(InstrumentStatus=1)]:
            self.detail.update(IsTrading=True,**change)
            with self.subTest(change=change),self.assertRaises(Wait):self.call()
        self.detail['InstrumentStatus']=0;self.tick.update(openInt=1,stockStatus=7)
        with self.assertRaises(Wait):self.call()
    def test_bad_types_stale_or_empty_book_still_rejected(self):
        self.detail['IsTrading']='false'
        with self.assertRaises(Wait):self.call()
        self.detail['IsTrading']=False;self.tick['time']=int((self.now-timedelta(seconds=61)).timestamp()*1000)
        with self.assertRaises(Wait):self.call()
        self.tick['time']=int(self.now.timestamp()*1000);self.tick['askVol']=[0]
        with self.assertRaises(Wait):self.call()
