"""Strategy rules S1 to S8 as pure functions over bars (spec: Strategy specification).

Everything here is deterministic and reads only the bars it is given, so a
stored day replays to the same answer. Bars must already be cut to what was
complete at decision time: use `completed` first, so nothing from the future
leaks in.

Rules the spec leaves open are marked PROPOSED. They are simple on purpose,
live in `StrategyParams` so they are recorded with every signal, and wait for
the human to confirm them.
"""
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

from daytrader.levels import prior_day_high_low, swing_lows, volume_profile
from daytrader.market_data import NEW_YORK, REGULAR_CLOSE, REGULAR_OPEN
from daytrader.risk import canonical_number

CENT = Decimal("0.01")

# Entry window in New York time (docs/requirements.md, run cadence).
ENTRY_OPEN = time(9, 45)
ENTRY_CLOSE = time(12, 30)


def money(value):
    """A Decimal as its canonical string, the only number form stored in records."""
    return str(canonical_number(Decimal(value)))


@dataclass(frozen=True)
class StrategyParams:
    """Fixed values for one run, recorded and hashed with every signal.

    watchlist: a fixed list for the thin path (spec: "a fixed watchlist").
    max_candidates: how many ranked candidates move on to analysis.
    Every field below the watchlist is PROPOSED, awaiting the human.
    """
    watchlist: tuple = ("AAPL", "MSFT", "NVDA")
    max_candidates: int = 3                      # PROPOSED
    bin_pct_of_price: str = "0.001"              # PROPOSED: bin = 0.1% of previous close
    value_area_pct: str = "0.70"                 # PROPOSED: classic 70% value area
    swing_left: int = 2                          # PROPOSED: swing-low width, 2 bars each side
    swing_right: int = 2
    dip_bars: int = 3                            # PROPOSED: dip low = lowest low of last 3 15m bars
    hh_hl_window: int = 5                        # PROPOSED: last 5 daily bars vs the 5 before
    hourly_ma: int = 20                          # PROPOSED: 1h rising = close > MA20 and MA20 up over 5 bars
    hourly_slope_bars: int = 5

    def to_dict(self):
        d = asdict(self)
        d["watchlist"] = list(self.watchlist)
        return d

    def params_hash(self):
        blob = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def bin_size_for(price, params):
    """PROPOSED bin_size rule: a fixed fraction of the previous session's close,
    rounded to the cent, never under one cent. 0.1% of 100.00 gives 0.10."""
    raw = Decimal(price) * Decimal(params.bin_pct_of_price)
    return max(CENT, raw.quantize(CENT, rounding=ROUND_HALF_UP))


def _day_complete_at(start):
    """UTC instant when a daily bar is complete: the next New York midnight after
    its local date. Not start + 24 hours, which is wrong on the 23 and 25 hour
    days at the clock changes.

    Assumes daily bars are stamped at New York midnight, as Alpaca does. A vendor
    that stamps daily bars at 00:00Z would have its bar read as the previous New
    York date and be treated as complete about 19 hours early (look-ahead). A
    guard is needed when a real vendor adapter lands.
    """
    local_date = start.astimezone(NEW_YORK).date()
    next_midnight = datetime.combine(local_date + timedelta(days=1), time(0), tzinfo=NEW_YORK)
    return next_midnight.astimezone(timezone.utc)


def completed(bars, as_of, length):
    """Bars whose whole period ended at or before `as_of` (a tz-aware datetime).

    Daily bars (length of a day or more) start at midnight New York time and
    are complete only from the next New York midnight, so today's partial
    daily bar is never used. Shorter bars end at start + length.
    """
    if length >= timedelta(days=1):
        return [b for b in bars if _day_complete_at(b.start) <= as_of]
    return [b for b in bars if b.start + length <= as_of]


def overlaps_regular_hours(bars, length):
    """Bars whose period overlaps the 09:30 to 16:00 New York session. A 1-hour
    bar starting at 09:00 holds the open, so it stays; 08:00 and 16:00 go."""
    out = []
    for b in bars:
        s = b.start.astimezone(NEW_YORK)
        e = s + length
        open_ = s.replace(hour=REGULAR_OPEN.hour, minute=REGULAR_OPEN.minute)
        close = s.replace(hour=REGULAR_CLOSE.hour, minute=REGULAR_CLOSE.minute)
        if s < close and e > open_:
            out.append(b)
    return out


def regular_hours(bars):
    out = []
    for b in bars:
        t = b.start.astimezone(NEW_YORK).time()
        if REGULAR_OPEN <= t < REGULAR_CLOSE:
            out.append(b)
    return out


def _mean(values):
    return sum(values) / len(values)


# S1: trend filter and scanner ranking

def check_trend(daily, hourly, params):
    """S1. Returns {"ok", "reasons", "close", "sma50", "score"}.

    Daily close above the 50-day average, higher highs and higher lows (the
    last `hh_hl_window` daily bars against the window before it, PROPOSED),
    and a rising 1-hour chart (PROPOSED: last close above its 20-bar average,
    and that average above its value 5 bars earlier). The caller passes 1-hour
    bars already filtered to the regular session (`overlaps_regular_hours`),
    so extended-hours bars never enter the average.
    """
    reasons = []
    out = {"ok": False, "reasons": reasons, "close": None, "sma50": None, "score": None}
    w = params.hh_hl_window
    if len(daily) < 50 or len(daily) < 2 * w:
        reasons.append("fewer than 50 daily bars")
        return out
    if len(hourly) < params.hourly_ma + params.hourly_slope_bars:
        reasons.append("too few 1-hour bars")
        return out
    close = daily[-1].close
    sma50 = _mean([b.close for b in daily[-50:]])
    out["close"], out["sma50"] = close, sma50
    out["score"] = close / sma50 - 1
    if close <= sma50:
        reasons.append("daily close not above the 50-day average")
    recent, prior = daily[-w:], daily[-2 * w:-w]
    if not max(b.high for b in recent) > max(b.high for b in prior):
        reasons.append("no higher high on the daily chart")
    if not min(b.low for b in recent) > min(b.low for b in prior):
        reasons.append("no higher low on the daily chart")
    n, k = params.hourly_ma, params.hourly_slope_bars
    closes = [b.close for b in hourly]
    ma_now = _mean(closes[-n:])
    ma_before = _mean(closes[-n - k:-k])
    if not (closes[-1] > ma_now and ma_now > ma_before):
        reasons.append("1-hour chart not rising")
    out["ok"] = not reasons
    return out


def rank_candidates(trend_by_symbol, params):
    """PROPOSED ranking: how far the daily close sits above its 50-day average
    (largest first), ties by symbol. Only S1 passes are ranked, and only the top
    `max_candidates` are kept."""
    passed = [(s, t) for s, t in trend_by_symbol.items() if t["ok"]]
    passed.sort(key=lambda st: (-st[1]["score"], st[0]))
    return passed[:params.max_candidates]


# S4: candle patterns

def is_hammer(bar):
    """Bullish close, lower wick at least twice the body, upper wick no longer than the body."""
    body = bar.close - bar.open
    if body < 0 or bar.high <= bar.low:
        return False
    lower = min(bar.open, bar.close) - bar.low
    upper = bar.high - max(bar.open, bar.close)
    return lower >= 2 * body and upper <= body and lower > 0


def is_bullish_engulfing(prev, bar):
    """A bullish bar whose body covers the body of the bearish bar before it."""
    return (prev.close < prev.open and bar.close > bar.open
            and bar.open <= prev.close and bar.close >= prev.open)


# S2 to S6, S8: levels and the setup

def build_levels(prev5, bars15, session_date, symbol, feed, params):
    """S2: previous session profile, prior day high and low, recent swing lows.

    prev5: previous session's regular-hours 5-minute bars (the profile period).
    bars15: completed regular-hours 15-minute bars from the previous session on.
    """
    bin_size = bin_size_for(prev5[-1].close, params)
    profile = volume_profile(prev5, bin_size, session_date, symbol, feed,
                             Decimal(params.value_area_pct))
    high, low = prior_day_high_low(prev5)
    swings = sorted(set(swing_lows(bars15, params.swing_left, params.swing_right)))
    return {"profile": profile, "prior_high": high, "prior_low": low,
            "swing_lows": swings, "bin_size": bin_size}


def support_levels(levels):
    p = levels["profile"]
    out = [("value_area_low", p.val), ("point_of_control", p.poc),
           ("prior_day_low", levels["prior_low"])]
    out += [("swing_low", s) for s in levels["swing_lows"]]
    return out


def resistance_levels(levels):
    """S8 targets. Version 1 reads "a high-volume level" as the previous session's
    point of control, at its bin centre; no other volume peak counts."""
    p = levels["profile"]
    return [("value_area_high", p.vah), ("prior_day_high", levels["prior_high"]),
            ("point_of_control", p.poc)]


def in_entry_window(as_of):
    t = as_of.astimezone(NEW_YORK).time()
    return ENTRY_OPEN <= t <= ENTRY_CLOSE


def find_setup(today15, levels, as_of, params, min_reward_multiple):
    """S3 to S6 and the S8 target. Returns (setup or None, skip reasons).

    The signal candle is the latest completed 15-minute bar. PROPOSED choices:
    a level is touched when it lies within one bin of the candle's range; of
    the levels touched, the one nearest the candle low is used; the stop
    buffer is one bin; the target is the lowest resistance at least
    `min_reward_multiple` x risk away, so a nearer resistance that gives less
    than that reward is skipped, not used; S5's "cannot reclaim" is read as the signal candle
    closing below the value area low.
    """
    if not in_entry_window(as_of):
        return None, ["outside the entry window (09:45 to 12:30 New York time)"]
    if not today15:
        return None, ["no completed 15-minute bar today"]
    signal = today15[-1]
    # S4 fires on the candle that just ended. An older candle is stale, even if
    # it is still the latest one we have (a data gap, or a late run).
    just_ended = as_of.replace(minute=as_of.minute // 15 * 15, second=0, microsecond=0)
    if signal.start + timedelta(minutes=15) != just_ended:
        return None, ["signal bar is stale: the latest 15-minute bar ended at %s, not %s"
                      % ((signal.start + timedelta(minutes=15)).isoformat(),
                         just_ended.isoformat())]
    bin_size = levels["bin_size"]
    val = levels["profile"].val

    touched = [(n, lv) for n, lv in support_levels(levels)
               if signal.low - bin_size <= lv <= signal.high]
    if not touched:
        return None, ["no support level touched by the signal candle"]
    name, level = min(touched, key=lambda nl: (abs(nl[1] - signal.low), nl[1]))

    if len(today15) >= 2 and is_bullish_engulfing(today15[-2], signal):
        pattern = "bullish_engulfing"
    elif is_hammer(signal):
        pattern = "hammer"
    else:
        return None, ["no hammer or bullish engulfing at the level"]

    if signal.close < val:
        return None, ["signal candle closed below the value area low (S5)"]

    entry = (signal.high + CENT).quantize(CENT, rounding=ROUND_CEILING)
    dip = today15[-params.dip_bars:]
    dip_low = min(b.low for b in dip)
    stop = (min(dip_low, val) - bin_size).quantize(CENT, rounding=ROUND_FLOOR)
    risk = entry - stop
    if risk <= 0:
        return None, ["stop is not below entry"]

    reachable = [(n, v) for n, v in resistance_levels(levels)
                 if v >= entry + min_reward_multiple * risk]
    if not reachable:
        return None, ["no resistance at least %dx risk away (S5)" % min_reward_multiple]
    target_name, target = min(reachable, key=lambda nv: nv[1])

    pull = today15[-3:]
    rise = today15[-6:-3]
    volume_lower = bool(rise) and len(rise) == 3 and \
        _mean([b.volume for b in pull]) < _mean([b.volume for b in rise])

    return {
        "pattern": pattern,
        "level_name": name,
        "level": level,
        "signal_bar_start": signal.start.isoformat(),
        "entry": entry,
        "stop": stop,
        "target": target.quantize(CENT, rounding=ROUND_HALF_UP),
        "target_name": target_name,
        "dip_low": dip_low,
        "pullback_on_lower_volume": volume_lower,
    }, []


def position_size(entry, stop, equity, held_exposure, config):
    """S7: floor(equity x risk% / (entry - stop)), then capped by the position
    and total exposure limits. Whole shares, never negative."""
    equity = Decimal(str(equity))
    risk_per_share = entry - stop
    if risk_per_share <= 0:
        return 0
    by_risk = equity * config.risk_per_trade_pct / 100 / risk_per_share
    by_position = equity * config.max_position_pct / 100 / entry
    room = equity * config.max_total_exposure_pct / 100 - Decimal(str(held_exposure))
    by_exposure = room / entry
    size = min(by_risk, by_position, by_exposure).to_integral_value(rounding=ROUND_FLOOR)
    return max(int(size), 0)


def parse_as_of(text):
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("as_of must carry a time zone")
    return dt
