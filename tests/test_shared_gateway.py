"""Shared account adapter and capped-sell continuation against the existing simulator."""
import io
import json
import unittest
from unittest.mock import patch
from decimal import Decimal
from importlib import import_module
from datetime import timedelta
from urllib.error import HTTPError

import test_gateway_sim as helpers
from test_gateway_sim import Sim, A
from v12.gate.account import Account
from v12.gate.client import Refused, Transport, RETRY_LATER, STOP
from v12.gate.order_loop import Stop


class SharedGatewayTests(unittest.TestCase):
    setUp = helpers.GatewayTests.setUp
    def go(self, sim, mode="send"):
        original_quote = import_module("v12.execute").quote
        def fixed_quote(*args, **kwargs):
            _, facts = original_quote(*args, **kwargs)
            facts["limit"] = "5"
            return Decimal("5"), facts
        # Isolate the 1000 -> 400 + 600 target from limit-price lot rounding.
        with patch("v12.execute.quote", side_effect=fixed_quote):
            return helpers.GatewayTests.go(self, sim, mode)

    def test_accepts_other_strategy_quantity_and_rejects_wrong_mode(self):
        sim = Sim(self.clock,{})
        view = sim.view()
        for row in view["positions"]:
            row["account_quantity"] += 1000
            row["broker_quantity"] += 1000
        account = Account.parse(view)
        self.assertEqual(account.quantities,sim.q)
        view["position_mode"] = "exclusive"
        with self.assertRaises(Stop):
            Account.parse(view)

    def test_capped_full_order_continues_only_remaining_target(self):
        sim=Sim(self.clock,{A:1000})
        original=sim.view
        initial=sim.q[A]
        def capped():
            view=original()
            if sim.q[A] == initial:
                for row in view["positions"]:
                    if row["security"]==A:
                        row["sellable"]=400
            return view
        sim.view=capped
        result=self.go(sim)
        requests=[body for _,body in sim.submitted if body["stock_code"]==A]
        self.assertEqual([r["volume"] for r in requests],[400,600])
        self.assertNotEqual(requests[0]["request_id"],requests[1]["request_id"])
        self.assertEqual(result["legs"][A+"S"]["filled"],1000)
        self.assertEqual(result["legs"][A+"S"]["status"],"FILLED")

    def test_zero_allowance_after_capped_fill_waits_then_reports_remainder(self):
        sim=Sim(self.clock,{A:1000})
        original=sim.view
        initial=sim.q[A]
        def capped():
            view=original()
            traded=sim.q[A] < initial
            for row in view["positions"]:
                if row["security"]==A:
                    row["sellable"]=0 if traded else 400
            return view
        sim.view=capped
        result=self.go(sim)
        requests=[body for _,body in sim.submitted if body["stock_code"]==A]
        self.assertEqual([r["volume"] for r in requests],[400])
        self.assertEqual(result["legs"][A+"S"]["filled"],400)
        self.assertEqual(result["legs"][A+"S"]["status"],"INCOMPLETE")
        self.assertEqual(result["legs"][A+"S"]["reason"],"SHARED_SELLABLE_INSUFFICIENT")

    def test_busy_view_waits_without_querying_global_positions(self):
        sim=Sim(self.clock,{A:1000})
        until=self.clock.now()+timedelta(seconds=60)
        original_view, original_open=sim.view,sim.open
        def busy_view():
            view=original_view()
            if self.clock.now()<until:
                for row in view["positions"]:
                    if row["security"]==A:
                        row.update(symbol_busy=True,sellable=0)
            return view
        def no_global_positions(req,timeout):
            if req.full_url.endswith("/positions"):
                self.fail("shared execution must use scoped aggregate evidence")
            return original_open(req,timeout)
        sim.view,sim.open=busy_view,no_global_positions
        result=self.go(sim)
        self.assertTrue(sim.submitted)
        self.assertGreaterEqual(sim.submitted[0][0],until)
        self.assertEqual(result["legs"][A+"S"]["status"],"FILLED")

    def test_opening_waits_for_foreign_fill_account_reconciliation(self):
        sim = Sim(self.clock, {A: 1000})
        until = self.clock.now() + timedelta(seconds=60)
        self.unavailable_account(sim, lambda: self.clock.now() < until)
        result = self.go(sim)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(len(sim.submitted), 1)
        self.assertGreaterEqual(sim.submitted[0][0], until)
        self.assertEqual(result["reconciliation"]["status"], "RECONCILED")

    def test_opening_pending_through_cutoff_records_incomplete_without_sending(self):
        sim = Sim(self.clock, {A: 1000})
        self.unavailable_account(sim, lambda: True)
        result = self.go(sim)
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["message"], "ACCOUNT_RECONCILIATION_PENDING")
        self.assertEqual(self.clock.now().strftime("%H:%M"), "14:55")
        self.assertEqual(sim.submitted, [])

    def test_completed_order_waits_for_foreign_fill_before_closing_account(self):
        sim = Sim(self.clock, {A: 1000})
        first = []

        def foreign_fill():
            if not sim.history:
                return False
            if not first:
                first.append(self.clock.now())
            return self.clock.now() - first[0] < timedelta(seconds=60)

        self.unavailable_account(sim, foreign_fill)
        result = self.go(sim)
        self.assertTrue(first)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["reconciliation"]["status"], "RECONCILED")
        self.assertEqual(len(sim.submitted), 1)

    def test_pending_close_preserves_completed_legs_and_committed_fills(self):
        sim = Sim(self.clock, {A: 1000})
        self.unavailable_account(sim, lambda: bool(sim.history))
        result = self.go(sim)
        self.assertEqual(result["status"], "STOPPED")
        self.assertEqual(result["reconciliation"]["status"], "UNVERIFIED")
        self.assertEqual(result["legs"][A + "S"]["filled"], 1000)
        self.assertEqual(sum(row["filled"] for row in result["rows"]), 1000)
        self.assertEqual(len(sim.submitted), 1)
        self.assertEqual(self.clock.now().strftime("%H:%M"), "14:55")

    def test_confirmed_broker_discrepancy_stops_without_waiting_or_sending(self):
        sim = Sim(self.clock, {A: 1000})
        now = self.clock.now()
        self.unavailable_account(sim, lambda: True,
                                 "broker/strategy owned shares differ; manual reconciliation needed")
        with self.assertRaises(Refused) as refusal:
            self.go(sim)
        self.assertEqual(refusal.exception.action, STOP)
        self.assertIn("manual reconciliation needed", refusal.exception.reason)
        self.assertEqual(self.clock.now(), now)
        self.assertEqual(sim.submitted, [])

    def unavailable_account(self, sim, is_pending,
                            reason="pending snapshot quantity requires execution reconciliation before valuation"):
        original = sim.open

        def open_with_pending(req, timeout):
            if req.method == "GET" and req.full_url.endswith("/strategy-accounts/v12") and is_pending():
                raise HTTPError(req.full_url, 409, "conflict", {},
                                io.BytesIO(json.dumps({"detail": reason}).encode()))
            return original(req, timeout)

        sim.open = open_with_pending

    def test_retrying_shared_rejection_requires_proof_for_same_request(self):
        for reason in ("SHARED_SYMBOL_BUSY", "SHARED_SELLABLE_INSUFFICIENT"):
            proof = {"reason": reason, "request_id": "own", "intent_id": "rejection",
                     "submission_outcome": "NOT_SUBMITTED"}
            for status, payload in (
                (409, {"detail": proof}),
                (202, {"status": "REJECTED", **proof}),
                (409, {"detail": reason}),
                (409, {"detail": {**proof, "request_id": "another"}}),
                (202, {"status": "REJECTED", **proof, "intent_id": ""}),
            ):
                with self.subTest(reason=reason, status=status, payload=payload):
                    sim = Sim(self.clock, {})
                    sim.open = lambda req, timeout: helpers.Response(payload, status)
                    proven = payload.get("detail", payload) in (proof, {"status": "REJECTED", **proof})
                    with self.assertRaises(Refused if proven else Transport) as result:
                        sim.client().submit({"request_id": "own"})
                    if proven:
                        self.assertEqual(result.exception.action, RETRY_LATER)

    def test_same_request_replays_until_the_gateway_proves_shared_refusal(self):
        sim = Sim(self.clock, {A: 1000})
        original = sim.open
        attempts = []

        def admit(req, timeout):
            if req.method == "POST" and req.full_url.endswith("/strategy-accounts/v12/orders"):
                rid = json.loads(req.data)["request_id"]
                attempts.append(rid)
                if len(attempts) == 1:
                    return helpers.Response({"detail": "SHARED_SYMBOL_BUSY"}, 409)
                if len(attempts) == 2:
                    return helpers.Response({"detail": {
                        "reason": "SHARED_SYMBOL_BUSY", "request_id": rid,
                        "intent_id": "locally-rejected-intent", "submission_outcome": "NOT_SUBMITTED",
                    }}, 409)
            return original(req, timeout)

        sim.open = admit
        result = self.go(sim)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], attempts[1])
        self.assertNotEqual(attempts[1], attempts[2])
        self.assertEqual(len(sim.submitted), 1)
