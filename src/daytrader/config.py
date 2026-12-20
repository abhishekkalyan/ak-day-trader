"""Frozen strategy and limit configuration, hashed so every run records it.

Values come from docs/requirements.md (strategy specification). The ones the
spec leaves open (position cap, total exposure cap, daily loss) are proposed
starting values awaiting the human's confirmation. They must not change
during a run: the config is immutable and its hash is stamped on every risk
decision.
"""
import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Config:
    account_size: int = 10000              # USD, Alpaca paper account
    risk_per_trade_pct: int = 1            # S7: 1% of the account
    min_reward_multiple: int = 2           # S5/S8: reward at least 2x risk
    max_trades_per_day: int = 3            # S9
    max_losses_per_day: int = 2            # S9: stop for the day after 2 losses
    max_position_pct: int = 25             # PROPOSED: one position, % of equity
    max_total_exposure_pct: int = 50       # PROPOSED: all open positions, % of equity
    daily_loss_limit_pct: int = 2          # PROPOSED: realised loss that stops the day

    def to_dict(self):
        return asdict(self)

    def config_hash(self):
        blob = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def default_config():
    return Config()
