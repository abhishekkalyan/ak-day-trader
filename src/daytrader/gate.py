"""The gate: the only way an order reaches the paper broker.

Every entry order is checked in code, in this order, and the first failure
refuses:

1. the kill switch file is read now (never a flag from the caller);
2. a risk decision exists, is a RiskDecision, and is approved;
3. its proposal hash matches the proposal being ordered;
4. its config hash matches the frozen config this gate runs on;
5. the rules are re-run on a fresh account state from the gate's own state
   provider, so a forged or stale "approved" decision cannot pass alone;
6. the proposal carries a stop below entry (the mandatory stop).

Replays: a replayed identical submit after a fill can be refused by the
re-check (trades and exposure have moved on), so a caller that needs the
outcome of an earlier submit must read the order back by client_order_id and
must not resubmit.

The proposal is deep-copied once at the top of every call, and only the copy
is checked and sent. The kill switch is read again just before every POST.

Entry and protection are separate orders (design B). The entry is a buy
stop-limit with no legs, so from a fill until protect() places the sell OCO
(take-profit and stop) NO STOP IS LIVE. The caller must call protect() as soon
as it sees any fill, and again after a restart, for every proposal it ever
submitted. The client_order_ids are derived from the proposal hash, so
repeating a call does not create a second order.

protect() and emergency_close() sell only what the broker says this
proposal's entry bought, and never more than the position held. They need the
same approved decision, proposal hash and config hash as the entry. They do
NOT re-run the entry limits (trades, losses, daily loss, exposure): those
would block the exit of a trade that is already open. Any exception from
either means: treat the position as unprotected.

The kill switch blocks every new order, the protective ones included. A fill
while it is engaged raises PositionUnprotected and a human must act.
cancel_entry() is not an order and still works.
"""
import copy
import re
import secrets
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal

from daytrader.broker import BrokerError
from daytrader.risk import RiskDecision, canonical_number, evaluate, proposal_hash


class GateRefused(Exception):
    def __init__(self, reasons):
        self.reasons = list(reasons)
        super().__init__("order refused: " + "; ".join(self.reasons))


class PositionUnprotected(Exception):
    """Shares may be held with no live stop. Never swallow this."""


def client_order_id(proposal):
    return "dt-" + proposal_hash(proposal)[:40]


def exit_order_id(proposal):
    return "dt-x-" + proposal_hash(proposal)[:40]


def close_order_id(proposal, attempt):
    return "dt-c-%s-%d" % (proposal_hash(proposal)[:40], attempt)


# Order statuses as Alpaca documents them. Anything not listed counts as not
# working. UNCONFIRMED on paper: which statuses a resting OCO and its legs show.
_WORKING = {"new", "accepted", "pending_new", "held", "partially_filled"}
_TERMINAL = {"filled", "canceled", "expired", "rejected"}

_CLOSE_ATTEMPTS = 3


_SYMBOL = re.compile(r"[A-Z.]{1,6}")


def _fmt(x):
    return str(canonical_number(x))


def build_order(proposal):
    """The entry: a buy stop-limit that triggers at the proposal's entry price.

    The entry price is the signal high plus one cent, so it triggers only on a
    breakout. PROPOSED: the limit equals the stop price, so a fill is never
    above the price the risk limits were checked at. A gap past it does not
    fill.
    """
    return {
        "symbol": proposal["symbol"],
        "qty": _fmt(proposal["size"]),
        "side": "buy",
        "type": "stop_limit",
        "stop_price": _fmt(proposal["entry"]),
        "limit_price": _fmt(proposal["entry"]),
        "time_in_force": "day",
        "client_order_id": client_order_id(proposal),
    }


def build_exit_order(proposal, qty):
    """Sell OCO for the filled shares: take-profit limit or stop, never both.

    PROPOSED: gtc, so the stop does not expire at the close if the flat-by-close
    step fails. UNCONFIRMED on paper: the body shape and the id on the parent.
    """
    return {
        "symbol": proposal["symbol"],
        "qty": _fmt(qty),
        "side": "sell",
        "type": "limit",
        "time_in_force": "gtc",
        "order_class": "oco",
        "take_profit": {"limit_price": _fmt(proposal["target"])},
        "stop_loss": {"stop_price": _fmt(proposal["stop"])},
        "client_order_id": exit_order_id(proposal),
    }


def build_close_order(proposal, qty, attempt):
    """Emergency close: a market sell of shares that have no live exit."""
    return {
        "symbol": proposal["symbol"],
        "qty": _fmt(qty),
        "side": "sell",
        "type": "market",
        "time_in_force": "day",
        "client_order_id": close_order_id(proposal, attempt),
    }


def _filled(order):
    return Decimal(str(order.get("filled_qty") or "0"))


def _sold(order):
    """Shares a sell order and its legs have sold."""
    if order is None:
        return Decimal(0)
    return sum(_filled(o) for o in [order] + list(order.get("legs") or []))


def _covers(order, qty):
    """True if this exit and its legs are working for at least qty shares."""
    if order is None:
        return False
    if any(o.get("status") not in _WORKING for o in [order] + list(order.get("legs") or [])):
        return False
    return Decimal(str(order.get("qty"))) - _sold(order) >= qty


def _outcome(action, order=None, reason=None):
    return {"action": action, "order": order, "reason": reason}


@contextmanager
def _unprotected_on_error():
    try:
        yield
    except (PositionUnprotected, GateRefused):
        raise
    except Exception as e:  # fail loudly: we do not know the position is covered
        raise PositionUnprotected("could not confirm protection: %s" % type(e).__name__) from e


class Gate:
    def __init__(self, client, killswitch, config, state_provider):
        """state_provider: callable returning the current AccountState."""
        self._client = client
        self._killswitch = killswitch
        self._config = config
        self._state_provider = state_provider
        self._key = secrets.token_hex(32)
        client._bind(self._key)

    def check(self, proposal, decision):
        """Return a list of refusal reasons. Empty means the order may go."""
        reasons = []
        if self._killswitch.is_engaged():
            reasons.append("kill switch engaged")
        if decision is None:
            reasons.append("no risk decision")
            return reasons
        if not isinstance(decision, RiskDecision):
            reasons.append("not a risk decision")
            return reasons
        if not isinstance(proposal, dict):
            reasons.append("proposal must be a mapping")
            return reasons
        symbol = proposal.get("symbol")
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            reasons.append("symbol must match [A-Z.]{1,6}")
        if decision.approved is not True:
            reasons.append("risk decision is not approved")
        if decision.proposal_hash != proposal_hash(proposal):
            reasons.append("proposal hash does not match the risk decision")
        if decision.config_hash != self._config.config_hash():
            reasons.append("config hash does not match the frozen config")
        try:
            state = self._state_provider()
            # The kill switch comes from the file, whatever the provider says.
            state = replace(state, kill_switch=self._killswitch.is_engaged())
            fresh = evaluate(proposal, state, self._config)
            if not fresh.approved:
                reasons.extend("rules re-check: " + r for r in fresh.reasons)
        except Exception as e:  # fail closed
            reasons.append("could not re-check the rules: %s" % type(e).__name__)
        return reasons

    def submit(self, proposal, decision):
        proposal = copy.deepcopy(proposal)
        reasons = self.check(proposal, decision)
        if reasons:
            raise GateRefused(reasons)
        order = build_order(proposal)
        cid = order["client_order_id"]
        existing = self._client.get_order_by_client_id(cid)
        if existing is not None:
            return existing
        if self._killswitch.is_engaged():
            raise GateRefused(["kill switch engaged"])
        placed = self._client.place_order(order, self._key)
        if placed is not None:
            return placed
        existing = self._client.get_order_by_client_id(cid)
        if existing is None:
            raise BrokerError("order was rejected by the broker")
        return existing

    # after the entry

    def protect(self, proposal, decision):
        """Make sure what this proposal's entry bought has a working exit.

        Returns {"action", "order", "reason"}. Actions: no_entry, no_fill
        (the entry is left resting), exit_placed, protected, closed (nothing
        left to cover) and emergency_close_sent (the exit could not be placed;
        NOT yet flat, so call again until it says closed).
        """
        proposal = copy.deepcopy(proposal)
        self._require_approval(proposal, decision)
        with _unprotected_on_error():
            entry = self._client.get_order_by_client_id(client_order_id(proposal))
            if entry is None:
                return _outcome("no_entry")
            if _filled(entry) == 0:
                return _outcome("no_fill", entry)
            # PROPOSED: on a partial fill, cancel the rest and cover what filled.
            entry = self._stop_entry(entry)
            if entry.get("status") not in _TERMINAL:
                raise PositionUnprotected(
                    "entry is partly filled and still open after cancel: call again, "
                    "or emergency_close")
            qty = self._bought(proposal, entry)
            exit_ = self._client.get_order_by_client_id(exit_order_id(proposal))
            if self._client.get_order_by_client_id(close_order_id(proposal, 1)) is not None:
                return self._close(proposal, qty, exit_, "a close was already sent")
            if _sold(exit_) >= qty:
                return _outcome("closed", exit_)
            action, reason = "protected", None
            if exit_ is None:
                try:
                    exit_ = self._send(build_exit_order(proposal, qty))
                    action = "exit_placed"
                except Exception as e:  # it may still have landed: read it back
                    reason = "exit order failed: %s" % e
                if exit_ is None:
                    action = "protected"
                    exit_ = self._client.get_order_by_client_id(exit_order_id(proposal))
            if _covers(exit_, qty - _sold(exit_)):
                return _outcome(action, exit_)
            return self._close(proposal, qty, exit_, reason or "no working exit order")

    def emergency_close(self, proposal, decision):
        """Sell at market what this proposal still holds. Refused while its
        exit is working. Outcomes as for protect()."""
        proposal = copy.deepcopy(proposal)
        self._require_approval(proposal, decision)
        with _unprotected_on_error():
            entry = self._client.get_order_by_client_id(client_order_id(proposal))
            if entry is None:
                return _outcome("no_entry")
            entry = self._stop_entry(entry)
            qty = self._bought(proposal, entry)
            if qty == 0:
                return _outcome("no_fill", entry)
            exit_ = self._client.get_order_by_client_id(exit_order_id(proposal))
            if _sold(exit_) >= qty:
                return _outcome("closed", exit_)
            if _covers(exit_, qty - _sold(exit_)):
                raise GateRefused(["a working exit order covers this position"])
            return self._close(proposal, qty, exit_, "requested")

    def cancel_entry(self, proposal):
        """Cancel this proposal's resting entry. True if the broker accepted.
        Never touches an exit order. Allowed with the kill switch engaged."""
        proposal = copy.deepcopy(proposal)
        entry = self._client.get_order_by_client_id(client_order_id(proposal))
        if entry is None or entry.get("status") in _TERMINAL:
            return False
        return self._client.cancel_order(entry["id"], self._key)

    def _require_approval(self, proposal, decision):
        """What protective orders need: the decision that allowed the entry."""
        if not isinstance(decision, RiskDecision) or decision.approved is not True:
            raise GateRefused(["no approved risk decision"])
        if not isinstance(proposal, dict):
            raise GateRefused(["proposal must be a mapping"])
        reasons = []
        symbol = proposal.get("symbol")
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            reasons.append("symbol must match [A-Z.]{1,6}")
        if decision.proposal_hash != proposal_hash(proposal):
            reasons.append("proposal hash does not match the risk decision")
        if decision.config_hash != self._config.config_hash():
            reasons.append("config hash does not match the frozen config")
        if reasons:
            raise GateRefused(reasons)

    def _send(self, order):
        """POST a protective order. None if the broker answered 422."""
        if self._killswitch.is_engaged():
            raise GateRefused(["kill switch engaged"])
        return self._client.place_order(order, self._key)

    def _stop_entry(self, entry):
        """Cancel the unfilled rest of an entry and read it again."""
        if entry.get("status") in _TERMINAL:
            return entry
        self._client.cancel_order(entry["id"], self._key)
        again = self._client.get_order_by_client_id(entry["client_order_id"])
        if again is None:
            raise PositionUnprotected("entry order disappeared after cancel")
        return again

    def _bought(self, proposal, entry):
        qty = _filled(entry)
        if qty > Decimal(str(proposal["size"])):
            raise PositionUnprotected("entry filled %s, more than the approved size" % qty)
        return qty

    def _held(self, symbol):
        return sum((Decimal(str(p["qty"])) for p in self._client.list_positions()
                    if p["symbol"] == symbol), Decimal(0))

    def _close(self, proposal, bought, exit_, reason):
        sold = _sold(exit_)
        for attempt in range(1, _CLOSE_ATTEMPTS + 1):
            cid = close_order_id(proposal, attempt)
            order = self._client.get_order_by_client_id(cid)
            if order is None:
                break
            if order.get("status") in _WORKING:
                return _outcome("emergency_close_sent", order, reason)
            sold += _filled(order)
        else:
            attempt = None
        if sold >= bought:
            return _outcome("closed", reason=reason)
        if attempt is None:
            raise PositionUnprotected("emergency close failed %d times" % _CLOSE_ATTEMPTS)
        qty = min(bought - sold, self._held(proposal["symbol"]))
        if qty <= 0:
            raise PositionUnprotected(
                "entry filled and no sale is recorded, but the broker shows no position")
        try:
            placed = self._send(build_close_order(proposal, qty, attempt))
            if placed is None:
                placed = self._client.get_order_by_client_id(cid)
        except Exception as e:
            raise PositionUnprotected("emergency close failed: %s" % e) from e
        if placed is None or placed.get("status") not in _WORKING | {"filled"}:
            raise PositionUnprotected("emergency close was rejected by the broker")
        return _outcome("emergency_close_sent", placed, reason)
