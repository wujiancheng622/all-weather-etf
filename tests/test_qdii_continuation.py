"""Offline money/order tests for an explicitly scoped opening continuation."""
import json
import io
import tempfile
import unittest
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from test_gateway_sim import Sim, Clock, NAV, DAY, U, SP
from v12.config import BASE, CODES, digest
from v12.execute import execute, DEFAULT_CONFIG
from v12.gate.continuation import QdiiOpeningAuthorization
from v12.gate.order_loop import Stop
from v12.gate.trial import TrialAuthorization
from v12.publish import publish

GOLD = CODES['gold']


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module in ('v12.gate.trial', 'v12.gate.continuation'):
            p = patch(module + '.AUTH_ROOT', self.root / 'auth'); p.start(); self.addCleanup(p.stop)
        self.clock = Clock(14, 26)
        # Freeze the original first-opening execution policy for these journals.
        self.config=json.loads(DEFAULT_CONFIG.read_text())
        self.config['buy_wait_seconds']=300
        self.config['sell_wait_seconds']=300
        self.config['buy_price_reference']='open'
        self.config['sell_price_reference']='open'
        self.sim = Sim(self.clock, {})
        self.sim.q = dict.fromkeys(CODES.values(), 0)
        self.sim.cash = NAV
        self.sim.goals = {c: NAV * D(str(b)) for c,b in zip(CODES.values(), BASE)}
        self.plan = self.sim.plan()
        self.plan.update(scale=1., cash_weight=0., predicted_vol=.1, weights=dict(zip(CODES, BASE)))
        self.plan.pop('plan_id'); self.plan['plan_id'] = digest(self.plan)
        self.path = self.root / 'plan.json'; publish(self.path, self.plan)
        self.trial = TrialAuthorization('first', GOLD, 'BUY')
        self.scope = QdiiOpeningAuthorization('qdii', DAY, self.trial)
        self.go(mode='trial-send', trial=self.trial)
        self.assertEqual(self.sim.q[GOLD], 100)
        self.assertEqual(self.sim.cash, D(499495))
        self.initial = json.loads((self.trial.folder/'execution_state.json').read_text())
        self.sim.submitted.clear(); self.sim.calls.clear()

    def go(self, mode='send', trial=None, root=None, resume=False):
        return execute(self.path, root or self.root/'out', lambda: self.sim.client(mode!='dry-run'),
                       mode=mode, now=self.clock.now, sleep=self.clock.sleep, notices=self.sim.notices,
                       trial=trial, scope=None if trial else self.scope,resume_unsubmitted=resume,config=self.config)

    def test_live_fill_before_ledger_view_waits_for_known_order_refresh(self):
        original=self.sim.open; pending=[False]; refused=[0]
        def open(req,timeout):
            if req.method=='GET' and req.full_url.endswith('/strategy-accounts/v12') and pending[0]:
                refused[0]+=1
                body={'detail':'pending snapshot quantity requires execution reconciliation before valuation'}
                raise HTTPError(req.full_url,409,'pending',{},io.BytesIO(json.dumps(body).encode()))
            result=original(req,timeout)
            if req.method=='POST' and req.full_url.endswith('/orders'):pending[0]=True
            if req.method=='POST' and req.full_url.endswith('/refresh'):pending[0]=False
            return result
        self.sim.open=open
        r=self.go()
        self.assertEqual(r['status'],'COMPLETE')
        self.assertGreater(refused[0],0)
        self.assertEqual(len(self.sim.submitted),2)
        self.assertEqual(r['reconciliation']['status'],'RECONCILED')

    def test_manual_continue_only_never_submitted_leg_and_keeps_opening(self):
        original=self.sim.open
        def fail_after_first(req,timeout):
            if self.sim.submitted and req.method=='GET' and req.full_url.endswith('/strategy-accounts/v12'):
                raise RuntimeError('simulated stop after first QDII submission')
            return original(req,timeout)
        self.sim.open=fail_after_first
        with self.assertRaises(RuntimeError):self.go()
        self.assertEqual(len(self.sim.submitted),1)
        self.sim.open=original
        self.assertEqual(self.go()['status'],'RECOVERED_REVIEW_REQUIRED')
        self.assertEqual(len(self.sim.submitted),1)
        r=self.go(resume=True)
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual(len(self.sim.submitted),2)
        self.assertEqual({b['stock_code'] for _,b in self.sim.submitted},{U,SP})
        self.assertEqual(r['reconciliation']['status'],'RECONCILED')
        opening=json.loads((self.scope.folder/'execution_state.json').read_text())['opening']
        self.assertEqual(D(opening['cash_plus_receivable']),D(499495))
        self.assertEqual(opening['quantities'][GOLD],100)
        self.assertEqual(self.go(resume=True)['status'],'COMPLETE')
        self.assertEqual(len(self.sim.submitted),2)

    def test_scope_halt_resume_and_same_authorization_recovery(self):
        original_sleep = self.clock.sleep
        self.sim.halted = {U, SP}
        def sleep(seconds):
            original_sleep(seconds)
            if self.clock.time.minute >= 27:
                self.sim.halted.clear()
        self.clock.sleep = sleep
        result = self.go()
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual({b['stock_code'] for _,b in self.sim.submitted}, {U,SP})
        self.assertTrue(all(t.minute>=27 for t,_ in self.sim.submitted))
        self.assertEqual(self.sim.q[GOLD], 100)
        for c in (U,SP):
            self.assertGreater(self.sim.q[c]*5, 98000)
            self.assertLessEqual(self.sim.q[c]*5, 100000)
        self.assertEqual(result['reconciliation']['status'], 'RECONCILED')
        count = len(self.sim.submitted); cash=self.sim.cash; q=self.sim.q.copy()
        recovered = self.go(root=self.root/'different-output')
        self.assertEqual(recovered['status'], 'RECOVERED_REVIEW_REQUIRED')
        self.assertEqual(len(self.sim.submitted), count)
        self.assertEqual((self.sim.cash,self.sim.q), (cash,q))
        self.assertEqual(json.loads((self.trial.folder/'execution_state.json').read_text()), self.initial)

    def test_dry_run_only_qdii_and_no_write(self):
        result = self.go(mode='dry-run')
        self.assertEqual(set(result['legs']), {U+'B',SP+'B'})
        self.assertTrue(all(m=='GET' for m,_ in self.sim.calls))
        self.assertFalse(self.sim.submitted)
        self.assertFalse((self.scope.folder/'execution_state.json').exists())

    def test_restart_empty_waiting_journal_can_continue_same_scope(self):
        from v12.gate.order_loop import StateFile
        identity=dict(day=DAY,strategy='v12',plan_id=self.plan['plan_id'],
                      config=digest(self.config),qdii_opening=self.scope.identity)
        StateFile(self.scope.folder/'execution_state.json',identity)
        r=self.go()
        self.assertEqual(r['status'],'COMPLETE')
        self.assertEqual({b['stock_code'] for _,b in self.sim.submitted},{U,SP})
        count=len(self.sim.submitted)
        self.assertEqual(self.go()['status'],'RECOVERED_REVIEW_REQUIRED')
        self.assertEqual(len(self.sim.submitted),count)

    def test_cash_or_holding_changes_are_not_silently_adopted(self):
        self.sim.cash += 1
        with self.assertRaisesRegex(Stop,'cash'):
            self.go()
        self.sim.cash -= 1; self.sim.q[GOLD] += 100
        with self.assertRaisesRegex(Stop,'holdings'):
            self.go()
        self.assertFalse(self.sim.submitted)

    def test_missing_fee_or_changed_prior_identity_blocks(self):
        actual=next(iter(self.sim.intents.values()))
        actual['fees_confirmed']=False
        with self.assertRaisesRegex(Stop,'terminal/fee'):
            self.go()
        actual['fees_confirmed']=True; actual['quantity']=200
        with self.assertRaisesRegex(Stop,'terminal/fee'):
            self.go()
        self.assertFalse(self.sim.submitted)

    def test_scope_boundary_rejects_other_security_or_oversized_order(self):
        result=self.go(mode='dry-run')
        request=deepcopy(result['legs'][U+'B']['proposed'])
        planner=type('P',(),{'goals':self.sim.goals})()
        def check(req):
            state=type('S',(),{'data':{'requests':{req['request_id']:{'request':req}}}})()
            self.scope.check_submit(req,state,planner)
        check(request)
        bad=dict(request, stock_code=GOLD)
        with self.assertRaises(Stop):check(bad)
        bad=dict(request, volume=100000)
        with self.assertRaises(Stop):check(bad)

    def test_partial_fill_then_cancel_retry_respects_remaining(self):
        self.sim.hold.add(U); self.sim.partial[U]=100
        def sleep(seconds):
            self.clock.time += timedelta(seconds=seconds)
            if self.sim.cancels:self.sim.hold.discard(U)
        self.clock.sleep=sleep
        # Longer test window permits one five-minute cancel and residual retry.
        self.clock.time=self.clock.time.replace(hour=10,minute=40)
        result=self.go()
        self.assertEqual(result['reconciliation']['status'],'RECONCILED')
        self.assertEqual(self.sim.q[GOLD],100)
        self.assertLessEqual(self.sim.q[U]*5,100000)
        self.assertGreater(self.sim.q[U]*5,98000)
        self.assertEqual(len([b for _,b in self.sim.submitted if b['stock_code']==U]),2)

    def test_no_fake_progress_when_prior_journal_missing(self):
        (self.trial.folder/'execution_state.json').unlink()
        with self.assertRaises(FileNotFoundError):self.go()
        self.assertFalse(self.sim.submitted)


if __name__=='__main__':unittest.main()
