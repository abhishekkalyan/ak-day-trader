import os
import tempfile
import threading
import unittest
from dataclasses import replace

from daytrader.broker import (BrokerError, OrderRefused, PAPER_BASE_URL,
                              PaperClient)
from daytrader.config import default_config
from daytrader.gate import (Gate, GateRefused, PositionUnprotected, build_order,
                            client_order_id, exit_order_id)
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


DONE = ("filled", "canceled", "expired", "rejected")


class FakeBroker:
    """Fake Alpaca paper transport. Rejects a repeated client_order_id.

    Every Alpaca behaviour it imitates (order statuses, OCO legs, cancel
    replies, positions) is made up from the docs and UNCONFIRMED on paper.
    """

    def __init__(self):
        self.calls = []
        self.orders = {}
        self.positions = {}
        self.post_hook = None      # body -> None, (status, data) or raises
        self.cancel_status = "canceled"  # order status after a cancel
        self.cancel_refused = False      # DELETE answers 422, nothing changes
        self.delete_hook = None          # order_id -> None: a race with a cancel

    def __call__(self, method, url, headers, body):
        # copies, as over the wire: a caller only sees a change by reading again
        status, data = self.handle(method, url, headers, body)
        return status, copy.deepcopy(data)

    def handle(self, method, url, headers, body):
        self.calls.append((method, url, body))
        path = url[len(PAPER_BASE_URL):]
        if method == "POST" and path == "/v2/orders":
            cid = body["client_order_id"]
            if self.post_hook is not None:
                reply = self.post_hook(body)
                if reply is not None:
                    return reply
            if cid in self.orders:
                return 422, {"message": "client_order_id must be unique"}
            return 200, self.store(body)
        if method == "DELETE" and path.startswith("/v2/orders/"):
            order_id = path.rsplit("/", 1)[1]
            if self.delete_hook is not None:
                self.delete_hook(order_id)
            for order in self.orders.values():
                parts = [order] + order.get("legs", [])
                for part in parts:
                    if part.get("id") == order_id:
                        if self.cancel_refused or part["status"] in DONE:
                            return 422, None
                        # cancelling one order of a group cancels the open rest
                        for other in parts:
                            if other["status"] not in DONE:
                                other["status"] = self.cancel_status
                        return 204, None
            return 422, None
        if path.startswith("/v2/orders:by_client_order_id"):
            cid = path.split("=", 1)[1].split("&")[0]
            return (200, self.orders[cid]) if cid in self.orders else (404, None)
        if path.startswith("/v2/orders"):
            found = list(self.orders.values())
            if "status=open" in path:
                found = [o for o in found if any(
                    x["status"] not in DONE for x in [o] + o.get("legs", []))]
            return 200, found
        if path == "/v2/positions":
            return 200, [{"symbol": s, "qty": str(q)} for s, q in self.positions.items() if q]
        if path.startswith("/v2/account/activities/FILL"):
            return 200, []
        if path == "/v2/account":
            return 200, {"equity": "10000"}
        return 404, None

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]

    def store(self, body):
        order = dict(body, id="o%d" % (len(self.orders) + 1), status="new", filled_qty="0")
        if body.get("order_class") == "oco":
            order["legs"] = [{"id": order["id"] + "-s", "type": "stop", "status": "held",
                              "qty": body["qty"], "filled_qty": "0"}]
        self.orders[body["client_order_id"]] = order
        return order

    def fill(self, cid, qty, status="filled"):
        """Fill a buy entry: qty shares in total, now held."""
        order = self.orders[cid]
        self.positions[order["symbol"]] = (self.positions.get(order["symbol"], 0)
                                           + qty - int(order["filled_qty"]))
        order.update(filled_qty=str(qty), status=status)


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
    def test_approved_order_is_placed_as_a_buy_stop_limit(self):
        p = proposal()
        out = self.gate.submit(p, self.approved(p))
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertEqual(self.fake.posts()[0][2], {
            "symbol": "AAPL", "qty": "10", "side": "buy", "type": "stop_limit",
            "stop_price": "100", "limit_price": "100", "time_in_force": "day",
            "client_order_id": client_order_id(p)})
        self.assertEqual(out["id"], "o1")

    def test_two_approved_proposals_get_two_ids_and_two_orders(self):
        a, b = proposal(), proposal(symbol="MSFT")
        self.gate.submit(a, self.approved(a))
        self.gate.submit(b, self.approved(b))
        self.assertNotEqual(client_order_id(a), client_order_id(b))
        self.assertEqual(len(self.fake.posts()), 2)
        self.assertEqual(len(self.fake.orders), 2)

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
        p4 = proposal(size=4, symbol="MSFT")
        self.assertIn("kill switch engaged", self.refused(p4, evaluate(p4, STATE, CFG)))
        # a state provider claiming the switch is off does not help
        self.state = replace(STATE, kill_switch=False)
        self.assertIn("kill switch engaged", self.refused(p, d))
        self.ks.clear()
        self.gate.submit(p4, evaluate(p4, STATE, CFG))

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
                self.assertNotIn("cancel_order", text, name)


class ProtectCase(GateCase):
    """An approved entry for 10 AAPL is resting at the broker."""

    def setUp(self):
        super().setUp()
        self.p = proposal()
        self.d = self.approved(self.p)
        self.gate.submit(self.p, self.d)
        self.entry_id = client_order_id(self.p)

    def protect(self):
        return self.gate.protect(self.p, self.d)

    def sells(self):
        return [c[2] for c in self.fake.posts() if c[2]["side"] == "sell"]

    def fail_posts(self, *kinds, reply=(403, None)):
        def hook(body):
            if body.get("order_class", body["type"]) in kinds:
                return reply
        self.fake.post_hook = hook

    def exit_order(self):
        return next(o for o in self.fake.orders.values() if o.get("order_class") == "oco")


class ProtectiveExit(ProtectCase):
    def test_no_fill_places_nothing_and_leaves_the_entry_resting(self):
        self.assertEqual(self.protect()["action"], "no_fill")
        self.assertEqual(self.sells(), [])
        self.assertEqual(self.fake.orders[self.entry_id]["status"], "new")

    def test_never_submitted_proposal_has_no_entry(self):
        other = proposal(symbol="MSFT")
        out = self.gate.protect(other, self.approved(other))
        self.assertEqual(out["action"], "no_entry")
        self.assertEqual(self.sells(), [])

    def test_fill_places_one_oco_with_the_approved_stop_and_target(self):
        self.fake.fill(self.entry_id, 10)
        self.assertEqual(self.protect()["action"], "exit_placed")
        [order] = self.sells()
        cid = order.pop("client_order_id")
        self.assertNotEqual(cid, self.entry_id)
        self.assertEqual(order, {
            "symbol": "AAPL", "qty": "10", "side": "sell", "type": "limit",
            "time_in_force": "gtc", "order_class": "oco",
            "take_profit": {"limit_price": "102"}, "stop_loss": {"stop_price": "99"}})

    def test_repeat_places_no_second_exit(self):
        self.fake.fill(self.entry_id, 10)
        self.protect()
        self.assertEqual(self.protect()["action"], "protected")
        self.assertEqual(len(self.sells()), 1)

    def test_partial_fill_cancels_the_rest_then_covers_the_filled_shares(self):
        self.fake.fill(self.entry_id, 4, status="partially_filled")
        self.assertEqual(self.protect()["action"], "exit_placed")
        self.assertEqual(self.fake.orders[self.entry_id]["status"], "canceled")
        self.assertEqual(self.sells()[0]["qty"], "4")

    def test_entry_still_open_after_cancel_is_reported_unprotected(self):
        self.fake.cancel_status = "pending_cancel"
        self.fake.fill(self.entry_id, 4, status="partially_filled")
        with self.assertRaisesRegex(PositionUnprotected, "still open"):
            self.protect()
        self.assertEqual([o["qty"] for o in self.sells()], ["4"])  # covered, then reported

    def test_exit_already_filled_is_closed(self):
        self.fake.fill(self.entry_id, 10)
        self.protect()
        # the stop leg fires, so the take-profit parent is cancelled
        self.exit_order().update(status="canceled",
                                 legs=[{"status": "filled", "filled_qty": "10"}])
        self.fake.positions["AAPL"] = 0
        self.assertEqual(self.protect()["action"], "closed")
        self.assertEqual(self.gate.emergency_close(self.p, self.d)["action"], "closed")
        self.assertEqual(len(self.sells()), 1)

    def test_exit_needs_the_approved_decision(self):
        self.fake.fill(self.entry_id, 10)
        bad = (None, replace(self.d, approved=False), replace(self.d, approved="yes"),
               replace(self.d, config_hash="0" * 64), replace(self.d, proposal_hash="0" * 64))
        for d in bad:
            for call in (self.gate.protect, self.gate.emergency_close):
                with self.assertRaises(GateRefused):
                    call(self.p, d)
        self.assertEqual(self.sells(), [])

    def test_edited_stop_cannot_be_used_for_the_exit(self):
        self.fake.fill(self.entry_id, 10)
        with self.assertRaises(GateRefused):
            self.gate.protect(dict(self.p, stop=1.0), self.d)
        self.assertEqual(self.sells(), [])

    def test_entry_limits_do_not_block_the_exit(self):
        self.fake.fill(self.entry_id, 10)
        self.state = replace(STATE, trades_today=CFG.max_trades_per_day,
                             losses_today=CFG.max_losses_per_day,
                             open_exposure=5000.0, realized_pnl_today=-500.0)
        self.assertEqual(self.protect()["action"], "exit_placed")

    def test_fill_above_the_approved_size_is_reported(self):
        self.fake.fill(self.entry_id, 11)
        with self.assertRaisesRegex(PositionUnprotected, "approved size"):
            self.protect()
        self.assertEqual([o["qty"] for o in self.sells()], ["11"])


class EmergencyClose(ProtectCase):
    def test_rejected_exit_closes_at_market(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco")
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        close = self.sells()[-1]
        close.pop("client_order_id")
        self.assertEqual(close, {"symbol": "AAPL", "qty": "10", "side": "sell",
                                 "type": "market", "time_in_force": "day"})

    def test_duplicate_or_422_exit_reply_with_no_order_closes(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco", reply=(422, None))
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")

    def test_exit_that_times_out_but_landed_is_not_closed(self):
        self.fake.fill(self.entry_id, 10)

        def hook(body):
            if body.get("order_class") == "oco":
                self.fake.store(body)
                raise TimeoutError("late reply")
        self.fake.post_hook = hook
        self.assertEqual(self.protect()["action"], "protected")
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def test_dead_exit_closes_at_market(self):
        self.fake.fill(self.entry_id, 10)
        self.protect()
        self.exit_order()["status"] = "rejected"
        self.exit_order()["legs"][0]["status"] = "rejected"
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.sells()[-1]["type"], "market")

    def test_live_exit_parent_with_a_dead_stop_leg_is_not_protected(self):
        self.fake.fill(self.entry_id, 10)
        self.protect()
        self.exit_order()["legs"][0]["status"] = "rejected"
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")

    def test_emergency_close_refuses_while_an_exit_is_live(self):
        self.fake.fill(self.entry_id, 10)
        self.protect()
        with self.assertRaises(GateRefused):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(len(self.sells()), 1)

    def test_repeat_sends_one_close(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco")
        self.protect()
        self.fake.post_hook = None
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual([o["type"] for o in self.sells()], ["limit", "market"])

    def test_dead_close_is_retried_for_what_is_still_held(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco")
        self.protect()
        first = next(o for o in self.fake.orders.values() if o["type"] == "market")
        first.update(status="canceled", filled_qty="6")
        self.fake.positions["AAPL"] = 4
        self.protect()
        self.assertEqual(self.sells()[-1]["qty"], "4")
        self.assertNotEqual(self.sells()[-1]["client_order_id"], first["client_order_id"])

    def test_close_never_sells_more_than_is_held(self):
        self.fake.fill(self.entry_id, 10)
        self.fake.positions["AAPL"] = 3
        with self.assertRaises(PositionUnprotected):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(self.sells()[0]["qty"], "3")

    def test_close_with_no_position_shown_is_reported_not_sold(self):
        self.fake.fill(self.entry_id, 10)
        self.fake.positions["AAPL"] = 0
        with self.assertRaises(PositionUnprotected):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(self.sells(), [])

    def test_both_orders_failing_is_reported_unprotected(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco", "market")
        with self.assertRaises(PositionUnprotected):
            self.protect()

    def test_broker_outage_is_reported_unprotected(self):
        self.fake.fill(self.entry_id, 10)

        def down(cid):
            raise OSError("down")
        self.client.get_order_by_client_id = down
        for call in (self.gate.protect, self.gate.emergency_close):
            with self.assertRaises(PositionUnprotected):
                call(self.p, self.d)

    def test_kill_switch_blocks_exit_and_close_and_says_so(self):
        self.fake.fill(self.entry_id, 10)
        self.ks.engage("test")
        for call in (self.gate.protect, self.gate.emergency_close):
            with self.assertRaises(PositionUnprotected) as cm:
                call(self.p, self.d)
            self.assertIn("kill switch", str(cm.exception))
        self.assertEqual(self.sells(), [])

    def test_kill_switch_engaged_just_before_the_exit_post(self):
        self.fake.fill(self.entry_id, 10)
        real = self.client.get_order_by_client_id

        def lookup(cid):
            out = real(cid)
            if cid != self.entry_id:
                self.ks.engage("late")
            return out
        self.client.get_order_by_client_id = lookup
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual(self.sells(), [])


    def closes(self):
        return [o for o in self.fake.orders.values() if o["type"] == "market"]

    def test_filled_close_reports_closed(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco")
        self.protect()
        self.closes()[0].update(status="filled", filled_qty="10")
        self.fake.positions["AAPL"] = 0
        self.assertEqual(self.protect()["action"], "closed")

    def test_close_attempts_are_bounded_and_then_reported(self):
        self.fake.fill(self.entry_id, 10)
        self.fail_posts("oco")
        for _ in range(3):
            self.protect()
            self.closes()[-1]["status"] = "rejected"
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual(len(self.closes()), 3)

    def test_close_goes_out_for_filled_shares_while_the_cancel_is_pending(self):
        self.fake.cancel_status = "pending_cancel"
        self.fake.fill(self.entry_id, 4, status="partially_filled")
        with self.assertRaisesRegex(PositionUnprotected, "still open"):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(self.sells()[0]["qty"], "4")

    def test_close_on_an_unfilled_entry_cancels_it_and_sells_nothing(self):
        self.assertEqual(self.gate.emergency_close(self.p, self.d)["action"], "no_fill")
        self.assertEqual(self.fake.orders[self.entry_id]["status"], "canceled")
        self.assertEqual(self.sells(), [])


class NeverSellTwice(ProtectCase):
    """A second sell goes out only when the first is known to be over."""

    def setUp(self):
        super().setUp()
        self.fake.fill(self.entry_id, 10)
        self.protect()
        self.leg = self.exit_order()["legs"][0]

    def types(self):
        return [o["type"] for o in self.sells()]

    def test_live_parent_with_dead_leg_is_cancelled_before_selling(self):
        self.leg["status"] = "rejected"
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.exit_order()["status"], "canceled")
        self.assertEqual(self.types(), ["limit", "market"])

    def test_cancelled_parent_with_working_leg_is_cancelled_and_fills_counted(self):
        self.exit_order()["status"] = "canceled"
        self.leg.update(status="partially_filled", filled_qty="3")
        self.fake.positions["AAPL"] = 7
        self.protect()
        self.assertEqual(self.leg["status"], "canceled")
        self.assertEqual(self.sells()[-1]["qty"], "7")

    def test_status_not_known_terminal_never_sells(self):
        self.fake.cancel_refused = True
        for status in ("pending_cancel", "pending_replace", "done_for_day", "suspended",
                       "stopped", "calculated", "pending_review", "accepted_for_bidding",
                       "replaced", "something_new"):
            for part in (self.exit_order(), self.leg):
                with self.subTest(status=status, leg=part is self.leg):
                    part["status"] = status
                    for call in (self.gate.protect, self.gate.emergency_close):
                        with self.assertRaises(PositionUnprotected):
                            call(self.p, self.d)
                    self.assertEqual(self.types(), ["limit"])
                    part["status"] = "new"

    def test_cancel_accepted_but_still_pending_never_sells(self):
        self.leg["status"] = "rejected"
        self.fake.cancel_status = "pending_cancel"
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual(self.types(), ["limit"])

    def test_missing_legs_is_not_protected_and_not_sold_over(self):
        for legs in (None, []):
            with self.subTest(legs=legs):
                self.exit_order().update(status="new", legs=legs)
                with self.assertRaises(PositionUnprotected):
                    self.protect()
                self.assertEqual(self.types(), ["limit"])

    def test_dead_parent_with_no_legs_shown_is_never_sold_over(self):
        for status in ("canceled", "rejected", "filled"):
            with self.subTest(status=status):
                self.exit_order().update(status=status, legs=[])
                with self.assertRaises(PositionUnprotected):
                    self.protect()
                self.assertEqual(self.types(), ["limit"])

    def test_close_in_an_unknown_state_is_reported(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()
        next(o for o in self.fake.orders.values()
             if o["type"] == "market")["status"] = "pending_cancel"
        self.fake.cancel_refused = True
        with self.assertRaisesRegex(PositionUnprotected, "unknown state"):
            self.protect()
        self.assertEqual(self.types(), ["limit", "market"])

    def test_protected_needs_a_stop_leg_for_the_whole_quantity(self):
        for change in ({"qty": "9"}, {"type": "limit"}):
            with self.subTest(change=change):
                self.setUp()
                self.leg.update(change)
                self.assertEqual(self.protect()["action"], "close_pending_not_flat")
                self.assertEqual(self.exit_order()["status"], "canceled")

    def test_each_working_status_is_protected(self):
        for status in ("new", "accepted", "pending_new", "partially_filled"):
            with self.subTest(status=status):
                self.exit_order()["status"] = status
                self.assertEqual(self.protect()["action"], "protected")
        self.assertEqual(self.types(), ["limit"])

    def test_pending_cancel_is_not_protected(self):
        self.fake.cancel_refused = True
        self.exit_order()["status"] = "pending_cancel"
        with self.assertRaises(PositionUnprotected):
            self.protect()

    def test_expired_and_rejected_are_terminal(self):
        for status in ("expired", "rejected"):
            with self.subTest(status=status):
                self.setUp()
                leg = self.exit_order()["legs"][0]
                self.exit_order()["status"] = leg["status"] = status
                self.fake.cancel_refused = True
                self.assertEqual(self.protect()["action"], "close_pending_not_flat")

    def test_live_exit_beside_a_close_is_cancelled(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()  # sends the close
        self.exit_order()["status"] = "new"  # a late exit appears
        self.leg["status"] = "held"
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.exit_order()["status"], "canceled")
        self.assertEqual(self.types(), ["limit", "market"])

    def test_working_close_smaller_than_the_shares_is_reported(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()
        next(o for o in self.fake.orders.values() if o["type"] == "market")["qty"] = "4"
        with self.assertRaisesRegex(PositionUnprotected, "smaller"):
            self.protect()

    def test_another_open_sell_on_the_symbol_is_not_sold_over(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.fake.store({"symbol": "AAPL", "side": "sell", "type": "limit", "qty": "4",
                         "client_order_id": "someone-else"})
        with self.assertRaisesRegex(PositionUnprotected, "attribute"):
            self.protect()
        self.assertEqual(len(self.sells()), 1)


    def deletes(self):
        return [c for c in self.fake.calls if c[0] == "DELETE"]

    def test_exit_with_no_legs_shown_is_left_in_place(self):
        self.exit_order()["legs"] = []
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual(self.deletes(), [])

    def test_kill_switch_does_not_cancel_an_exit_that_cannot_be_replaced(self):
        self.leg["qty"] = "9"
        self.ks.engage("test")
        with self.assertRaisesRegex(PositionUnprotected, "kill switch"):
            self.protect()
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.leg["status"], "held")


class OcoFailures(ProtectCase):
    def setUp(self):
        super().setUp()
        self.fake.fill(self.entry_id, 10)

    def test_ambiguous_exit_failure_with_nothing_found_sells_nothing(self):
        def hook(body):
            if body.get("order_class") == "oco":
                raise TimeoutError("no reply")
        self.fake.post_hook = hook
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def test_server_error_on_exit_is_ambiguous(self):
        self.fail_posts("oco", reply=(500, None))
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def test_exit_that_landed_without_a_stop_is_cancelled_then_closed(self):
        def hook(body):
            if body.get("order_class") == "oco":
                self.fake.store(body)["legs"] = [{"id": "l", "type": "stop", "status": "rejected",
                                                  "qty": "10", "filled_qty": "0"}]
                raise TimeoutError("late reply")
        self.fake.post_hook = hook
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.exit_order()["status"], "canceled")

    def test_new_exit_read_back_with_no_legs_is_not_cancelled(self):
        def hook(body):
            if body.get("order_class") == "oco":
                order = self.fake.store(body)
                del order["legs"]
                return 200, order
        self.fake.post_hook = hook
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual([c for c in self.fake.calls if c[0] == "DELETE"], [])
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def oco_lands_without_a_stop(self, during=None, **parent):
        def hook(body):
            if body.get("order_class") == "oco":
                order = self.fake.store(body)
                order["legs"][0]["status"] = "rejected"
                order.update(parent)
                if during:
                    during(order)
                return 200, order
        self.fake.post_hook = hook

    def deletes(self):
        return [c for c in self.fake.calls if c[0] == "DELETE"]

    def test_new_exit_that_will_not_cancel_is_never_sold_beside(self):
        for refused, cancel_status in ((True, "canceled"), (False, "pending_cancel")):
            with self.subTest(refused=refused):
                self.oco_lands_without_a_stop()
                self.fake.cancel_refused, self.fake.cancel_status = refused, cancel_status
                with self.assertRaisesRegex(PositionUnprotected, "may still be live"):
                    self.protect()
                self.assertEqual([o["type"] for o in self.sells()], ["limit"])
                self.setUp()

    def test_kill_switch_engaged_during_the_exit_post_cancels_nothing(self):
        self.oco_lands_without_a_stop(during=lambda order: self.ks.engage("mid-post"))
        with self.assertRaisesRegex(PositionUnprotected, "left in place"):
            self.protect()
        self.assertEqual(self.deletes(), [])

    def test_stop_leg_fills_on_the_new_exit_are_not_sold_again(self):
        def during(order):
            self.fake.positions["AAPL"] = 6

        def race(order_id):
            next(o for o in self.fake.orders.values()
                 if o.get("order_class") == "oco")["legs"][0]["filled_qty"] = "4"
        self.oco_lands_without_a_stop(during=during)
        self.fake.delete_hook = race
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.sells()[-1]["qty"], "6")

    def test_new_exit_in_an_unrecognised_status_is_left_in_place(self):
        def hook(body):
            if body.get("order_class") == "oco":
                order = self.fake.store(body)
                order["status"] = "done_for_day"
                return 200, order
        self.fake.post_hook = hook
        with self.assertRaises(PositionUnprotected):
            self.protect()
        self.assertEqual(self.deletes(), [])
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def test_request_timeout_status_is_ambiguous(self):
        self.fail_posts("oco", reply=(408, None))
        with self.assertRaisesRegex(PositionUnprotected, "may not have arrived|may or may not"):
            self.protect()
        self.assertEqual([o["type"] for o in self.sells()], ["limit"])

    def test_no_fourth_close_is_ever_sent(self):
        self.fail_posts("oco")
        for _ in range(3):
            self.protect()
            list(self.fake.orders.values())[-1]["status"] = "rejected"
        self.fake.post_hook = None
        with self.assertRaisesRegex(PositionUnprotected, "failed 3 times"):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual([o["type"] for o in self.sells()].count("market"), 3)

    def test_after_three_failed_closes_an_exit_is_tried_again(self):
        self.fail_posts("oco")
        for _ in range(3):
            self.protect()
            list(self.fake.orders.values())[-1]["status"] = "rejected"
        self.fake.post_hook = None
        self.assertEqual(self.protect()["action"], "exit_placed")

    def test_rejected_close_reply_is_not_accepted(self):
        def hook(body):
            if body.get("order_class") == "oco":
                return 403, None
            return 200, dict(body, status="rejected", filled_qty="0")
        self.fake.post_hook = hook
        with self.assertRaisesRegex(PositionUnprotected, "rejected"):
            self.protect()

    def test_close_counts_only_this_symbol(self):
        self.fake.positions.update(AAPL=3, MSFT=50)
        with self.assertRaises(PositionUnprotected):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(self.sells()[0]["qty"], "3")


class EntrySettling(ProtectCase):
    def test_fill_during_the_entry_cancel_is_covered(self):
        self.fake.fill(self.entry_id, 4, status="partially_filled")

        def race(order_id):
            self.fake.delete_hook = None
            self.fake.fill(self.entry_id, 7, status="partially_filled")
        self.fake.delete_hook = race
        self.assertEqual(self.protect()["action"], "exit_placed")
        self.assertEqual([o["qty"] for o in self.sells()], ["7"])

    def test_close_with_entry_still_open_and_unfilled_is_reported(self):
        self.fake.cancel_refused = True
        with self.assertRaisesRegex(PositionUnprotected, "still open"):
            self.gate.emergency_close(self.p, self.d)

    def test_cancel_error_on_a_partial_fill_still_covers(self):
        self.fake.fill(self.entry_id, 4, status="partially_filled")

        def boom(order_id, key):
            raise OSError("down")
        self.client.cancel_order = boom
        with self.assertRaisesRegex(PositionUnprotected, "still open"):
            self.protect()
        self.assertEqual([o["qty"] for o in self.sells()], ["4"])

    def test_entry_that_disappears_after_cancel_is_covered_and_reported(self):
        self.fake.fill(self.entry_id, 4, status="partially_filled")
        real = self.client.cancel_order

        def vanish(order_id, key):
            out = real(order_id, key)
            del self.fake.orders[self.entry_id]
            return out
        self.client.cancel_order = vanish
        with self.assertRaisesRegex(PositionUnprotected, "disappeared"):
            self.protect()
        self.assertEqual([o["qty"] for o in self.sells()], ["4"])

    def test_cancel_entry_is_false_when_the_broker_refuses(self):
        self.fake.cancel_refused = True
        self.assertIs(self.gate.cancel_entry(self.p), False)


class Attribution(ProtectCase):
    def refused(self, p):
        before = len(self.fake.posts())
        with self.assertRaises(GateRefused) as cm:
            self.gate.submit(p, self.approved(p))
        self.assertEqual(len(self.fake.posts()), before)
        return str(cm.exception)

    def test_entry_refused_while_the_symbol_has_an_open_order(self):
        self.assertIn("open order", self.refused(proposal(size=5)))

    def test_entry_refused_while_the_symbol_has_a_position(self):
        self.fake.fill(self.entry_id, 10)
        self.assertIn("position", self.refused(proposal(size=5)))

    def test_each_proposal_has_its_own_exit_and_close_ids(self):
        other = proposal(symbol="MSFT")
        d = self.approved(other)
        self.gate.submit(other, d)
        self.fake.fill(self.entry_id, 10)
        self.fake.fill(client_order_id(other), 10)
        self.protect()
        self.gate.protect(other, d)
        for order in list(self.fake.orders.values()):
            if order.get("order_class") == "oco":
                order["status"] = order["legs"][0]["status"] = "canceled"
        self.protect()
        self.gate.protect(other, d)
        ids = [o["client_order_id"] for o in self.sells()]
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4)

    def test_resting_buys_count_toward_the_trade_limit(self):
        self.state = replace(STATE, trades_today=CFG.max_trades_per_day - 1)
        self.assertIn("trades today", self.refused(proposal(symbol="MSFT")))

    def test_resting_buys_count_toward_exposure(self):
        self.state = replace(STATE, open_exposure=3500.0)  # plus 1000 resting, plus 1000
        self.assertIn("total exposure", self.refused(proposal(symbol="MSFT")))

    def test_replayed_submit_does_not_count_its_own_resting_order(self):
        self.state = replace(STATE, trades_today=CFG.max_trades_per_day - 1)
        self.assertEqual(self.gate.submit(self.p, self.d)["id"], "o1")


class Concurrency(ProtectCase):
    def test_protect_close_and_cancel_wait_for_each_other(self):
        self.fake.fill(self.entry_id, 10)
        started = []

        def call(fn, *args):
            try:
                fn(*args)
            except GateRefused:
                pass

        def hook(body):
            if body.get("order_class") != "oco" or started:
                return
            for fn, args in ((self.gate.protect, (self.p, self.d)),
                             (self.gate.emergency_close, (self.p, self.d)),
                             (self.gate.cancel_entry, (self.p,))):
                t = threading.Thread(target=call, args=(fn,) + args)
                started.append(t)
                t.start()
                t.join(0.2)
                self.assertTrue(t.is_alive(), fn.__name__)
        self.fake.post_hook = hook
        self.assertEqual(self.protect()["action"], "exit_placed")
        for t in started:
            t.join(5)
        self.assertEqual(len(started), 3)
        self.assertEqual(len(self.sells()), 1)

    def test_caller_cannot_change_the_proposal_mid_call(self):
        self.fake.fill(self.entry_id, 10)
        real = self.client.get_order_by_client_id

        def lookup(cid):
            self.p.update(stop=1.0, target=500.0)
            return real(cid)
        self.client.get_order_by_client_id = lookup
        self.protect()
        self.assertEqual(self.sells()[0]["stop_loss"], {"stop_price": "99"})
        self.assertEqual(self.sells()[0]["take_profit"], {"limit_price": "102"})

    def test_lookup_asks_for_nested_legs(self):
        self.client.get_order_by_client_id("abc")
        self.assertIn("nested=true", self.fake.calls[-1][1])


class NothingToFollow(ProtectCase):
    """The only stop stays when no sell could take its place."""

    def setUp(self):
        super().setUp()
        self.fake.fill(self.entry_id, 10)
        self.protect()
        self.leg = self.exit_order()["legs"][0]

    def deletes(self):
        return [c[1].rsplit("/", 1)[1] for c in self.fake.calls if c[0] == "DELETE"]

    def close_then_late_exit(self, **close):
        """A close goes out, then the exit turns out to be live after all."""
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()
        self.exit_order()["status"] = "new"
        self.leg["status"] = "held"
        order = next(o for o in self.fake.orders.values() if o["type"] == "market")
        order.update(close)
        return order

    def assert_exit_untouched(self, reason):
        with self.assertRaisesRegex(PositionUnprotected, reason):
            self.protect()
        self.assertNotIn(self.exit_order()["id"], self.deletes())
        self.assertEqual(self.leg["status"], "held")

    def test_unrecognised_status_on_a_healthy_exit_is_left_in_place(self):
        for part in (self.exit_order(), self.leg):
            with self.subTest(leg=part is self.leg):
                before, part["status"] = part["status"], "done_for_day"
                for call in (self.gate.protect, self.gate.emergency_close):
                    with self.assertRaisesRegex(PositionUnprotected, "not recognised"):
                        call(self.p, self.d)
                self.assertEqual(self.deletes(), [])
                self.assertEqual(len(self.sells()), 1)
                part["status"] = before

    def test_stopped_close_with_the_kill_switch_keeps_the_stop(self):
        self.close_then_late_exit(status="stopped")
        self.fake.cancel_refused = True
        self.ks.engage("test")
        self.assert_exit_untouched("unknown state")

    def test_stopped_close_that_will_not_cancel_keeps_the_stop(self):
        self.close_then_late_exit(status="stopped")
        self.fake.cancel_refused = True
        self.assert_exit_untouched("unknown state")

    def test_close_smaller_than_the_shares_keeps_the_stop(self):
        for engaged in (False, True):
            with self.subTest(kill_switch=engaged):
                self.setUp()
                self.close_then_late_exit(qty="4")
                self.leg["qty"] = "9"  # the exit does not cover either
                if engaged:
                    self.ks.engage("test")
                self.assert_exit_untouched("smaller")
                self.ks.clear()

    def test_covering_exit_outlives_a_close_that_does_not_cover(self):
        for engaged in (False, True):
            with self.subTest(kill_switch=engaged):
                self.setUp()
                close = self.close_then_late_exit(qty="4")
                if engaged:
                    self.ks.engage("test")
                self.assertEqual(self.protect()["action"], "protected")
                self.assertEqual(close["status"], "canceled")
                self.assertNotIn(self.exit_order()["id"], self.deletes())
                self.ks.clear()

    def test_smaller_close_that_will_not_cancel_is_reported_and_the_exit_stays(self):
        self.close_then_late_exit(qty="4")
        self.fake.cancel_refused = True
        self.assert_exit_untouched("smaller")

    def test_emergency_close_with_closes_used_up_keeps_the_partial_stop(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        for _ in range(3):
            self.protect()
            list(self.fake.orders.values())[-1]["status"] = "rejected"
        self.assertEqual(self.protect()["action"], "exit_placed")
        newest = list(self.fake.orders.values())[-1]
        newest["legs"][0]["qty"] = "9"
        before = len(self.deletes())
        with self.assertRaisesRegex(PositionUnprotected, "used up"):
            self.gate.emergency_close(self.p, self.d)
        self.assertEqual(len(self.deletes()), before)
        self.assertEqual(newest["legs"][0]["status"], "held")

    def test_close_that_filled_everything_cancels_a_working_exit(self):
        close = self.close_then_late_exit()
        close.update(status="filled", filled_qty="10")
        self.fake.positions["AAPL"] = 0
        self.assertEqual(self.protect()["action"], "closed")
        self.assertEqual(self.exit_order()["status"], "canceled")

    def test_exit_lookup_is_capped(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        for n in range(2, 21):
            self.fake.orders[exit_order_id(self.p, n)] = dict(self.exit_order())
        posts = len(self.fake.posts())
        with self.assertRaisesRegex(PositionUnprotected, "too many exit orders"):
            self.protect()
        self.assertEqual(len(self.fake.posts()), posts)

    def test_covering_close_still_removes_the_exit_under_the_kill_switch(self):
        self.close_then_late_exit()
        self.ks.engage("test")
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.exit_order()["status"], "canceled")

    def test_two_live_exits_are_never_called_protected(self):
        second = dict(self.exit_order(), client_order_id=self.exit_order()["client_order_id"][:-1] + "2")
        second = self.fake.store({k: v for k, v in second.items() if k != "legs"})
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(second["status"], "canceled")
        self.assertEqual(self.exit_order()["status"], "canceled")

    def test_close_in_an_unknown_status_is_cancelled_and_sent_again(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()
        first = next(o for o in self.fake.orders.values() if o["type"] == "market")
        first["status"] = "done_for_day"
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertIn(first["id"], self.deletes())
        self.assertEqual([o["type"] for o in self.sells()], ["limit", "market", "market"])

    def test_all_sold_with_a_sell_still_open_is_reported(self):
        self.exit_order()["status"] = self.leg["status"] = "canceled"
        self.protect()
        next(o for o in self.fake.orders.values()
             if o["type"] == "market").update(status="filled", filled_qty="10")
        self.fake.positions["AAPL"] = 0
        self.leg["status"] = "held"
        self.fake.cancel_refused = True
        with self.assertRaisesRegex(PositionUnprotected, "still open"):
            self.protect()

    def test_fill_on_the_exit_during_its_cancel_is_not_sold_again(self):
        self.leg["status"] = "rejected"

        def race(order_id):
            self.exit_order()["filled_qty"] = "3"
            self.fake.positions["AAPL"] = 7
        self.fake.delete_hook = race
        self.assertEqual(self.protect()["action"], "close_pending_not_flat")
        self.assertEqual(self.sells()[-1]["qty"], "7")


class CancelEntry(ProtectCase):
    def test_cancels_only_the_resting_entry_even_with_the_kill_switch_on(self):
        self.ks.engage("test")
        self.assertTrue(self.gate.cancel_entry(self.p))
        self.assertEqual(self.fake.orders[self.entry_id]["status"], "canceled")
        self.assertFalse(self.gate.cancel_entry(self.p))
        self.assertFalse(self.gate.cancel_entry(proposal(symbol="MSFT")))
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "DELETE"]), 1)

    def test_client_cancels_only_for_the_gate(self):
        unbound = PaperClient(transport=self.fake, credentials=lambda: {})
        for client, key in ((unbound, None), (self.client, "guess"), (self.client, "")):
            with self.assertRaises(OrderRefused):
                client.cancel_order("o1", key)
        self.assertEqual([c for c in self.fake.calls if c[0] == "DELETE"], [])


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
