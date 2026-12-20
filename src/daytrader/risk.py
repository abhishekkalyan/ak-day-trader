"""Risk engine: pure limit checks against a frozen config.

The rules decide. An agent verdict can only veto: a rejection from the rules
is final whatever the agent says, and an unknown agent verdict counts as a
veto. Decimal is used so floor(equity x risk / (entry - stop)) is exact.
"""
import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_FLOOR


@dataclass(frozen=True)
class AccountState:
    equity: float
    open_exposure: float = 0.0
    trades_today: int = 0
    losses_today: int = 0
    realized_pnl_today: float = 0.0
    kill_switch: bool = False


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reasons: list = field(default_factory=list)
    proposal_hash: str = ""
    config_hash: str = ""

    def to_dict(self):
        return {"approved": self.approved, "reasons": list(self.reasons),
                "proposal_hash": self.proposal_hash,
                "config_hash": self.config_hash}


def canonical_number(value):
    """Canonical decimal string for an int, float or Decimal: 100, 100.0 and
    Decimal("100.0") all give "100". Booleans, strings and non-finite values
    are not numbers here and are returned unchanged."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return value
    d = _num(value)
    if d is None:
        return value
    text = format(d.normalize(), "f")
    return text if text != "-0" else "0"


def _canonical(obj):
    if isinstance(obj, dict):
        return {k: _canonical(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_canonical(v) for v in obj]
    if isinstance(obj, (int, float, Decimal)) and not isinstance(obj, bool):
        n = canonical_number(obj)
        if isinstance(n, str):
            return {"__num__": n}
    return obj


def proposal_hash(proposal):
    """Hash of the proposal with numbers canonicalised. Numbers hash as tagged
    decimal strings, so the number 100 and the string "100" stay different.
    This changed the hash of every proposal that held a number."""
    blob = json.dumps(_canonical(proposal), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def evaluate(proposal, state, config, agent_verdict=None, agent_reason=None):
    d = Decimal
    reasons = []
    equity = d(str(state.equity))

    if state.kill_switch:
        reasons.append("kill switch engaged: no new orders")
    if proposal.get("side") != "buy":
        reasons.append("long only: side must be buy")

    entry = _num(proposal.get("entry"))
    stop = _num(proposal.get("stop"))
    target = _num(proposal.get("target"))
    size = _num(proposal.get("size"))

    if entry is None or entry <= 0:
        reasons.append("entry must be a positive number")
        entry = None
    if stop is None or stop <= 0:
        reasons.append("a stop is mandatory and must be a positive number")
        stop = None
    elif entry is not None and stop >= entry:
        reasons.append("stop must be below entry")
        stop = None
    if target is None:
        reasons.append("target is required")
    elif entry is not None and target <= entry:
        reasons.append("target must be above entry")
        target = None
    if size is None or size <= 0 or size != size.to_integral_value():
        reasons.append("size must be a positive whole number of shares")
        size = None

    if entry is not None and stop is not None:
        risk_per_share = entry - stop
        if target is not None and (target - entry) < config.min_reward_multiple * risk_per_share:
            reasons.append("reward is under %dx risk" % config.min_reward_multiple)
        if size is not None:
            cap = (equity * config.risk_per_trade_pct / 100 / risk_per_share
                   ).to_integral_value(rounding=ROUND_FLOOR)
            if size > cap:
                reasons.append("size %s exceeds risk per trade cap of %s shares (%d%% of equity)"
                               % (size, cap, config.risk_per_trade_pct))
    if entry is not None and size is not None:
        notional = entry * size
        if notional > equity * config.max_position_pct / 100:
            reasons.append("position size %s exceeds %d%% of equity"
                           % (notional, config.max_position_pct))
        if d(str(state.open_exposure)) + notional > equity * config.max_total_exposure_pct / 100:
            reasons.append("total exposure would exceed %d%% of equity"
                           % config.max_total_exposure_pct)

    if state.trades_today >= config.max_trades_per_day:
        reasons.append("trades today at limit of %d" % config.max_trades_per_day)
    if state.losses_today >= config.max_losses_per_day:
        reasons.append("stopped for the day after %d losing trades" % config.max_losses_per_day)
    if -d(str(state.realized_pnl_today)) >= equity * config.daily_loss_limit_pct / 100:
        reasons.append("daily loss limit of %d%% reached" % config.daily_loss_limit_pct)

    # The agent may only veto. Approve or silence changes nothing.
    if agent_verdict is not None and agent_verdict != "approve":
        reasons.append("risk officer veto: %s" % (agent_reason or agent_verdict))

    return RiskDecision(approved=not reasons, reasons=reasons,
                        proposal_hash=proposal_hash(proposal),
                        config_hash=config.config_hash())
