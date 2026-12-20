import json
import os
import tempfile
import unittest
from dataclasses import replace

from daytrader.config import Config, default_config
from daytrader.killswitch import KillSwitch
from decimal import Decimal
from daytrader.risk import AccountState, evaluate, proposal_hash

CFG = default_config()


def proposal(**kw):
    p = {"symbol": "AAPL", "side": "buy", "size": 10, "entry": 100.0,
         "stop": 99.0, "target": 102.0}
    p.update(kw)
    return p


def state(**kw):
    s = dict(equity=10000.0, open_exposure=0.0, trades_today=0,
             losses_today=0, realized_pnl_today=0.0, kill_switch=False)
    s.update(kw)
    return AccountState(**s)


class ConfigTests(unittest.TestCase):
    def test_frozen(self):
        with self.assertRaises(Exception):
            CFG.max_trades_per_day = 99

    def test_hash_stable_and_sensitive(self):
        self.assertEqual(CFG.config_hash(), default_config().config_hash())
        self.assertNotEqual(CFG.config_hash(),
                            replace(CFG, max_trades_per_day=4).config_hash())
        self.assertEqual(len(CFG.config_hash()), 64)

    def test_spec_fixed_values(self):
        self.assertEqual(CFG.risk_per_trade_pct, 1)
        self.assertEqual(CFG.min_reward_multiple, 2)
        self.assertEqual(CFG.max_trades_per_day, 3)
        self.assertEqual(CFG.max_losses_per_day, 2)
        self.assertEqual(CFG.account_size, 10000)


class LimitTable(unittest.TestCase):
    # (name, proposal overrides, state overrides, expected approved, reason fragment)
    CASES = [
        ("ok", {}, {}, True, None),
        ("ok_at_risk_cap", {"size": 100, "entry": 10.0, "stop": 9.0,
                           "target": 12.0}, {}, True, None),
        ("size_over_risk_cap", {"size": 101, "entry": 10.0, "stop": 9.0,
                                "target": 12.0}, {}, False, "risk per trade"),
        ("size_zero", {"size": 0}, {}, False, "size"),
        ("size_negative", {"size": -5}, {}, False, "size"),
        ("size_fractional", {"size": 1.5}, {}, False, "size"),
        ("position_over_cap", {"size": 60, "stop": 99.5, "entry": 100.0,
                               "target": 101.0}, {}, False, "position size"),
        ("exposure_over_cap", {}, {"open_exposure": 4500.0}, False, "exposure"),
        ("exposure_at_cap", {"size": 10}, {"open_exposure": 4000.0}, True, None),
        ("third_trade_ok", {}, {"trades_today": 2}, True, None),
        ("fourth_trade", {}, {"trades_today": 3}, False, "trades"),
        ("one_loss_ok", {}, {"losses_today": 1}, True, None),
        ("two_losses", {}, {"losses_today": 2}, False, "losing trades"),
        ("daily_loss_below", {}, {"realized_pnl_today": -199.0}, True, None),
        ("daily_loss_hit", {}, {"realized_pnl_today": -200.0}, False, "daily loss"),
        ("daily_gain_ok", {}, {"realized_pnl_today": 500.0}, True, None),
        ("no_stop", {"stop": None}, {}, False, "stop"),
        ("missing_stop_key", {"stop": "DEL"}, {}, False, "stop"),
        ("zero_stop", {"stop": 0}, {}, False, "stop"),
        ("stop_at_entry", {"stop": 100.0}, {}, False, "stop"),
        ("stop_above_entry", {"stop": 101.0}, {}, False, "stop"),
        ("reward_too_small", {"target": 101.9}, {}, False, "reward"),
        ("reward_exact_2r", {"target": 102.0}, {}, True, None),
        ("no_target", {"target": None}, {}, False, "target"),
        ("short_side", {"side": "sell"}, {}, False, "long only"),
        ("kill_switch", {}, {"kill_switch": True}, False, "kill switch"),
        ("bad_entry", {"entry": 0}, {}, False, "entry"),
        ("non_numeric", {"entry": "abc"}, {}, False, "entry"),
    ]

    def test_table(self):
        for name, pov, sov, ok, frag in self.CASES:
            with self.subTest(name):
                p = proposal(**{k: v for k, v in pov.items() if v != "DEL"})
                for k, v in pov.items():
                    if v == "DEL":
                        del p[k]
                d = evaluate(p, state(**sov), CFG)
                self.assertEqual(d.approved, ok, d.reasons)
                if ok:
                    self.assertEqual(d.reasons, [])
                else:
                    self.assertTrue(any(frag in r for r in d.reasons), d.reasons)

    def test_multiple_reasons_collected(self):
        d = evaluate(proposal(stop=None), state(trades_today=3, kill_switch=True), CFG)
        self.assertFalse(d.approved)
        self.assertGreaterEqual(len(d.reasons), 3)

    def test_decimal_precision_at_cap(self):
        # 100 / (1.1 - 1.0) floors to 999 with naive floats
        d = evaluate(proposal(size=1000, entry=1.1, stop=1.0, target=1.3),
                     state(), CFG)
        self.assertTrue(d.approved, d.reasons)


class RecordTests(unittest.TestCase):
    def test_decision_carries_hashes(self):
        p = proposal()
        d = evaluate(p, state(), CFG)
        self.assertEqual(d.config_hash, CFG.config_hash())
        self.assertEqual(d.proposal_hash, proposal_hash(p))
        self.assertNotEqual(proposal_hash(p), proposal_hash(proposal(size=11)))
        json.dumps(d.to_dict())

    def test_rejected_also_carries_hashes(self):
        d = evaluate(proposal(stop=None), state(), CFG)
        self.assertEqual(d.config_hash, CFG.config_hash())

    def test_does_not_mutate_inputs(self):
        p = proposal()
        before = dict(p)
        evaluate(p, state(), CFG)
        self.assertEqual(p, before)


class VetoNeverApprove(unittest.TestCase):
    def test_agent_can_veto_allowed_trade(self):
        d = evaluate(proposal(), state(), CFG, agent_verdict="reject",
                     agent_reason="earnings today")
        self.assertFalse(d.approved)
        self.assertTrue(any("earnings today" in r for r in d.reasons))

    def test_agent_cannot_approve_forbidden_trade(self):
        d = evaluate(proposal(stop=None), state(), CFG, agent_verdict="approve")
        self.assertFalse(d.approved)

    def test_agent_cannot_override_each_limit(self):
        for name, pov, sov, ok, _ in LimitTable.CASES:
            if ok:
                continue
            with self.subTest(name):
                p = proposal(**{k: v for k, v in pov.items() if v != "DEL"})
                for k, v in pov.items():
                    if v == "DEL":
                        del p[k]
                d = evaluate(p, state(**sov), CFG, agent_verdict="approve")
                self.assertFalse(d.approved)

    def test_agent_approve_or_none_leaves_rule_result(self):
        for v in (None, "approve"):
            self.assertTrue(evaluate(proposal(), state(), CFG, agent_verdict=v).approved)

    def test_unknown_verdict_is_a_veto(self):
        self.assertFalse(evaluate(proposal(), state(), CFG, agent_verdict="maybe").approved)


class KillSwitchTests(unittest.TestCase):
    def test_engage_persists_until_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "kill")
            ks = KillSwitch(path)
            self.assertFalse(ks.is_engaged())
            ks.engage("manual")
            self.assertTrue(KillSwitch(path).is_engaged())
            self.assertEqual(KillSwitch(path).reason(), "manual")
            ks.clear()
            self.assertFalse(KillSwitch(path).is_engaged())

    def test_clear_when_not_engaged_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            KillSwitch(os.path.join(d, "kill")).clear()


class HashNormalisationTests(unittest.TestCase):
    def test_numeric_types_hash_equal(self):
        hs = {proposal_hash(proposal(entry=e, stop=s, target=t, size=z))
              for e, s, t, z in ((100, 99, 102, 10),
                                 (100.0, 99.0, 102.0, 10.0),
                                 (Decimal("100.0"), Decimal("99.00"), Decimal("102"), Decimal("10")))}
        self.assertEqual(len(hs), 1)

    def test_different_values_still_differ(self):
        self.assertNotEqual(proposal_hash(proposal(entry=100.5)),
                            proposal_hash(proposal(entry=100)))

    def test_bool_and_strings_not_coerced(self):
        self.assertNotEqual(proposal_hash(proposal(size=True)), proposal_hash(proposal(size=1)))
        self.assertNotEqual(proposal_hash(proposal(symbol="AAPL")), proposal_hash(proposal(symbol="MSFT")))


if __name__ == "__main__":
    unittest.main()
