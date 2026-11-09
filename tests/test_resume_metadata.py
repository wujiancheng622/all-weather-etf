from types import SimpleNamespace
import unittest
import test_live_quote_contract as fixture
from v12.execute import quote, Planner
from v12.gate.order_loop import Wait


class ResumeMetadata(unittest.TestCase):
    setUp=fixture.LiveQuoteContractTests.setUp
    def test_both_positive_metadata_values_allow_only_fresh_resumed_qdii(self):
        self.now=self.now.replace(hour=10,minute=32)
        self.tick['time']=int(self.now.timestamp()*1000)
        for code,status in [('513100.SH',48),('513500.SH',1)]:
            self.detail['InstrumentStatus']=status
            gate=SimpleNamespace(instrument=lambda c:self.detail,tick=lambda c:self.tick)
            _,facts=quote(gate,code,'BUY',self.cfg,lambda:self.now)
            self.assertEqual(facts['anchor_kind'],'counterparty')
            planner=SimpleNamespace(gate=gate,now=lambda:self.now,cfg=self.cfg)
            self.assertTrue(Planner.cancel_check(planner,code))
            self.tick.update(openInt=1,stockStatus=7)
            with self.assertRaises(Wait):quote(gate,code,'BUY',self.cfg,lambda:self.now)
            self.assertFalse(Planner.cancel_check(planner,code))
            self.tick.update(openInt=13,stockStatus=3,time=int(self.now.timestamp()*1000)-61000)
            with self.assertRaises(Wait):quote(gate,code,'BUY',self.cfg,lambda:self.now)
            self.assertFalse(Planner.cancel_check(planner,code))
            self.tick['time']=int(self.now.timestamp()*1000)
