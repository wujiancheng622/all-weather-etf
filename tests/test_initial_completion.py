import unittest
import test_domestic_opening as domestic
import test_qdii_continuation as prior
from v12.gate.continuation import OpeningCompletionAuthorization
from v12.execute import execute
from v12.gate.order_loop import Stop

class CompletionTests(unittest.TestCase):
    go=prior.ContinuationTests.go
    def setUp(self):
        domestic.DomesticOpeningTests.setUp(self)
        allowed=self.scope.allowed_codes-{'512890.SH','159981.SZ','159985.SZ'}
        execute(self.path,self.root/'out',lambda:self.sim.client(),mode='send',scope=self.scope,
                only_codes=sorted(allowed),now=self.clock.now,sleep=self.clock.sleep,notices=self.sim.notices,config=self.config)
        self.prior_scope=self.scope
        self.scope=OpeningCompletionAuthorization('finish',prior.DAY,self.trial,prior_qdii_id='qdii',prior_domestic_id='domestic')
        self.sim.submitted.clear()

    def test_reprice_only_two_codes_and_preserve_all_other_holdings(self):
        saved=self.sim.q.copy()
        self.sim.asks.update({'512890.SH':5.05,'159981.SZ':5.06})
        r=self.go()
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual({b['stock_code'] for _,b in self.sim.submitted},self.scope.allowed_codes)
        for c in saved:
            if c not in self.scope.allowed_codes:self.assertEqual(self.sim.q[c],saved[c])
        facts={row['code']:row['quote_facts'] for row in r['rows']}
        self.assertEqual(facts['512890.SH']['anchor_kind'],'counterparty_one_time_opening')
        self.assertEqual(facts['159981.SZ']['anchor_kind'],'counterparty_one_time_opening')
        self.assertEqual(facts['159985.SZ']['anchor_kind'],'open')
        self.assertEqual(r['reconciliation']['status'],'RECONCILED')
        count=len(self.sim.submitted);self.go();self.assertEqual(len(self.sim.submitted),count)

    def test_unsettled_prior_order_does_not_authorize_a_replacement(self):
        actual=next(i for i in self.sim.intents.values() if i['security']=='510300.SH')
        actual.update(state='ACTIVE',fees_confirmed=False)
        with self.assertRaises(Stop):self.go()
        self.assertFalse(self.sim.submitted)

    def test_prior_filled_asset_is_satisfied_without_duplicate_order(self):
        execute(self.path,self.root/'out',lambda:self.sim.client(),mode='send',scope=self.prior_scope,
                resume_unsubmitted=True,only_codes=['159985.SZ'],now=self.clock.now,
                sleep=self.clock.sleep,notices=self.sim.notices,config=self.config)
        self.sim.submitted.clear()
        r=self.go()
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual({b['stock_code'] for _,b in self.sim.submitted},{'512890.SH','159981.SZ'})
        self.assertEqual(r['not_submitted_in_scope'],[])

if __name__=='__main__':unittest.main()
