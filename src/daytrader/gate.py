"""The gate: the only way an order reaches the paper broker.

Every order is checked in code, in this order, and the first failure refuses:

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

The proposal is deep-copied once at the top of submit, and only the copy is
checked and sent. The kill switch is read again just before the POST.

The order sent is a bracket order, so the stop is attached to the entry. The
client_order_id is derived from the proposal hash, so placing the same
proposal twice creates one order.
"""
import copy
import re
import secrets
from dataclasses import replace

from daytrader.broker import BrokerError
from daytrader.risk import RiskDecision, canonical_number, evaluate, proposal_hash


class GateRefused(Exception):
    def __init__(self, reasons):
        self.reasons = list(reasons)
        super().__init__("order refused: " + "; ".join(self.reasons))


def client_order_id(proposal):
    return "dt-" + proposal_hash(proposal)[:40]


_SYMBOL = re.compile(r"[A-Z.]{1,6}")


def _fmt(x):
    return str(canonical_number(x))


def build_order(proposal):
    """Bracket order: limit entry with the stop and target legs attached."""
    return {
        "symbol": proposal["symbol"],
        "qty": _fmt(proposal["size"]),
        "side": "buy",
        "type": "limit",
        "limit_price": _fmt(proposal["entry"]),
        "time_in_force": "day",
        "order_class": "bracket",
        "take_profit": {"limit_price": _fmt(proposal["target"])},
        "stop_loss": {"stop_price": _fmt(proposal["stop"])},
        "client_order_id": client_order_id(proposal),
    }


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
