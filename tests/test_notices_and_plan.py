"""Public-discovery fixtures, verified terms, raw returns and nightly admission; offline only."""

import json
from datetime import datetime, time
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
import numpy as np
import pandas as pd
from v12 import announcements as ann
from v12.config import CODES
from v12.events import CN
from v12.execute import execute
from v12.publish import build_plan, load_plan, prepare_market, publish
from v12.risk import target
from test_gateway_sim import Sim, Clock, A, REF, DAY

NOW = datetime(2026, 11, 4, 18, tzinfo=CN)
EMPTY = "<table><tr><th>权益登记日</th></tr><tr><td>暂无分红记录</td></tr></table><table><tr><th>拆分折算日</th></tr></table>"


class PublicSource:
    def __init__(self):
        self.rows = {
            c: [dict(FUNDCODE=c[:6], ID="listing", TITLE="上市公告", PUBLISHDATE="2021-01-01")]
            for c in CODES.values()
        }
        self.html = {c: EMPTY for c in CODES.values()}

    def fetch(self, url):
        parts = urlsplit(url)
        if parts.hostname == "api.fund.eastmoney.com":
            q = parse_qs(parts.query)
            c = q["fundcode"][0]
            n = int(q["pageIndex"][0])
            rows = self.rows[next(code for code in self.rows if code.startswith(c))]
            return json.dumps(
                dict(PageIndex=n, TotalCount=len(rows), Data=rows[(n - 1) * 100 : n * 100], ErrCode=0)
            ).encode()
        c = parts.path.split("_")[-1][:6]
        return self.html[next(code for code in self.rows if code.startswith(c))].encode()

    def notice(self, i, title="收益分配公告", code=A):
        return dict(FUNDCODE=code[:6], ID=str(i), TITLE=title, PUBLISHDATE=REF)


class DiscoveryPlanTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.file = self.root / "discovery.json"
        self.src = PublicSource()
        self.dates = pd.bdate_range(end=DAY, periods=65).strftime("%Y-%m-%d").tolist()
        self.settings = dict(start=DAY, calendar=self.dates)
        self.sim = Sim(Clock(), {})
        self.inputs = self.root / "day"

    def scan(self):
        return ann.scan(self.file, REF, "2026-11-03", self.src.fetch, NOW)

    def test_verified_history_and_display_precision_do_not_change_plan_terms(self):
        rows = {}

        def put(code, kind, day, **fields):
            key = f"{code}/{kind}/{day}"
            rows[key] = dict(code=code, kind=kind, date=day, relevant=True,
                             fields=fields, revision=ann.digest(fields),
                             source="https://example.org/event-table")
            return key

        def dividend(day, ex, payment, cash):
            return put("512100.SH", "dividend", day, 年份=day[:4] + "年", 权益登记日=day,
                       除息日=ex, 分红发放日=payment, 每10份分红=f"每10份派现金{cash}元")

        def split(code, day, ratio):
            return put(code, "split", day, 年份=day[:4] + "年", 拆分折算日=day,
                       拆分类型="份额折算", 拆分折算比例=ratio)

        original = put("518880.SH", "split", "2017-01-01", 拆分折算比例="1:1.05")
        with patch.object(ann, "fund_index", side_effect=lambda code, fetch: {
            key: row for key, row in rows.items() if row["code"] == code
        }):
            base = ann.terms_identity(self.scan(), REF, NOW)
            put("518880.SH", "split", "2017-01-01", 拆分折算比例="1：1.0500")
            dividend("2025-01-14", "2025-01-15", "2025-01-20", "0.3700")
            dividend("2026-01-16", "2026-01-19", "2026-01-22", "0.4100")
            split("512100.SH", "2022-09-02", "1:0.3656")
            split("518880.SH", "2013-07-24", "1:0.3776")
            self.assertEqual(ann.terms_identity(self.scan(), REF, NOW), base)

            changed_date = dividend("2026-01-16", "2026-01-19", "2026-01-23", "0.4100")
            changed_cash = dividend("2025-01-14", "2025-01-15", "2025-01-20", "0.3701")
            changed_ratio = split("512100.SH", "2022-09-02", "1:0.3657")
            new = split("518880.SH", "2026-11-04", "1:0.3776")
            del rows[original]
            pending = self.scan()["pending"]
            self.assertEqual({p["id"] for p in pending.values()},
                             {changed_date, changed_cash, changed_ratio, new, original})

    def test_same_day_recovery_keeps_previous_session_targets_and_actual_time(self):
        state=self.scan()
        prepare_market(self.settings,state,DAY,self.inputs,fetch=self.bars,now=NOW)
        original=build_plan(self.inputs,state,self.close_view(),NOW)
        morning=datetime(2026,11,5,9,40,tzinfo=CN)
        recovered=build_plan(self.inputs,state,self.close_view(),morning,same_day_recovery=True)
        for key in ('weights','scale','cash_weight','amounts','sides','prices','reference_shares'):
            self.assertEqual(recovered[key],original[key])
        self.assertEqual(recovered['prepared_at'],morning.isoformat())
        self.assertEqual(recovered['decision_date'],REF)
        path=self.root/'recovered.json';publish(path,recovered)
        self.assertEqual(load_plan(path,DAY),recovered)
        with self.assertRaises(ValueError):build_plan(self.inputs,state,self.close_view(),morning)

    def test_reconstruction_uses_yesterday_prices_and_today_observation_time(self):
        state=self.scan()
        prepare_market(self.settings,state,DAY,self.inputs,fetch=self.bars,now=NOW)
        view=self.close_view()
        original=build_plan(self.inputs,state,view,NOW)
        morning=datetime(2026,11,5,9,10,tzinfo=CN)
        view["broker_observation_at"]=morning.timestamp()
        view["market_value"]="1"
        view["economic_equity"]=str(D(view["accounting_cash"])+1)
        recovered=build_plan(self.inputs,state,view,morning,same_day_recovery=True,
                             reconstructed_at=morning)
        self.assertEqual(D(recovered["reference_nav"]),D(original["reference_nav"]))
        self.assertEqual(recovered["sides"],original["sides"])
        self.assertEqual(recovered["view_asof"],morning.isoformat())
        self.assertEqual(recovered["close_source"],"RECONSTRUCTED_UNTRADED")
        path=self.root/"reconstructed.json";publish(path,recovered)
        self.assertEqual(load_plan(path,DAY),recovered)

    def test_same_day_recovery_rejects_wrong_day_or_closed_window(self):
        state=self.scan()
        prepare_market(self.settings,state,DAY,self.inputs,fetch=self.bars,now=NOW)
        for when in (NOW,datetime(2026,11,5,14,55,tzinfo=CN)):
            with self.subTest(when=when),self.assertRaisesRegex(ValueError,'Same-day recovery'):
                build_plan(self.inputs,state,self.close_view(),when,same_day_recovery=True)

    def test_recovery_loader_rejects_backdated_preparation(self):
        state=self.scan()
        prepare_market(self.settings,state,DAY,self.inputs,fetch=self.bars,now=NOW)
        plan=build_plan(self.inputs,state,self.close_view(),datetime(2026,11,5,9,40,tzinfo=CN),same_day_recovery=True)
        plan['prepared_at']=NOW.isoformat()
        from v12.config import digest
        plan['plan_id']=digest({k:v for k,v in plan.items() if k!='plan_id'})
        path=self.root/'bad-recovery.json';publish(path,plan)
        with self.assertRaisesRegex(ValueError,'recovery publication time'):load_plan(path,DAY)

    def test_event_table_requires_two_consecutive_identical_reads_with_one_bounded_retry(self):
        original=self.src.fetch
        changed=EMPTY.replace('暂无分红记录','尚无分红记录')
        seen=[EMPTY.encode(),changed.encode(),changed.encode()]
        calls=[]
        def fetch(url):
            if 'fundf10.eastmoney.com' in url:
                calls.append(url);return seen.pop(0)
            return original(url)
        ann.fund_index(A,fetch)
        self.assertEqual(len(calls),3)
        seen[:]=[EMPTY.encode(),changed.encode(),EMPTY.encode(),changed.encode()];calls.clear()
        with self.assertRaisesRegex(ValueError,'inconsistent independent event table'):
            ann.fund_index(A,fetch)
        self.assertEqual(len(calls),4)

    def bars(self, code, first, last):
        assert first == self.dates[0] and last == REF
        result = []
        for i, d in enumerate(self.dates[:-1]):
            price = 5.0 if i % 2 else 5.04
            if code == A and d < REF:
                price += 0.1
            result.append(
                dict(
                    time=datetime.combine(pd.Timestamp(d).date(), time(15), CN).timestamp() * 1000,
                    open=price,
                    close=price,
                    low=price,
                    high=price,
                    preClose=result[-1]["close"] if result else price,
                    volume=200,
                )
            )
        return result

    def close_view(self):
        view = self.sim.view()
        view["broker_observation_at"] = NOW.timestamp()
        return view

    def test_scan_review_terms_prepare_publish(self):
        self.src.rows[A] = [self.src.notice(i, "例行报告") for i in range(100)] + [self.src.notice(100)]
        state = self.scan()
        self.assertEqual(len(state["changes"]), 101)
        self.assertEqual(len(state["pending"]), 1)
        with self.assertRaises(ValueError):
            prepare_market(self.settings, state, DAY, self.inputs, fetch=self.bars, now=NOW)
        rev = next(iter(state["pending"]))
        cash = dict(
            key="csi300",
            record_date=self.dates[-3],
            ex_date=REF,
            payment_date=DAY,
            cash_per_actual_share=0.1,
        )
        ann.review(
            self.file,
            [
                dict(
                    revision=rev,
                    decision="accept",
                    official_source="https://fund.example/official",
                    note="fixture reviewed",
                    event=cash,
                )
            ],
            NOW,
        )
        state = self.scan()
        self.assertFalse(state["pending"])
        self.assertFalse(state["changes"])
        prepare_market(self.settings, state, DAY, self.inputs, fetch=self.bars, now=NOW)
        returns = pd.read_csv(self.inputs / "returns.csv", index_col=0)
        self.assertAlmostEqual(returns.iloc[-1]["csi300"], 5.1 / 5.14 - 1)
        plan = build_plan(self.inputs, state, self.close_view(), NOW)
        self.assertEqual(plan["weights"], target(returns)["weights"])
        self.assertEqual(plan["decision_date"], REF)
        file = self.root / "plan.json"
        publish(file, plan)
        publish(file, plan)
        self.assertEqual(load_plan(file, DAY), plan)
        with self.assertRaises(ValueError):
            publish(file, {**plan, "reference_nav": "500001"})
        # An amended official notice requires a new review. Earlier terms do not silently pass.
        self.src.rows[A][-1]["TITLE"] = "收益分配更正公告"
        dirty = self.scan()
        self.assertEqual(len(dirty["pending"]), 1)
        with self.assertRaises(ValueError):
            build_plan(self.inputs, dirty, self.close_view(), NOW)

    def test_interrupted_or_invalid_pagination_blocks_publication(self):
        self.scan()
        self.src.rows[A] = [self.src.notice(0), self.src.notice(0)]
        with self.assertRaises(ValueError):
            self.scan()
        self.assertEqual(ann.read(self.file)["status"], "INCOMPLETE")
        with self.assertRaises(ValueError):
            ann.reviewed_actions(ann.read(self.file), REF, NOW)

    def test_table_disagrees_or_missing(self):
        calls = []

        def f(url):
            if "fhsp_" in url:
                calls.append(url)
                if len(calls) % 2 == 0:
                    return EMPTY.replace("暂无分红记录", "2026-11-04").encode()
            return self.src.fetch(url)

        with self.assertRaises(ValueError):
            ann.scan(self.file, REF, "2026-11-03", f, NOW)
        with self.assertRaises(ValueError):
            ann.economic_tables(b"<table></table>")

    def test_table_detects_dividend_without_title_hit(self):
        self.src.html[A] = EMPTY.replace("暂无分红记录", REF)
        state = self.scan()
        self.assertEqual(next(iter(state["pending"].values()))["item"]["kind"], "dividend")

    def test_partial_market_history_no_plan_no_gateway(self):
        state = self.scan()
        with self.assertRaises(ValueError):
            prepare_market(
                self.settings, state, DAY, self.inputs, fetch=lambda *a: self.bars(*a)[:-1], now=NOW
            )
        self.assertFalse(self.inputs.exists())
        p = self.root / "plan.json"
        r = execute(
            p,
            self.root / "run",
            lambda: self.fail("unexpected gateway call"),
            mode="send",
            now=Clock().now,
        )
        self.assertEqual(r["status"], "NOTHING_TO_DO")

    def test_complete_nightly_to_fake_gateway(self):
        state = self.scan()
        prepare_market(self.settings, state, DAY, self.inputs, fetch=self.bars, now=NOW)
        plan = build_plan(self.inputs, state, self.close_view(), NOW)
        path = self.root / "plan.json"
        publish(path, plan)
        result = execute(
            path,
            self.root / "execution",
            lambda: self.sim.client(),
            mode="send",
            notices=self.file,
            now=self.sim.clock.now,
            sleep=self.sim.clock.sleep,
        )
        self.assertTrue(result["rows"])
        self.assertEqual(
            sum(r["filled"] for r in result["rows"]), sum(t["traded_volume"] for t in self.sim.history)
        )
        self.assertAlmostEqual(float(result["marked_equity"]), 500000 - 5 * len(self.sim.history))
        self.assertGreaterEqual(self.sim.cash, 0)

    def test_stale_coverage_and_split_adjusted_returns(self):
        state = self.scan()
        stale = {**state, "observed_at": REF + "T16:59:59+08:00"}
        with self.assertRaises(ValueError):
            ann.reviewed_actions(stale, REF, NOW)
        split = dict(
            key="gold",
            effective_date=self.dates[-3],
            new_shares_per_old_share=2,
            event_id="fixture-split",
        )
        cfg = {**self.settings, "splits": [split]}

        def bars(*args):
            rows = self.bars(*args)
            if args[0] == CODES["gold"]:
                for row in rows[:-2]:
                    for field in ("open", "close", "low", "high"):
                        row[field] *= 2
                for i in range(1, len(rows)):
                    rows[i]["preClose"] = rows[i - 1]["close"]
            return rows

        prepare_market(cfg, state, DAY, self.inputs, fetch=bars, now=NOW)
        r = pd.read_csv(self.inputs / "returns.csv", index_col=0)
        np.testing.assert_allclose(r.gold, r.sp500)

    def test_unreviewed_ex_rights_gap_blocks_input_publication(self):
        state = self.scan()

        def bars(*args):
            rows = self.bars(*args)
            if args[0] == CODES["nasdaq"]:
                last = rows[-1]
                for field in ("open", "close", "low", "high", "preClose"):
                    last[field] /= 5
            return rows

        with self.assertRaisesRegex(ValueError, r"513100\.SH .*unexplained ex-rights reference"):
            prepare_market(self.settings, state, DAY, self.inputs, fetch=bars, now=NOW)
        self.assertFalse(self.inputs.exists())

    def test_reviewed_split_during_halt_accepts_exchange_reference_on_resumption(self):
        code, day = CODES["gold"], self.dates[-3]
        cfg = {**self.settings,
               "confirmed_halts": {day: {code: {"source": "fixture", "known_at": day + "T15:00:00+08:00"}}},
               "splits": [dict(key="gold", effective_date=day, new_shares_per_old_share=2)]}

        def bars(*args):
            rows = self.bars(*args)
            if args[0] == code:
                rows.pop(-2)
                for row in rows[:-1]:
                    for field in ("open", "close", "low", "high", "preClose"):
                        row[field] *= 2
                rows[-1]["preClose"] = rows[-2]["close"] / 2 + .01
            return rows

        prepare_market(cfg, self.scan(), DAY, self.inputs, fetch=bars, now=NOW)
        returns = pd.read_csv(self.inputs / "returns.csv", index_col=0)
        self.assertEqual(returns.loc[day, "gold"], 0)

    def test_closing_equity_and_strict_buffer(self):
        state = self.scan()
        prepare_market(self.settings, state, DAY, self.inputs, fetch=self.bars, now=NOW)
        wrong = self.close_view()
        wrong["market_value"] = "1"
        wrong["economic_equity"] = str(D(wrong["accounting_cash"]) + 1)
        with self.assertRaisesRegex(ValueError, "closing NAV"):
            build_plan(self.inputs, state, wrong, NOW)
        future = self.close_view()
        future["broker_observation_at"] += 60
        with self.assertRaisesRegex(ValueError, "closing observation"):
            build_plan(self.inputs, state, future, NOW)
        # Scale=1 in this low-volatility history. First asset goal is 10,500, holding 10,000.
        view = self.close_view()
        view.update(
            available_cash="130000",
            accounting_cash="130000",
            market_value="10000",
            economic_equity="140000",
            positions=[dict(security=A, quantity=2000, sellable=2000, blocked=False,
                            position_mode="shared", symbol_busy=False, cost_amount="10000",
                            account_quantity=2000, broker_quantity=2000)],
        )
        plan = build_plan(self.inputs, state, view, NOW)
        self.assertEqual(plan["sides"][A], "HOLD")
        view.update(available_cash="130001", accounting_cash="130001", economic_equity="140001")
        self.assertEqual(build_plan(self.inputs, state, view, NOW)["sides"][A], "BUY")
        view["dividend_receivable"] = "20"
        plan = build_plan(self.inputs, state, view, NOW)
        self.assertEqual(D(plan["reference_nav"]), D("140021"))
        returns = pd.read_csv(self.inputs / "returns.csv", index_col=0)
        returns.iloc[:-1].to_csv(self.inputs / "returns.csv")
        with self.assertRaisesRegex(ValueError, "signal inputs"):
            build_plan(self.inputs, state, view, NOW)
