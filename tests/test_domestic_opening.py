import json,unittest
from pathlib import Path
from decimal import Decimal as D
import test_qdii_continuation as prior
from v12.gate.continuation import DomesticOpeningAuthorization
from v12.gate.order_loop import Stop
from v12.execute import execute

class DomesticOpeningTests(unittest.TestCase):
    go=prior.ContinuationTests.go
    def setUp(self):
        prior.ContinuationTests.setUp(self)
        self.go() # Complete the two-QDII authorization before domestic continuation.
        self.old_scope=self.scope
        self.old_journal=(self.old_scope.folder/'execution_state.json').read_bytes()
        self.scope=DomesticOpeningAuthorization('domestic',prior.DAY,self.trial,prior_qdii_id='qdii')
        self.sim.submitted.clear();self.sim.calls.clear()

    def test_all_eight_targets_without_duplicate_qdii_or_gold_trial(self):
        qdii={c:self.sim.q[c] for c in (prior.U,prior.SP)}
        r=self.go()
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual(len(self.sim.submitted),8)
        self.assertTrue(all(b['stock_code'] not in qdii for _,b in self.sim.submitted))
        self.assertEqual({c:self.sim.q[c] for c in qdii},qdii)
        self.assertTrue(all(q>0 for q in self.sim.q.values()))
        self.assertEqual(r['reconciliation']['status'],'RECONCILED')
        self.assertGreaterEqual(self.sim.cash,0)
        self.assertEqual((self.old_scope.folder/'execution_state.json').read_bytes(),self.old_journal)
        count=len(self.sim.submitted)
        self.assertEqual(self.go()['status'],'RECOVERED_REVIEW_REQUIRED')
        self.assertEqual(len(self.sim.submitted),count)

    def test_deferred_leg_is_incomplete_then_only_missing_security_is_sent(self):
        deferred='512890.SH'
        r=execute(self.path,self.root/'out',lambda:self.sim.client(),mode='send',scope=self.scope,
                  only_codes=sorted(self.scope.allowed_codes-{deferred}),now=self.clock.now,
                  sleep=self.clock.sleep,notices=self.sim.notices,config=self.config)
        self.assertEqual(r['status'],'INCOMPLETE')
        self.assertEqual(r['not_submitted_in_scope'],[deferred])
        self.assertEqual(len(self.sim.submitted),7)
        r=self.go(resume=True)
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual(len(self.sim.submitted),8)
        self.assertEqual(self.sim.submitted[-1][1]['stock_code'],deferred)
        self.assertEqual(r['reconciliation']['status'],'RECONCILED')

    def test_budget_and_scope_do_not_allow_foreign_buy_sell_or_extra_starting_gold(self):
        r=self.go(mode='dry-run')
        self.assertEqual(len(r['legs']),8)
        request=r['legs'][prior.GOLD+'B']['proposed'].copy()
        planner=type('P',(),{'shares':self.sim.q.copy(),'goals':self.sim.goals})()
        def check(req):
            state=type('S',(),{'data':{'requests':{req['request_id']:{'request':req}}}})()
            self.scope.check_submit(req,state,planner)
        check(request)
        for change in ({'stock_code':prior.U},{'direction':24},{'volume':100000}):
            with self.assertRaises(Stop):check(dict(request,**change))
        with self.assertRaises(ValueError):
            execute(self.path,self.root/'out',lambda:self.sim.client(),mode='send',scope=self.scope,
                    only_codes=[prior.U],now=self.clock.now,notices=self.sim.notices,config=self.config)
        self.assertFalse(self.sim.submitted)

    def test_unaccounted_cash_or_holdings_are_not_adopted(self):
        self.sim.cash+=D(1)
        with self.assertRaises(Stop):self.go()
        self.assertFalse(self.sim.submitted)

if __name__=='__main__':unittest.main()
