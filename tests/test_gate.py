import os
import tempfile
import unittest
from dataclasses import replace

from daytrader.broker import (BrokerError, OrderRefused, PAPER_BASE_URL,
                              PaperClient)
from daytrader.config import default_config
from daytrader.gate import Gate, GateRefused, build_order
from daytrader.killswitch import KillSwitch
import copy
from decimal import Decimal
from daytrader.risk import AccountState, RiskDecision, evaluate, proposal_hash

CFG = default_config()


def proposal(**kw):
    p = {"symbol": "AAPL", "side": "buy", "size": 10, "entry": 100.0,
         "stop": 99.0, "target": 102.0}
    p.update(kw)
    return p


STATE = AccountState(equity=10000.0)


class FakeBroker:
    """Fake Alpaca paper transport. Rejects a repeated client_order_id."""

    def __init__(self):
        self.calls = []
        self.orders = {}

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        path = url[len(PAPER_BASE_URL):]
        if method == "POST" and path == "/v2/orders":
            cid = body["client_order_id"]
            if cid in self.orders:
                return 422, {"message": "client_order_id must be unique"}
            self.orders[cid] = dict(body, id="o%d" % (len(self.orders) + 1))
            return 200, self.orders[cid]
        if path.startswith("/v2/orders:by_client_order_id"):
            cid = path.split("=", 1)[1]
            return (200, self.orders[cid]) if cid in self.orders else (404, None)
        if path.startswith("/v2/orders"):
            return 200, list(self.orders.values())
        if path == "/v2/positions":
            return 200, []
        if path.startswith("/v2/account/activities/FILL"):
            return 200, []
        if path == "/v2/account":
            return 200, {"equity": "10000"}
        return 404, None

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


class GateCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ks = KillSwitch(os.path.join(self.dir.name, "kill"))
        self.fake = FakeBroker()
        self.client = PaperClient(transport=self.fake, credentials=lambda: {})
        self.state = STATE
        self.gate = Gate(self.client, self.ks, CFG, lambda: self.state)

    def approved(self, p):
        d = evaluate(p, STATE, CFG)
        self.assertTrue(d.approved, d.reasons)
        return d


class HappyPath(GateCase):
    def test_approved_order_is_placed_as_bracket_with_stop(self):
        p = proposal()
        out = self.gate.submit(p, self.approved(p))
        self.assertEqual(len(self.fake.posts()), 1)
        order = self.fake.posts()[0][2]
        self.assertEqual(order["order_class"], "bracket")
        self.assertEqual(order["stop_loss"], {"stop_price": "99"})
        self.assertEqual(order["side"], "buy")
        self.assertEqual(out["id"], "o1")

    def test_same_key_twice_creates_one_order(self):
        p = proposal()
        d = self.approved(p)
        a = self.gate.submit(p, d)
        b = self.gate.submit(p, d)
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.fake.orders), 1)
        self.assertEqual(len(self.fake.posts()), 1)

    def test_duplicate_reply_from_broker_returns_existing(self):
        # Lookup misses (race), POST is rejected as duplicate, gate re-reads.
        p = proposal()
        d = self.approved(p)
        self.gate.submit(p, d)
        real = self.client.get_order_by_client_id
        seen = []

        def lookup(cid):
            seen.append(cid)
            return None if len(seen) == 1 else real(cid)
        self.client.get_order_by_client_id = lookup
        out = self.gate.submit(p, d)
        self.assertEqual(out["id"], "o1")
        self.assertEqual(len(self.fake.orders), 1)


class Refusals(GateCase):
    posts_before = 0

    def refused(self, p, d):
        self.posts_before = len(self.fake.posts())
        with self.assertRaises(GateRefused) as cm:
            self.gate.submit(p, d)
        self.assertEqual(len(self.fake.posts()), self.posts_before)
        return cm.exception.reasons

    def test_missing_decision(self):
        self.assertIn("no risk decision", self.refused(proposal(), None))

    def test_non_decision_object(self):
        class Fake:
            approved = True
            proposal_hash = proposal_hash(proposal())
            config_hash = CFG.config_hash()
        self.refused(proposal(), Fake())

    def test_rejected_decision(self):
        p = proposal()
        d = replace(self.approved(p), approved=False)
        self.assertIn("risk decision is not approved", self.refused(p, d))

    def test_truthy_but_not_true_approved(self):
        p = proposal()
        d = replace(self.approved(p), approved="yes")
        self.refused(p, d)

    def test_mismatched_hash(self):
        p = proposal()
        d = self.approved(p)
        self.refused(proposal(size=5), d)

    def test_stale_decision_for_edited_proposal(self):
        p = proposal()
        d = self.approved(p)
        p2 = dict(p, target=150.0)
        self.assertIn("proposal hash does not match the risk decision",
                      self.refused(p2, d))

    def test_modified_config_hash(self):
        p = proposal()
        d = replace(self.approved(p), config_hash="0" * 64)
        self.assertIn("config hash does not match the frozen config",
                      self.refused(p, d))

    def test_decision_from_other_config(self):
        p = proposal()
        other = replace(CFG, max_position_pct=90)
        d = evaluate(p, STATE, other)
        self.refused(p, d)

    def test_kill_switch_read_from_file_on_every_order(self):
        p = proposal(size=5)
        d = self.approved(p)
        self.gate.submit(p, d)
        self.ks.engage("test")
        p4 = proposal(size=4)
        self.assertIn("kill switch engaged", self.refused(p4, evaluate(p4, STATE, CFG)))
        # a state provider claiming the switch is off does not help
        self.state = replace(STATE, kill_switch=False)
        self.assertIn("kill switch engaged", self.refused(p, d))
        self.ks.clear()
        self.gate.submit(proposal(size=4), evaluate(proposal(size=4), STATE, CFG))

    def test_forged_approval_fails_rules_recheck(self):
        p = proposal(stop=None)
        forged = RiskDecision(True, [], proposal_hash(p), CFG.config_hash())
        self.assertTrue(any("stop" in r for r in self.refused(p, forged)))

    def test_forged_approval_over_risk_cap(self):
        p = proposal(size=500)
        forged = RiskDecision(True, [], proposal_hash(p), CFG.config_hash())
        self.refused(p, forged)

    def test_recheck_uses_fresh_state(self):
        p = proposal()
        d = self.approved(p)
        self.state = replace(STATE, trades_today=CFG.max_trades_per_day)
        self.refused(p, d)

    def test_state_provider_failure_fails_closed(self):
        def boom():
            raise RuntimeError("down")
        gate = Gate(PaperClient(transport=self.fake, credentials=lambda: {}),
                    self.ks, CFG, boom)
        p = proposal()
        with self.assertRaises(GateRefused):
            gate.submit(p, self.approved(p))
        self.assertEqual(self.fake.posts(), [])

    def test_order_without_stop_never_built(self):
        for bad in (proposal(stop=None), proposal(stop=100.0), proposal(stop=0)):
            d = RiskDecision(True, [], proposal_hash(bad), CFG.config_hash())
            self.refused(bad, d)


class Hardening(GateCase):
    def test_kill_switch_engaged_between_check_and_post(self):
        p = proposal()
        d = self.approved(p)
        real = self.client.get_order_by_client_id

        def lookup(cid):
            out = real(cid)
            self.ks.engage("late")  # after the check, before the POST
            return out
        self.client.get_order_by_client_id = lookup
        with self.assertRaises(GateRefused):
            self.gate.submit(p, d)
        self.assertEqual(self.fake.posts(), [])

    def test_proposal_snapshot_used_for_check_and_order(self):
        class Flip(dict):
            def __init__(self, *a):
                super().__init__(*a)
                self.reads = 0

            def __getitem__(self, k):
                self.reads += 1
                if self.reads > 12:
                    return 999999
                return super().__getitem__(k)

            def get(self, k, default=None):
                self.reads += 1
                return super().get(k, default)

            def __deepcopy__(self, memo):
                return dict(self)
        base = proposal()
        d = self.approved(base)
        self.gate.submit(Flip(base), d)
        order = self.fake.posts()[0][2]
        self.assertEqual(order["qty"], "10")
        self.assertEqual(order["limit_price"], "100")

    def test_numeric_types_one_order_id_and_body(self):
        a = proposal()
        b = proposal(entry=Decimal("100.0"), stop=99, target=102.0, size=10.0)
        self.assertEqual(build_order(a), build_order(b))

    def test_bad_symbols_refused(self):
        for sym in ("aapl", "", "TOOLONGSYM", "AA PL", "A/B", "AAPL\n", 5, None):
            p = proposal(symbol=sym)
            d = RiskDecision(True, [], proposal_hash(p), CFG.config_hash())
            with self.assertRaises(GateRefused, msg=repr(sym)):
                self.gate.submit(p, d)
        self.assertEqual(self.fake.posts(), [])

    def test_class_share_symbol_allowed(self):
        p = proposal(symbol="BRK.B", entry=10.0, stop=9.5, target=11.0, size=10)
        self.gate.submit(p, self.approved(p))

    def test_client_id_is_escaped_in_lookup(self):
        self.client.get_order_by_client_id("a b&status=x/../")
        url = self.fake.calls[-1][1]
        self.assertNotIn(" ", url)
        self.assertNotIn("&status", url)
        self.assertNotIn("/../", url)


class NoAlternativePath(GateCase):
    ORDER = {"symbol": "AAPL", "qty": "1", "side": "buy", "type": "market",
             "time_in_force": "day", "client_order_id": "x"}

    def test_unbound_client_refuses_orders(self):
        c = PaperClient(transport=self.fake, credentials=lambda: {})
        with self.assertRaises(OrderRefused):
            c.place_order(self.ORDER, "anything")
        with self.assertRaises(OrderRefused):
            c.place_order(self.ORDER, None)
        self.assertEqual(self.fake.posts(), [])

    def test_bound_client_refuses_wrong_key(self):
        for key in ("", "guess", None, 0):
            with self.assertRaises(OrderRefused):
                self.client.place_order(self.ORDER, key)
        self.assertEqual(self.fake.posts(), [])

    def test_client_cannot_be_rebound(self):
        with self.assertRaises(BrokerError):
            Gate(self.client, self.ks, CFG, lambda: STATE)

    def test_read_methods_only_send_gets(self):
        self.client.get_account()
        self.client.list_orders()
        self.client.list_positions()
        self.client.list_fills()
        self.client.get_order_by_client_id("nope")
        self.assertTrue(self.fake.calls)
        self.assertEqual({c[0] for c in self.fake.calls}, {"GET"})

    def test_only_gate_and_broker_modules_post(self):
        src = os.path.join(os.path.dirname(__file__), "..", "src", "daytrader")
        for name in os.listdir(src):
            if name.endswith(".py") and name not in ("broker.py", "gate.py"):
                with open(os.path.join(src, name)) as f:
                    text = f.read()
                self.assertNotIn("PaperClient", text, name)
                self.assertNotIn("place_order", text, name)


class PaperOnly(unittest.TestCase):
    def test_live_urls_refused(self):
        for url in ("https://api.alpaca.markets", "http://paper-api.alpaca.markets",
                    "https://paper-api.alpaca.markets.evil.com",
                    "https://paper-api.alpaca.markets/", "", None):
            with self.assertRaises(BrokerError, msg=str(url)):
                PaperClient(transport=FakeBroker(), credentials=lambda: {}, base_url=url)

    def test_default_is_paper(self):
        fake = FakeBroker()
        PaperClient(transport=fake, credentials=lambda: {}).get_account()
        self.assertTrue(fake.calls[0][1].startswith("https://paper-api.alpaca.markets/"))

    def test_base_url_tampering_after_construction_refused(self):
        fake = FakeBroker()
        c = PaperClient(transport=fake, credentials=lambda: {})
        c._base = "https://api.alpaca.markets"
        with self.assertRaises(BrokerError):
            c.get_account()
        self.assertEqual(fake.calls, [])

    def test_missing_env_keys_error_without_leaking(self):
        from daytrader.broker import env_credentials
        old = {k: os.environ.pop(k, None)
               for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")}
        try:
            with self.assertRaises(BrokerError):
                env_credentials()
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    def test_build_order_shape(self):
        o = build_order(proposal())
        self.assertEqual(o["qty"], "10")
        self.assertTrue(o["client_order_id"].startswith("dt-"))


if __name__ == "__main__":
    unittest.main()
