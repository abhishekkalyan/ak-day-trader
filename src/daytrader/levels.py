"""Volume profile and price levels as pure functions over bars (spec S2).

Method, stated so the profile says what it covers:
- each bar's whole volume goes to the price bin holding its typical price
  (high + low + close) / 3;
- bins are `bin_size` wide, bin k covering [k * bin_size, (k + 1) * bin_size);
- the point of control (POC) is the centre of the highest-volume bin (ties go
  to the lower price);
- the value area grows from the POC bin one bin at a time, adding whichever
  adjacent bin has more volume (ties go up) until it holds at least
  `value_area_pct` of total volume. Classic Market Profile instead compares the
  sums of the next two bins on each side, so results can differ from it;
- value area low/high are the outer edges of the first/last bin in the area.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from math import floor


@dataclass(frozen=True)
class VolumeProfile:
    symbol: str
    session_date: date
    feed: str
    bin_size: Decimal
    value_area_pct: Decimal
    poc: Decimal
    val: Decimal
    vah: Decimal
    total_volume: int
    volume_by_bin: dict = field(default_factory=dict)  # bin centre -> volume


def volume_profile(bars, bin_size, session_date, symbol, feed, value_area_pct=Decimal("0.70")):
    bin_size = Decimal(bin_size)
    value_area_pct = Decimal(value_area_pct)
    if bin_size <= 0:
        raise ValueError("bin_size must be positive")
    if not (0 < value_area_pct <= 1):
        raise ValueError("value_area_pct must be in (0, 1]")
    if not bars:
        raise ValueError("no bars to profile")

    by_index = {}
    for b in bars:
        typical = (b.high + b.low + b.close) / 3
        idx = floor(typical / bin_size)
        by_index[idx] = by_index.get(idx, 0) + b.volume
    total = sum(by_index.values())
    if total <= 0:
        raise ValueError("bars carry no volume")

    poc_idx = min(by_index, key=lambda i: (-by_index[i], i))
    lo = hi = poc_idx
    held = by_index[poc_idx]
    target = total * value_area_pct
    while held < target:
        below = by_index.get(lo - 1, 0) if lo - 1 >= min(by_index) else None
        above = by_index.get(hi + 1, 0) if hi + 1 <= max(by_index) else None
        if below is None and above is None:
            break
        if above is not None and (below is None or above >= below):
            hi += 1
            held += above
        else:
            lo -= 1
            held += below

    def centre(i):
        return (Decimal(i) + Decimal("0.5")) * bin_size

    return VolumeProfile(
        symbol=symbol, session_date=session_date, feed=feed, bin_size=bin_size,
        value_area_pct=value_area_pct, poc=centre(poc_idx),
        val=Decimal(lo) * bin_size, vah=Decimal(hi + 1) * bin_size,
        total_volume=total,
        volume_by_bin={centre(i): v for i, v in sorted(by_index.items())},
    )


def prior_day_high_low(session_bars):
    """(high, low) of the given session's bars."""
    if not session_bars:
        raise ValueError("no bars")
    return max(b.high for b in session_bars), min(b.low for b in session_bars)


def swing_lows(bars, left=2, right=2):
    """Lows strictly below the `left` bars before and `right` bars after, in time order.

    The caller must slice the bars to the window of interest first: this looks at
    whatever it is given and skips the first `left` and last `right` bars, which
    lack a full neighbourhood.
    """
    out = []
    for i in range(left, len(bars) - right):
        low = bars[i].low
        if all(bars[j].low > low for j in range(i - left, i)) and \
           all(bars[j].low > low for j in range(i + 1, i + right + 1)):
            out.append(low)
    return out
