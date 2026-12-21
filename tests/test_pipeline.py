import ast
import copy
import json
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from daytrader import pipeline as pipeline_module
from daytrader.config import default_config
from daytrader.killswitch import KillSwitch
from daytrader.levels import VolumeProfile
from daytrader.market_data import Bar
from daytrader.pipeline import (
    PROPOSALS, RISK_DECISIONS, SIGNALS, ANALYSIS, WORKER_ID, Pipeline, SyntheticBars,
    ReplayStrategist, brief_hash, template_strategist,
)
from daytrader.risk import AccountState, RiskDecision, proposal_hash
from daytrader.store import Store, TaskState
from daytrader.strategy import (
    StrategyParams, bin_size_for, check_trend, completed, find_setup, is_bullish_engulfing,
    is_hammer, parse_as_of, position_size, resistance_levels,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "synthetic_day.json")
AS_OF = "2026-12-21T15:30:00+00:00"  # 10:30 New York
PARAMS = StrategyParams(watchlist=("UPTR", "FLAT", "DOWN"))
NY = ZoneInfo("America/New_York")


def load():
    with open(FIXTURE) as f:
        return json.load(f, parse_float=D)


def bar(o, h, l, c, v=1000, start=None):
    return Bar(start or datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc),
               D(str(o)), D(str(h)), D(str(l)), D(str(c)), v)


class Harness:
    def __init__(self, test, data=None, strategist=template_strategist, state=None):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.store = Store(os.path.join(self.dir.name, "s.db"))
        test.addCleanup(self.store.close)
        self.kill = KillSwitch(os.path.join(self.dir.name, "kill"))
        self.state = state or AccountState(equity=10000)
        self.pipe = Pipeline(self.store, SyntheticBars(data or load()), strategist,
                             default_config(), self.kill, lambda: self.state, PARAMS)

    def run(self):
        self.pipe.enqueue_day(AS_OF)
        return self.pipe.run()

    def records(self, kind):
        return [r for t in self.store.list_tasks() for r in self.store.records_for_task(t["id"])
                if r["kind"] == kind]


def strip_refs(payload):
    return {k: v for k, v in payload.items() if k != "refs"}


class TestStrategyRules(unittest.TestCase):
    def test_bin_size_is_a_tenth_of_a_percent_never_under_a_cent(self):
        p = StrategyParams()
        self.assertEqual(bin_size_for(D("100"), p), D("0.10"))
        self.assertEqual(bin_size_for(D("2"), p), D("0.01"))

    def test_completed_drops_bars_still_forming(self):
        a = bar(1, 1, 1, 1, start=datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc))
        b = bar(1, 1, 1, 1, start=datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc))
        c = bar(1, 1, 1, 1, start=datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc))
        got = completed([a, b, c], parse_as_of(AS_OF), timedelta(minutes=15))
        self.assertEqual(got, [a, b])

    def test_as_of_needs_a_time_zone(self):
        with self.assertRaises(ValueError):
            parse_as_of("2026-12-21T10:30:00")

    def test_hammer_and_engulfing(self):
        self.assertTrue(is_hammer(bar(99.5, 99.6, 98.6, 99.55)))
        self.assertFalse(is_hammer(bar(99.5, 100.5, 99.4, 100.4)))   # long upper wick, no lower
        self.assertFalse(is_hammer(bar(99.55, 99.6, 98.6, 99.5)))    # bearish close
        prev = bar(100, 100.1, 99, 99.2)
        self.assertTrue(is_bullish_engulfing(prev, bar(99.1, 100.5, 99.0, 100.2)))
        self.assertFalse(is_bullish_engulfing(prev, bar(99.5, 100.5, 99.4, 100.0)))

    def test_position_size_is_risk_then_capped(self):
        cfg = default_config()
        # risk: 100 / 1.11 = 90 shares, but 25% of 10000 at 99.61 allows only 25
        self.assertEqual(position_size(D("99.61"), D("98.50"), 10000, 0, cfg), 25)
        # risk binds when the stop is wide: 100 / 10 = 10
        self.assertEqual(position_size(D("50"), D("40"), 10000, 0, cfg), 10)
        # exposure room binds: 5000 - 4900 = 100 -> 1 share at 99
        self.assertEqual(position_size(D("99"), D("98"), 10000, 4900, cfg), 1)
        self.assertEqual(position_size(D("99"), D("98"), 10000, 5000, cfg), 0)

    def test_trend_filter_reasons(self):
        data = load()
        src = SyntheticBars(data)
        daily = src.get_bars("DOWN", "1Day")
        hourly = src.get_bars("DOWN", "1Hour")
        r = check_trend(daily, hourly, PARAMS)
        self.assertFalse(r["ok"])
        self.assertIn("daily close not above the 50-day average", r["reasons"])
        self.assertFalse(check_trend(daily[:10], hourly, PARAMS)["ok"])

    def test_no_setup_outside_the_entry_window(self):
        pipe = Harness(self).pipe
        self.assertEqual(pipe.source.feed, "sip")
        late = parse_as_of("2026-12-21T18:00:00+00:00")  # 13:00 New York
        setup, why = find_setup([bar(1, 1, 1, 1)], {}, late, PARAMS, 2)
        self.assertIsNone(setup)
        self.assertIn("entry window", why[0])


def hand_levels(poc, vah, prior_high):
    """Hand-made S2 levels: the value area low (98.6) is the support the hammer touches."""
    profile = VolumeProfile("X", datetime(2026, 12, 18).date(), "sip", D("0.10"), D("0.70"),
                            D(poc), D("98.6"), D(vah), 1000)
    return {"profile": profile, "prior_high": D(prior_high), "prior_low": D("90"),
            "swing_lows": [], "bin_size": D("0.10")}


class TestPointOfControlResistance(unittest.TestCase):
    """S8's high-volume level is the previous session's point of control.

    The hammer below gives entry 99.61 and stop 98.50, so 2R away is 101.83.
    """

    def target(self, poc, vah="103", prior_high="104"):
        setup, why = find_setup([bar(99.5, 99.6, 98.6, 99.55)], hand_levels(poc, vah, prior_high),
                                parse_as_of(AS_OF), PARAMS, 2)
        self.assertEqual(why, [])
        return setup["target_name"], setup["target"]

    def test_the_candidates_are_vah_prior_day_high_and_poc_only(self):
        self.assertEqual(sorted(resistance_levels(hand_levels("102.05", "103", "104"))), [
            ("point_of_control", D("102.05")), ("prior_day_high", D("104")),
            ("value_area_high", D("103"))])

    def test_the_point_of_control_is_the_target_when_nearest(self):
        self.assertEqual(self.target("102.05"), ("point_of_control", D("102.05")))

    def test_a_point_of_control_exactly_2r_away_counts(self):
        self.assertEqual(self.target("101.83"), ("point_of_control", D("101.83")))

    def test_a_point_of_control_under_2r_away_is_skipped(self):
        self.assertEqual(self.target("101.82"), ("value_area_high", D("103.00")))

    def test_a_nearer_prior_day_high_still_wins(self):
        self.assertEqual(self.target("103.05", vah="104", prior_high="102.5"),
                         ("prior_day_high", D("102.50")))


class TestThinPath(unittest.TestCase):
    def test_one_day_produces_the_four_record_kinds(self):
        h = Harness(self)
        self.assertEqual(h.run(), 5)  # scan, two technical, propose, risk
        self.assertEqual({t["state"] for t in h.store.list_tasks()}, {TaskState.DONE})
        self.assertEqual(len(h.records(SIGNALS)), 1)
        self.assertEqual(len(h.records(ANALYSIS)), 2)
        self.assertEqual(len(h.records(PROPOSALS)), 1)
        self.assertEqual(len(h.records(RISK_DECISIONS)), 1)

    def test_signals_rank_and_explain_rejections(self):
        h = Harness(self)
        h.run()
        sig = h.records(SIGNALS)[0]["payload"]
        self.assertEqual([c["symbol"] for c in sig["candidates"]], ["FLAT", "UPTR"])  # tie by symbol
        self.assertEqual(sig["rejected"][0]["symbol"], "DOWN")
        self.assertIn("daily close not above the 50-day average", sig["rejected"][0]["reasons"])
        self.assertEqual(sig["params"]["watchlist"], ["UPTR", "FLAT", "DOWN"])
        self.assertEqual(sig["params_hash"], PARAMS.params_hash())
        self.assertEqual(sig["feed"], "sip")

    def test_a_symbol_with_no_setup_stops_with_its_reason(self):
        h = Harness(self)
        h.run()
        flat = [r for r in h.records(ANALYSIS) if r["payload"]["symbol"] == "FLAT"][0]["payload"]
        self.assertIsNone(flat["setup"])
        self.assertTrue(flat["skip_reasons"])
        self.assertEqual([p["proposal"]["symbol"] for p in
                          (r["payload"] for r in h.records(PROPOSALS))], ["UPTR"])

    def test_analysis_states_profile_period_and_levels(self):
        h = Harness(self)
        h.run()
        a = [r for r in h.records(ANALYSIS) if r["payload"]["symbol"] == "UPTR"][0]["payload"]
        self.assertEqual(a["profile"]["period"], "regular session 2026-12-18")
        self.assertEqual(a["profile"]["bin_size"], "0.1")
        self.assertEqual(a["levels"]["prior_day_high"], "102.5")
        self.assertEqual(a["setup"]["pattern"], "hammer")

    def test_proposal_carries_size_entry_stop_target_and_thesis(self):
        h = Harness(self)
        h.run()
        p = h.records(PROPOSALS)[0]["payload"]["proposal"]
        self.assertEqual(p, {
            "symbol": "UPTR", "side": "buy", "size": 25, "entry": "99.61", "stop": "98.5",
            "target": "102.5", "thesis": p["thesis"]})
        self.assertIn("UPTR", p["thesis"])
        self.assertIn("98.5", p["thesis"])

    def test_risk_decision_has_hashes_that_match_the_stored_proposal(self):
        h = Harness(self)
        h.run()
        prop = h.records(PROPOSALS)[0]
        risk = h.records(RISK_DECISIONS)[0]["payload"]
        d = RiskDecision(**risk["decision"])
        self.assertTrue(d.approved)
        self.assertEqual(d.proposal_hash, proposal_hash(prop["payload"]["proposal"]))
        self.assertEqual(d.config_hash, default_config().config_hash())
        self.assertEqual(risk["refs"]["proposal"], prop["id"])

    def test_records_have_common_fields_and_pointers_resolve(self):
        h = Harness(self)
        h.run()
        risk = h.records(RISK_DECISIONS)[0]
        self.assertEqual(risk["schema_version"], 1)
        self.assertEqual(len(risk["content_hash"]), 64)
        self.assertTrue(risk["task_id"] and risk["created_at"])
        refs = risk["payload"]["refs"]
        self.assertEqual(h.store.get_record(refs["proposal"])["kind"], PROPOSALS)
        self.assertEqual(h.store.get_record(refs["analysis"])["kind"], ANALYSIS)
        self.assertEqual(h.store.get_record(refs["signals"])["kind"], SIGNALS)

    def test_future_bars_do_not_change_the_answer(self):
        base = Harness(self)
        base.run()
        data = load()
        for tfs in data["bars"].values():
            for tf in ("15Min",):
                tfs[tf] = [r for r in tfs[tf] if r["t"] < "2026-12-21T15:30:00Z"]
        trimmed = Harness(self, data)
        trimmed.run()
        for kind in (SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS):
            self.assertEqual(
                sorted(json.dumps(strip_refs(r["payload"]), sort_keys=True) for r in base.records(kind)),
                sorted(json.dumps(strip_refs(r["payload"]), sort_keys=True) for r in trimmed.records(kind)))

    def test_all_tasks_are_claimed_with_the_one_worker_id(self):
        h = Harness(self)
        h.run()
        self.assertEqual({t["claimed_by"] for t in h.store.list_tasks()}, {WORKER_ID})


class TestReplay(unittest.TestCase):
    def test_replay_from_stored_proposals_reproduces_the_records(self):
        calls = []

        def live(brief):
            calls.append(brief)
            return {"thesis": "Model thesis for %s." % brief["symbol"]}

        first = Harness(self, strategist=live)
        first.run()
        self.assertEqual(len(calls), 1)

        replay = ReplayStrategist.from_records(first.records(PROPOSALS))
        second = Harness(self, strategist=replay)
        second.run()
        self.assertEqual(len(calls), 1)  # the live strategist was not called again
        for kind in (SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS):
            a = sorted(json.dumps(strip_refs(r["payload"]), sort_keys=True) for r in first.records(kind))
            b = sorted(json.dumps(strip_refs(r["payload"]), sort_keys=True) for r in second.records(kind))
            self.assertEqual(a, b, kind)
        self.assertEqual(first.records(RISK_DECISIONS)[0]["payload"]["decision"],
                         second.records(RISK_DECISIONS)[0]["payload"]["decision"])

    def test_replay_without_a_recording_fails_the_task_not_invents_a_thesis(self):
        h = Harness(self, strategist=ReplayStrategist({}))
        h.run()
        failed = h.store.list_tasks(TaskState.FAILED)
        self.assertEqual([t["kind"] for t in failed], ["propose"])
        self.assertEqual(h.records(PROPOSALS), [])
        self.assertEqual(h.records(RISK_DECISIONS), [])

    def test_brief_hash_is_stable(self):
        self.assertEqual(brief_hash({"a": 1, "b": "x"}), brief_hash({"b": "x", "a": 1}))


class TestIdempotenceAndRecovery(unittest.TestCase):
    def test_running_again_creates_nothing_new(self):
        h = Harness(self)
        h.run()
        n_tasks = len(h.store.list_tasks())
        n_records = sum(len(h.records(k)) for k in (SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS))
        h.run()
        self.assertEqual(len(h.store.list_tasks()), n_tasks)
        self.assertEqual(sum(len(h.records(k)) for k in
                             (SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS)), n_records)

    def test_a_crash_mid_task_resumes_and_finishes(self):
        h = Harness(self)
        h.pipe.enqueue_day(AS_OF)
        h.store.claim_task(WORKER_ID)   # a worker died holding the scan task
        h.store.resume()
        h.pipe.run()
        self.assertEqual(len(h.records(RISK_DECISIONS)), 1)

    def test_children_are_made_even_if_the_driver_died_after_a_task_finished(self):
        h = Harness(self)
        h.pipe.enqueue_day(AS_OF)
        task = h.pipe._claim()
        kind, payload = h.pipe._scan(task["payload"])
        h.pipe._complete(task, kind, payload)   # done, but no child tasks yet
        self.assertEqual(len(h.store.list_tasks()), 1)
        h.pipe.run()
        self.assertEqual(len(h.records(RISK_DECISIONS)), 1)


class TestRiskAndFailure(unittest.TestCase):
    def test_engaged_kill_switch_gives_a_rejected_decision_with_reason(self):
        h = Harness(self)
        h.kill.engage("test")
        h.run()
        d = h.records(RISK_DECISIONS)[0]["payload"]["decision"]
        self.assertFalse(d["approved"])
        self.assertTrue(any("kill switch" in r for r in d["reasons"]))

    def test_trade_limit_gives_a_rejected_decision(self):
        h = Harness(self, state=AccountState(equity=10000, trades_today=3))
        h.run()
        d = h.records(RISK_DECISIONS)[0]["payload"]["decision"]
        self.assertFalse(d["approved"])
        self.assertTrue(any("trades today" in r for r in d["reasons"]))

    def test_zero_size_blocks_the_proposal_task(self):
        h = Harness(self, state=AccountState(equity=10000, open_exposure=5000))
        h.run()
        blocked = h.store.list_tasks(TaskState.BLOCKED)
        self.assertEqual([t["kind"] for t in blocked], ["propose"])
        self.assertEqual(h.records(PROPOSALS), [])

    def test_empty_thesis_fails_the_task(self):
        h = Harness(self, strategist=lambda brief: {"thesis": "  "})
        h.run()
        self.assertEqual([t["kind"] for t in h.store.list_tasks(TaskState.FAILED)], ["propose"])

    def test_strategist_cannot_change_the_numbers(self):
        def greedy(brief):
            return {"thesis": "Buy.", "size": 9999, "entry": "1", "stop": "0.5", "target": "500"}
        h = Harness(self, strategist=greedy)
        h.run()
        p = h.records(PROPOSALS)[0]["payload"]
        self.assertEqual(p["proposal"]["size"], 25)
        self.assertEqual(p["strategist"]["output"], {"thesis": "Buy."})

    def test_missing_data_for_a_symbol_is_listed_not_hidden(self):
        data = load()
        del data["bars"]["DOWN"]
        h = Harness(self, data)
        h.run()
        rej = h.records(SIGNALS)[0]["payload"]["rejected"]
        self.assertTrue(rej[0]["reasons"][0].startswith("data:"))


def snapshot(h):
    return {k: sorted(json.dumps(strip_refs(r["payload"]), sort_keys=True) for r in h.records(k))
            for k in (SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS)}


def ny(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=NY)


class TestDailyCompletionAcrossDst(unittest.TestCase):
    """A daily bar starts at New York midnight and is complete from the next one."""

    DAY = timedelta(days=1)

    def day_bar(self, y, m, d):
        return bar(1, 1, 1, 1, start=ny(y, m, d).astimezone(timezone.utc))

    def kept(self, y, m, d, as_of):
        return completed([self.day_bar(y, m, d)], as_of, self.DAY) != []

    def test_normal_day(self):
        self.assertFalse(self.kept(2026, 12, 18, ny(2026, 12, 18, 23, 59)))
        self.assertTrue(self.kept(2026, 12, 18, ny(2026, 12, 19, 0, 0)))

    def test_spring_forward_day_is_23_hours_long(self):
        # 2026-03-08: 02:00 jumps to 03:00. Start + 24h would be 01:00 on the 9th (too late).
        self.assertFalse(self.kept(2026, 3, 8, ny(2026, 3, 8, 23, 59)))
        self.assertTrue(self.kept(2026, 3, 8, ny(2026, 3, 9, 0, 0)))

    def test_fall_back_day_is_25_hours_long(self):
        # 2026-11-01: 02:00 falls back to 01:00. Start + 24h would be 23:00 on the 1st (too early).
        self.assertFalse(self.kept(2026, 11, 1, ny(2026, 11, 1, 23, 30)))
        self.assertFalse(self.kept(2026, 11, 1, ny(2026, 11, 1, 23, 59)))
        self.assertTrue(self.kept(2026, 11, 1, ny(2026, 11, 2, 0, 0)))


class TestLookAhead(unittest.TestCase):
    def base(self):
        h = Harness(self)
        h.run()
        return snapshot(h)

    def changed(self, edit):
        data = load()
        edit(data["bars"]["UPTR"])
        h = Harness(self, data)
        h.run()
        return snapshot(h)

    def test_partial_daily_bar_for_today_is_ignored(self):
        def edit(u):
            u["1Day"].append({"t": "2026-12-21T05:00:00Z", "o": 100, "h": 9999, "l": 1,
                              "c": 5000, "v": 1, "n": 1, "vw": 1})
        self.assertEqual(self.changed(edit), self.base())

    def test_incomplete_hourly_bars_are_ignored(self):
        def edit(u):  # the 10:00 bar ends at 11:00; the 11:00 and 12:00 bars are future
            for t in ("2026-12-21T15:00:00Z", "2026-12-21T16:00:00Z", "2026-12-21T17:00:00Z"):
                u["1Hour"] = [r for r in u["1Hour"] if r["t"] != t]
                u["1Hour"].append({"t": t, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1, "n": 1, "vw": 1})
        self.assertEqual(self.changed(edit), self.base())

    # There is no 5-minute look-ahead test on purpose: previous_session_bars keeps only
    # bars dated before today, so a future 5-minute bar cannot reach the profile whether
    # or not completed() cuts it. The 15-minute path below is where the guard matters.
    def test_future_fifteen_minute_bars_are_ignored(self):
        def edit(u):  # as_of is 10:30 New York: the 10:30 bar has only just begun
            for t in ("2026-12-21T15:30:00Z", "2026-12-21T15:45:00Z", "2026-12-21T19:45:00Z"):
                u["15Min"] = [r for r in u["15Min"] if r["t"] != t]
                u["15Min"].append({"t": t, "o": 1, "h": 9999, "l": 1, "c": 5000,
                                   "v": 10 ** 9, "n": 1, "vw": 1})
        self.assertEqual(self.changed(edit), self.base())

    def test_extended_hours_hourly_bars_do_not_move_the_trend_filter(self):
        def edit(u):  # pre-market and after-hours bars on recent weekdays with wild closes
            for t in ("2026-12-18T13:00:00Z", "2026-12-18T21:00:00Z", "2026-12-18T22:00:00Z",
                      "2026-12-21T12:00:00Z"):
                u["1Hour"].append({"t": t, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1, "n": 1, "vw": 1})
        self.assertEqual(self.changed(edit), self.base())


class TestStaleSignal(unittest.TestCase):
    def test_a_hammer_from_90_minutes_ago_is_not_a_signal(self):
        data = load()
        u = data["bars"]["UPTR"]
        u["15Min"] = [r for r in u["15Min"] if r["t"] < "2026-12-21T15:30:00Z"]  # keep to 10:15
        h = Harness(self, data)
        h.pipe.enqueue_day("2026-12-21T17:00:00+00:00")  # 12:00 New York, inside the window
        h.pipe.run()
        self.assertEqual(h.records(PROPOSALS), [])
        up = [r for r in h.records(ANALYSIS) if r["payload"]["symbol"] == "UPTR"][0]["payload"]
        self.assertIsNone(up["setup"])
        self.assertIn("signal bar is stale", up["skip_reasons"][0])

    def test_the_bar_that_just_ended_is_current_even_mid_next_bar(self):
        h = Harness(self)  # as_of 10:30 exactly: the 10:15 bar just ended
        h.run()
        self.assertEqual(len(h.records(PROPOSALS)), 1)
        h2 = Harness(self)
        h2.pipe.enqueue_day("2026-12-21T15:37:00+00:00")  # 10:37, bar 10:30 not complete yet
        h2.pipe.run()
        self.assertEqual(len(h2.records(PROPOSALS)), 1)


class TestSkippedChecks(unittest.TestCase):
    def test_analysis_says_earnings_was_not_checked(self):
        h = Harness(self)
        h.run()
        for r in h.records(ANALYSIS):
            self.assertEqual(r["payload"]["skipped_checks"], ["earnings"])

    def test_synthetic_marker_is_in_the_fixture(self):
        self.assertIs(load()["_synthetic"], True)


class TestBoundaries(unittest.TestCase):
    def test_pipeline_does_not_import_the_broker_or_the_gate(self):
        for mod in (pipeline_module, __import__("daytrader.strategy", fromlist=["x"])):
            with open(mod.__file__) as f:
                tree = ast.parse(f.read())
            names = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    names |= {a.name for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    names.add(n.module)
            self.assertFalse({"daytrader.broker", "daytrader.gate"} & names, mod.__name__)

    def test_no_secrets_are_read(self):
        with open(pipeline_module.__file__) as f:
            text = f.read()
        self.assertNotIn("environ", text)


if __name__ == "__main__":
    unittest.main()
