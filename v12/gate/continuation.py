"""Explicit QDII opening scope, continuing a confirmed domestic first trial.

Keeps the published plan immutable. Prior fills change execution starting balances,
never the daily signal or its targets. Journals are independent of output folders.
"""
from dataclasses import dataclass
import json
import re

from ..config import digest
from .. import report
from .account import D, QDII, money
from .client import is_terminal
from .order_loop import Stop
from .trial import AUTH_ROOT, TrialAuthorization
from ..config import CODES
from types import SimpleNamespace


@dataclass(frozen=True)
class QdiiOpeningAuthorization:
    authorization_id: str
    day: str
    prior_trial: TrialAuthorization

    @property
    def allowed_codes(self):return QDII

    @property
    def identity_key(self):return 'qdii_opening'

    @property
    def scope_name(self):return 'TWO_QDII_TARGET_OPENING'

    @property
    def counterparty_buy_codes(self):return frozenset()

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", self.authorization_id):
            raise ValueError("Stable QDII authorization ID required")
        if not isinstance(self.prior_trial, TrialAuthorization):
            raise ValueError("Confirmed prior trial required")

    @property
    def identity(self):
        return dict(authorization_id=self.authorization_id, day=self.day,
                    codes=sorted(QDII), side="BUY", target_yuan_each="100000",
                    prior_trial=self.prior_trial.identity)

    @property
    def folder(self):
        return AUTH_ROOT / digest(["v12", "simulation-8001", "qdii", self.authorization_id])

    def progress(self, gate, plan, raw_config):
        if (plan["execute_date"] != self.day or plan["next_events"]
                or any(plan["reference_shares"].values())
                or D(plan["reference_nav"]) != D(500000)
                or any(plan["sides"][c] != "BUY" or D(plan["amounts"][c]) != D(100000)
                       for c in QDII)):
            raise Stop("QDII scope requires the unchanged pure-cash opening plan")
        path = self.prior_trial.folder / "execution_state.json"
        prior = json.loads(path.read_text(encoding="utf8"))
        expected = dict(day=self.day, strategy="v12", plan_id=plan["plan_id"],
                        config=digest(raw_config), trial=self.prior_trial.identity)
        if prior.get("identity") != expected or len(prior.get("requests", {})) != 1:
            raise Stop("Prior trial does not match this day/plan/configuration")
        if prior.get("opening") != dict(quantities=plan["reference_shares"],
                                        cash_plus_receivable="500000"):
            raise Stop("Prior trial opening does not match the published reference")
        prior_journal = type("Journal", (), {"data": prior})()
        for entry in prior["requests"].values():
            # Reuse the original final authorization boundary; no wider trial scope.
            self.prior_trial.check_submit(entry["request"], prior_journal)
            if entry.get("refused") or not entry.get("intent_id"):
                raise Stop("Prior trial is not a confirmed fill")
            actual = gate.order(entry["intent_id"])
            request = entry["request"]
            if (not is_terminal(actual) or actual.get("strategy_id") != "v12"
                    or actual.get("intent_id") != entry["intent_id"]
                    or actual.get("request_id") != request["request_id"]
                    or actual.get("security") != request["stock_code"]
                    or actual.get("side") != "BUY" or actual.get("quantity") != 100
                    or actual.get("filled") != 100
                    or type(actual.get("final_fee_cents")) is not int
                    or actual["final_fee_cents"] < 0):
                raise Stop("Prior trial terminal/fee identity not confirmed")
            entry["last"] = actual  # local copy only, never alter the old journal
        payload = dict(requests=prior["requests"])
        report.reconcile(payload, gate.trades())
        quantities = plan["reference_shares"].copy()
        debit = D(0)
        for row in payload["rows"]:
            quantities[row["code"]] += row["filled"]
            debit += money(row["traded_amount"], "prior fill") + money(row["settled_fee"], "prior fee")
        return quantities, debit

    def select(self, legs):
        if any(leg.side == "SELL" for leg in legs):
            raise Stop("QDII opening cannot omit required sells")
        selected = [leg for leg in legs if leg.code in QDII and leg.side == "BUY"]
        if len(selected) != 2:
            raise Stop("Expected exactly two QDII opening legs")
        return selected

    def confirmed_progress(self, planner, state):
        """Manual continuation: admit proven own fills, omit every attempted code.

        Does not retry a partially filled/refused leg. Only wholly unsubmitted
        securities may receive their original first request under the same scope.
        """
        opening=state.data.get('opening',{})
        if (opening.get('quantities') != planner.shares
                or money(opening.get('cash_plus_receivable'),'opening')
                != D(planner.plan['reference_nav'])-planner.confirmed_progress_debit):
            raise Stop('QDII journal opening differs from confirmed domestic trial')
        attempted=set()
        for entry in state.data['requests'].values():
            request=entry['request']
            self.check_submit(request,state,planner)
            actual=planner.gate.order(entry['intent_id']) if entry.get('intent_id') else None
            if (not actual or not is_terminal(actual)
                    or actual.get('intent_id') != entry.get('intent_id')
                    or actual.get('request_id') != request['request_id']
                    or actual.get('strategy_id') != 'v12'
                    or actual.get('security') != request['stock_code']
                    or actual.get('side') != 'BUY'
                    or actual.get('quantity') != request['volume']):
                raise Stop('Prior QDII request not authoritatively settled')
            entry['last']=actual
            attempted.add(request['stock_code'])
        payload=dict(requests=state.data['requests'])
        report.reconcile(payload,planner.gate.trades())
        for row in payload['rows']:
            planner.shares[row['code']] += row['filled']
            planner.confirmed_progress_debit += money(row['traded_amount'],'fill') + money(row['settled_fee'],'fee')
        state.save()
        return attempted

    def request_id(self, leg, attempt):
        return "v12:qdii:" + digest(self.identity)[:24] + ":" + leg.key + ":" + str(attempt)

    def check_submit(self, request, state, planner):
        code = request.get("stock_code")
        quantity = request.get("volume")
        rid = request.get("request_id")
        known = state.data["requests"]
        if (code not in QDII or request.get("direction") != 23
                or type(quantity) is not int or quantity <= 0 or quantity % 100
                or rid not in known or known[rid]["request"] != request
                or request.get("order_remark") != rid
                or not rid.startswith("v12:qdii:" + digest(self.identity)[:24] + ":" + code + "B:")):
            raise Stop("QDII_AUTHORIZATION_MISMATCH")
        if quantity * money(request.get("limit_price"), "limit") > planner.goals[code]:
            raise Stop("QDII order exceeds its unchanged target amount")


@dataclass(frozen=True)
class DomesticOpeningAuthorization(QdiiOpeningAuthorization):
    """Finish the other eight assets after the original gold and QDII trials.

    Authoritative prior fills change the account starting point, never the
    published weights or goals. No QDII top-up, sell or cross-strategy adoption.
    """
    prior_qdii_id: str = 'v12-qdii-target-20261109'

    @property
    def allowed_codes(self):return frozenset(CODES.values())-QDII

    @property
    def identity_key(self):return 'domestic_opening'

    @property
    def scope_name(self):return 'DOMESTIC_TARGET_OPENING'

    @property
    def request_prefix(self):return 'v12:opening:'

    @property
    def identity(self):
        return dict(authorization_id=self.authorization_id,day=self.day,
                    codes=sorted(self.allowed_codes),side='BUY',
                    prior_trial=self.prior_trial.identity,prior_qdii_id=self.prior_qdii_id)

    @property
    def folder(self):
        return AUTH_ROOT/digest(['v12','simulation-8001','domestic-opening',self.authorization_id])

    def progress(self,gate,plan,raw_config):
        shares,debit=super().progress(gate,plan,raw_config)
        prior_scope=QdiiOpeningAuthorization(self.prior_qdii_id,self.day,self.prior_trial)
        prior=json.loads((prior_scope.folder/'execution_state.json').read_text(encoding='utf8'))
        expected=dict(day=self.day,strategy='v12',plan_id=plan['plan_id'],
                      config=digest(raw_config),qdii_opening=prior_scope.identity)
        if prior.get('identity')!=expected or len(prior.get('requests',{}))!=2:
            raise Stop('Confirmed two-QDII opening journal required')
        if {entry['request']['stock_code'] for entry in prior['requests'].values()}!=QDII:
            raise Stop('Prior QDII scope contains unexpected securities')
        planner=SimpleNamespace(gate=gate,plan=plan,shares=shares,confirmed_progress_debit=debit,
                                goals={c:money(v,c) for c,v in plan['amounts'].items()})
        # This is a local read-only journal copy. Never rewrite prior authorizations.
        prior_scope.confirmed_progress(planner,SimpleNamespace(data=prior,save=lambda:None))
        if any(entry['last']['filled']!=entry['request']['volume'] for entry in prior['requests'].values()):
            raise Stop('Prior QDII opening is not completely filled')
        return planner.shares,planner.confirmed_progress_debit

    def select(self,legs):
        if any(leg.side=='SELL' for leg in legs):
            raise Stop('Domestic opening cannot omit required sells')
        selected=[leg for leg in legs if leg.code in self.allowed_codes and leg.side=='BUY']
        if len(selected)!=8:raise Stop('Expected the eight domestic opening legs')
        return selected

    def request_id(self,leg,attempt):
        return self.request_prefix+digest(self.identity)[:24]+':'+leg.key+':'+str(attempt)

    def check_submit(self,request,state,planner):
        code=request.get('stock_code');quantity=request.get('volume');rid=request.get('request_id')
        known=state.data['requests']
        prefix=self.request_prefix+digest(self.identity)[:24]+':'+str(code)+'B:'
        if (code not in self.allowed_codes or request.get('direction')!=23
                or type(quantity) is not int or quantity<=0 or quantity%100
                or rid not in known or known[rid]['request']!=request
                or request.get('order_remark')!=rid or not rid.startswith(prefix)):
            raise Stop('DOMESTIC_OPENING_AUTHORIZATION_MISMATCH')
        if (quantity+planner.shares[code])*money(request.get('limit_price'),'limit')>planner.goals[code]:
            raise Stop('Domestic request plus starting holdings exceeds target')


@dataclass(frozen=True)
class OpeningCompletionAuthorization(DomesticOpeningAuthorization):
    """Explicit one-time live-ask completion after prior domestic orders settle."""
    prior_domestic_id: str = 'v12-domestic-target-20261109'

    @property
    def allowed_codes(self):return frozenset(('512890.SH','159981.SZ','159985.SZ'))

    @property
    def counterparty_buy_codes(self):return frozenset(('512890.SH','159981.SZ'))

    @property
    def identity_key(self):return 'opening_completion'

    @property
    def scope_name(self):return 'ONE_TIME_INITIAL_COMPLETION'

    @property
    def request_prefix(self):return 'v12:completion:'

    @property
    def identity(self):
        return dict(authorization_id=self.authorization_id,day=self.day,codes=sorted(self.allowed_codes),
                    side='BUY',prior_trial=self.prior_trial.identity,prior_qdii_id=self.prior_qdii_id,
                    prior_domestic_id=self.prior_domestic_id,
                    one_time_counterparty_buy_codes=sorted(self.counterparty_buy_codes),limit_bps=30)

    @property
    def folder(self):return AUTH_ROOT/digest(['v12','simulation-8001','initial-completion',self.authorization_id])

    def progress(self,gate,plan,raw_config):
        shares,debit=super().progress(gate,plan,raw_config)
        prior_scope=DomesticOpeningAuthorization(self.prior_domestic_id,self.day,self.prior_trial,self.prior_qdii_id)
        prior=json.loads((prior_scope.folder/'execution_state.json').read_text(encoding='utf8'))
        expected=dict(day=self.day,strategy='v12',plan_id=plan['plan_id'],config=digest(raw_config),
                      domestic_opening=prior_scope.identity)
        if prior.get('identity')!=expected:raise Stop('Prior domestic plan identity mismatch')
        planner=SimpleNamespace(gate=gate,plan=plan,shares=shares,confirmed_progress_debit=debit,
                                goals={c:money(v,c) for c,v in plan['amounts'].items()})
        prior_scope.confirmed_progress(planner,SimpleNamespace(data=prior,save=lambda:None))
        return planner.shares,planner.confirmed_progress_debit

    def select(self,legs):
        if any(leg.side=='SELL' for leg in legs):raise Stop('Initial completion cannot omit sells')
        return [leg for leg in legs if leg.code in self.allowed_codes and leg.side=='BUY']
