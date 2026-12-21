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

An entry is also refused while its symbol has a position or an open order (so
shares can be attributed to one proposal), and resting buy orders count toward
the trade and exposure limits.

Entry and protection are separate orders (design B). The entry is a buy
stop-limit with no legs, so from a fill until protect() places the sell OCO
(take-profit and stop) NO STOP IS LIVE. The caller must call protect() as soon
as it sees any fill, and again after a restart, for every proposal it ever
submitted. Order ids are derived from the proposal hash.

A second sell is sent only when every earlier one, legs included, is known to
be over. Otherwise the gate cancels it, reads it again and raises if it still
is not. Unless a working close covers the shares left, it does not cancel an
exit it could not replace or cannot read (kill switch engaged, no legs in the
reply, an unrecognised status, or a smaller or unreadable close); it raises and
leaves it. protect() and emergency_close() sell only what the broker says this
proposal's entry bought, never more than the position held and not reserved by
another sell. They need the same approved decision, proposal hash and config
hash as the entry. They do NOT re-run the entry limits (trades, losses, daily
loss, exposure): those would block the exit of a trade that is already open.
Any exception from either means: treat the position as unprotected.

The kill switch blocks every new order, the protective ones included. A fill
while it is engaged raises PositionUnprotected and a human must act. The caller
should cancel_entry() every resting entry as soon as it is engaged (cancel is
not an order and still works).

submit, protect, emergency_close and cancel_entry take one lock. It covers one
process only: two processes on one account are not protected from each other.
"""
import copy
import re
import secrets
import threading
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


def exit_order_id(proposal, attempt):
    return "dt-x-%s-%d" % (proposal_hash(proposal)[:40], attempt)


def close_order_id(proposal, attempt):
    return "dt-c-%s-%d" % (proposal_hash(proposal)[:40], attempt)


# Status names from Alpaca's docs; which ones a resting OCO and its legs show is
# UNCONFIRMED. A status in neither set may still be live: never sell beside it.
_WORKING = {"new", "accepted", "pending_new", "held", "partially_filled"}
_TERMINAL = {"filled", "canceled", "expired", "rejected"}

_STOP_TYPES = {"stop", "stop_limit"}
_CLOSE_ATTEMPTS = 3
_MAX_EXIT_LOOKUPS = 20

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


def build_exit_order(proposal, qty, attempt):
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
        "client_order_id": exit_order_id(proposal, attempt),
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


def _parts(order):
    return [order] + list(order.get("legs") or [])


def _sold(orders):
    """Shares these sell orders and their legs have sold."""
    return sum((_filled(p) for o in orders for p in _parts(o)), Decimal(0))


def _remaining(order):
    return Decimal(str(order.get("qty") or "0")) - _filled(order)


def _open_parts(order):
    return [p for p in _parts(order) if p.get("status") not in _TERMINAL]


def _unrecognised(order):
    """A status, on the order or a leg, that we cannot read. It may be healthy."""
    return any(p.get("status") not in _WORKING | _TERMINAL for p in _parts(order))


def _known_dead(exit_):
    """An exit is over only if the parent and its legs say so. No legs in the
    reply means we cannot know about the stop."""
    return bool(exit_.get("legs")) and not _open_parts(exit_)


def _covers(exit_, qty):
    """True if the exit is working and has a stop leg for at least qty shares."""
    if any(p.get("status") not in _WORKING for p in _parts(exit_)):
        return False
    return any(leg.get("type") in _STOP_TYPES and _remaining(leg) >= qty
               for leg in exit_.get("legs") or [])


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
        self._lock = threading.RLock()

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
            # Resting buys count too, even if the provider already counts them.
            own = client_order_id(proposal)
            resting = [o for o in self._client.list_orders("open")
                       if o.get("side") == "buy" and o.get("client_order_id") != own]
            state = replace(
                state,
                trades_today=state.trades_today + len(resting),
                open_exposure=Decimal(str(state.open_exposure)) + sum(
                    (_remaining(o) * Decimal(str(o["limit_price"])) for o in resting),
                    Decimal(0)))
            fresh = evaluate(proposal, state, self._config)
            if not fresh.approved:
                reasons.extend("rules re-check: " + r for r in fresh.reasons)
        except Exception as e:  # fail closed
            reasons.append("could not re-check the rules: %s" % type(e).__name__)
        return reasons

    def submit(self, proposal, decision):
        proposal = copy.deepcopy(proposal)
        with self._lock:
            reasons = self.check(proposal, decision)
            if reasons:
                raise GateRefused(reasons)
            order = build_order(proposal)
            cid = order["client_order_id"]
            existing = self._client.get_order_by_client_id(cid)
            if existing is not None:
                return existing
            self._require_free_symbol(proposal["symbol"], cid)
            if self._killswitch.is_engaged():
                raise GateRefused(["kill switch engaged"])
            placed = self._client.place_order(order, self._key)
            if placed is not None:
                return placed
            existing = self._client.get_order_by_client_id(cid)
            if existing is None:
                raise BrokerError("order was rejected by the broker")
            return existing

    def _require_free_symbol(self, symbol, own_id):
        try:
            held = self._held(symbol)
            others = [o for o in self._open_orders(symbol)
                      if o.get("client_order_id") != own_id]
        except Exception as e:  # fail closed
            raise GateRefused(["could not check the symbol: %s" % type(e).__name__]) from e
        if held != 0:
            raise GateRefused(["there is already a position in %s" % symbol])
        if others:
            raise GateRefused(["there is already an open order in %s" % symbol])

    # after the entry

    def protect(self, proposal, decision):
        """Make sure what this proposal's entry bought has a working exit.

        Returns {"action", "order", "reason"}. Actions: no_entry, no_fill
        (the entry is left resting), exit_placed, protected, closed (nothing
        left to cover) and close_pending_not_flat (a market sell is working:
        the shares are NOT sold yet and have no stop, so call again).
        """
        proposal = copy.deepcopy(proposal)
        self._require_approval(proposal, decision)
        with self._lock, _unprotected_on_error():
            entry = self._client.get_order_by_client_id(client_order_id(proposal))
            if entry is None:
                return _outcome("no_entry")
            if _filled(entry) == 0:
                return _outcome("no_fill", entry)
            # PROPOSED: on a partial fill, cancel the rest and cover what filled.
            return self._cover_entry(proposal, *self._stop_entry(entry), requested=False)

    def emergency_close(self, proposal, decision):
        """Sell at market what this proposal still holds. Refused while its
        exit is working. Outcomes as for protect()."""
        proposal = copy.deepcopy(proposal)
        self._require_approval(proposal, decision)
        with self._lock, _unprotected_on_error():
            entry = self._client.get_order_by_client_id(client_order_id(proposal))
            if entry is None:
                return _outcome("no_entry")
            entry, problems = self._stop_entry(entry)
            if _filled(entry) == 0 and not problems:
                return _outcome("no_fill", entry)
            out = self._cover_entry(proposal, entry, problems, requested=True)
            if out["action"] == "protected":
                raise GateRefused(["a working exit order covers this position"])
            return out

    def cancel_entry(self, proposal):
        """Cancel this proposal's resting entry. True if the broker accepted.
        Never touches an exit order. Allowed with the kill switch engaged."""
        proposal = copy.deepcopy(proposal)
        with self._lock:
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
        """Cancel the unfilled rest of an entry and read it again. Returns
        (entry, problems): cover what filled first, then report the problems."""
        if entry.get("status") in _TERMINAL:
            return entry, []
        try:
            self._client.cancel_order(entry["id"], self._key)
        except Exception:
            pass  # the read back decides
        try:
            again = self._client.get_order_by_client_id(entry["client_order_id"])
        except Exception:
            return entry, ["entry could not be read after cancel"]
        if again is None:
            return entry, ["entry order disappeared after cancel"]
        if again.get("status") not in _TERMINAL:
            return again, ["entry is still open after cancel: call again"]
        return again, []

    def _cover_entry(self, proposal, entry, problems, requested):
        bought = _filled(entry)
        if bought > Decimal(str(proposal["size"])):
            problems.append("entry filled %s, more than the approved size" % bought)
        out = self._cover(proposal, bought, requested) if bought > 0 else _outcome("no_fill")
        if problems:
            raise PositionUnprotected("%s (filled %s: %s)"
                                      % ("; ".join(problems), bought, out["action"]))
        return out

    def _open_orders(self, symbol):
        return [o for o in self._client.list_orders("open") if o.get("symbol") == symbol]

    def _held(self, symbol):
        return sum((Decimal(str(p["qty"])) for p in self._client.list_positions()
                    if p["symbol"] == symbol), Decimal(0))

    def _lookup_all(self, make_id, proposal, limit):
        found = []
        for attempt in range(1, limit + 1):
            order = self._client.get_order_by_client_id(make_id(proposal, attempt))
            if order is None:
                return found
            found.append(order)
        if make_id is exit_order_id:
            raise PositionUnprotected("too many exit orders to read")
        return found

    def _sells(self, proposal):
        """(exit orders, close orders) sent for this proposal, read now."""
        return (self._lookup_all(exit_order_id, proposal, _MAX_EXIT_LOOKUPS),
                self._lookup_all(close_order_id, proposal, _CLOSE_ATTEMPTS))

    def _cancel_open(self, orders):
        for order in orders:
            for part in _open_parts(order):
                try:
                    self._client.cancel_order(part["id"], self._key)
                except Exception:
                    pass  # the read back decides

    def _cover(self, proposal, bought, requested):
        """Get `bought` shares covered or sold, with at most one live sell."""
        exits, closes = self._sells(proposal)
        unknown = [c for c in closes if c.get("status") not in _WORKING | _TERMINAL]
        if unknown:  # first, so the exit is judged on what the closes really are
            self._cancel_open(unknown)
            exits, closes = self._sells(proposal)
        left = bought - _sold(exits + closes)
        live = [c for c in closes if c.get("status") not in _TERMINAL]
        if live and left > sum(_remaining(c) for c in live if c.get("status") in _WORKING):
            # A close too small to finish, beside an exit that covers: keep the exit.
            alive = [e for e in exits if not _known_dead(e)]
            if len(alive) == 1 and _covers(alive[0], left):
                self._cancel_open(live)
                exits, closes = self._sells(proposal)
                left = bought - _sold(exits + closes)
                live = [c for c in closes if c.get("status") not in _TERMINAL]
        if left > 0 and not live:
            alive = [e for e in exits if not _known_dead(e)]
            if len(alive) == 1 and _covers(alive[0], left):
                return _outcome("protected", alive[0])

        # Cancel whatever must not stay beside what comes next.
        if left <= 0:
            doomed = [o for o in exits + closes if _open_parts(o)]
        else:
            doomed = [e for e in exits if not _known_dead(e)]
            covered = sum(_remaining(c) for c in live if c.get("status") in _WORKING) >= left
            if doomed and not covered:
                # This may be the only stop. Never remove it unless a sell can follow.
                if live:
                    raise PositionUnprotected(
                        "the working close is smaller than the shares left, or a close "
                        "is in an unknown state: exit left in place")
                if requested and len(closes) >= _CLOSE_ATTEMPTS:
                    raise PositionUnprotected(
                        "emergency closes used up: exit left in place, nothing sold")
                if any(_unrecognised(e) for e in doomed):
                    raise PositionUnprotected(
                        "exit status not recognised: left in place, nothing sold")
                if self._killswitch.is_engaged():
                    raise PositionUnprotected(
                        "kill switch engaged and the exit does not cover: nothing changed")
                doomed = [e for e in doomed if e.get("legs")]  # no legs, no proof
        if doomed:
            self._cancel_open(doomed)
            exits, closes = self._sells(proposal)
            left = bought - _sold(exits + closes)

        if left <= 0:
            if any(_open_parts(o) for o in exits + closes):
                raise PositionUnprotected("all shares are sold but a sell order is still open")
            return _outcome("closed")
        if not all(_known_dead(e) for e in exits):
            raise PositionUnprotected("an exit order may still be live: nothing sold")
        live = [c for c in closes if c.get("status") not in _TERMINAL]
        if live:
            if any(c.get("status") not in _WORKING for c in live):
                raise PositionUnprotected("a close order is in an unknown state: nothing sold")
            if sum(_remaining(c) for c in live) < left:
                raise PositionUnprotected("the working close is smaller than the shares left")
            return _outcome("close_pending_not_flat", live[0])

        # An exit first; a close if it failed. Once the closes are used up, an
        # exit is tried again.
        if not requested and (not exits and not closes or len(closes) >= _CLOSE_ATTEMPTS):
            return self._place_exit(proposal, left, len(exits) + 1, len(closes))
        return self._close(proposal, left, len(closes) + 1)

    def _place_exit(self, proposal, qty, attempt, closes_used):
        cid = exit_order_id(proposal, attempt)
        placed, refused, reason = None, False, None
        try:
            placed = self._send(build_exit_order(proposal, qty, attempt))
            refused = placed is None
        except GateRefused as e:  # kill switch: nothing was sent
            refused, reason = True, str(e)
        except BrokerError as e:
            refused = e.status is not None and 400 <= e.status < 500 and e.status != 408
            reason = str(e)
        except Exception as e:  # it may still have landed
            reason = type(e).__name__
        action = "exit_placed" if placed is not None else "protected"
        found = self._client.get_order_by_client_id(cid) or placed
        if found is not None:
            if _covers(found, qty):
                return _outcome(action, found)
            if (not found.get("legs") or _unrecognised(found)
                    or self._killswitch.is_engaged()):
                raise PositionUnprotected(
                    "cannot confirm the exit has a stop: left in place, nothing sold")
            self._cancel_open([found])
            found = self._client.get_order_by_client_id(cid)
            if found is None or not _known_dead(found):
                raise PositionUnprotected("an exit order may still be live: nothing sold")
            qty -= _sold([found])
            if qty <= 0:
                return _outcome("closed", found)
        elif not refused:
            raise PositionUnprotected(
                "the exit order may or may not have arrived: nothing sold, call again")
        if closes_used >= _CLOSE_ATTEMPTS:
            raise PositionUnprotected("closes used up and the exit failed: %s" % reason)
        return self._close(proposal, qty, closes_used + 1)

    def _reserved_by_others(self, proposal):
        """Shares that open sells not belonging to this proposal may take."""
        ours = tuple("dt-%s-%s-" % (kind, proposal_hash(proposal)[:40]) for kind in "xc")
        return sum(
            (max(_remaining(p) for p in _open_parts(o))
             for o in self._open_orders(proposal["symbol"])
             if o.get("side") == "sell" and _open_parts(o)
             and not str(o.get("client_order_id")).startswith(ours)),
            Decimal(0))

    def _close(self, proposal, left, attempt):
        if attempt > _CLOSE_ATTEMPTS:
            raise PositionUnprotected("emergency close failed %d times" % _CLOSE_ATTEMPTS)
        held = self._held(proposal["symbol"])
        reserved = self._reserved_by_others(proposal)
        free = held - reserved
        if free <= 0 or (reserved > 0 and free < left):
            raise PositionUnprotected(
                "cannot attribute shares: %s left to sell, %s held, %s reserved by other sells"
                % (left, held, reserved))
        qty = min(left, free)
        cid = close_order_id(proposal, attempt)
        try:
            placed = self._send(build_close_order(proposal, qty, attempt))
            if placed is None:
                placed = self._client.get_order_by_client_id(cid)
        except Exception as e:
            raise PositionUnprotected("emergency close failed: %s" % e) from e
        if placed is None or placed.get("status") not in _WORKING | {"filled"}:
            raise PositionUnprotected("emergency close was rejected by the broker")
        if qty < left:
            raise PositionUnprotected(
                "sent a close for %s of %s shares: the broker shows no more" % (qty, left))
        return _outcome("close_pending_not_flat", placed)
