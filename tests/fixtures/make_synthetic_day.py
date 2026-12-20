"""Generates tests/fixtures/synthetic_day.json: a made-up trading day. These are NOT real prices
and NOT recordings of a vendor feed.

Run from the repo root: python3 tests/fixtures/make_synthetic_day.py
Three symbols on Monday 2026-12-21 (New York time, EST in December), decision time 10:30 New York:
  UPTR  passes S1 and has a hammer on support at 10:15: a full setup.
  FLAT  passes S1 but its 10:15 candle touches no level: analysed, no setup.
  DOWN  fails S1 (downtrend).
Each also has a 10:30 bar and a 10:45 bar that were not complete at 10:30, so a
look-ahead leak would show up as a changed answer.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

OUT = os.path.join(os.path.dirname(__file__), "synthetic_day.json")
UTC = timezone.utc
EST = ZoneInfo("America/New_York")  # real zone rules, so Oct dates use EDT


def row(t, o, h, l, c, v):
    return {"t": t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "o": o, "h": h, "l": l, "c": c, "v": v, "n": 10, "vw": c}


def daily(trend):
    rows = []
    d = datetime(2026, 9, 28, 0, 0, tzinfo=EST)
    price = 80.0 if trend == "up" else 120.0
    step = 0.35 if trend == "up" else -0.35
    n = 0
    while len(rows) < 60:
        if d.weekday() < 5:
            wob = 0.3 * ((n % 3) - 1)  # small zigzag, trend dominates
            c = round(price + step * n + wob, 2)
            rows.append(row(d, c - 0.2, c + 0.8, c - 0.8, c, 1000000))
            n += 1
        d += timedelta(days=1)
    return rows


def hourly(trend):
    """30 regular-hours 1-hour bars (09:00 to 15:00 starts) on weekdays only."""
    rows = []
    t = datetime(2026, 12, 15, 9, 0, tzinfo=EST)
    n = 0
    while len(rows) < 30:
        if t.weekday() < 5 and 9 <= t.hour <= 15:
            c = round(95 + 0.2 * n * (1 if trend == "up" else -1), 2)
            rows.append(row(t, c - 0.1, c + 0.3, c - 0.3, c, 100000))
            n += 1
        t += timedelta(hours=1)
    return rows


def prev5(base):
    """Friday 2026-12-18, 78 five-minute bars. Volume piles up near `base`."""
    rows, t = [], datetime(2026, 12, 18, 9, 30, tzinfo=EST)
    for i in range(78):
        swing = [0, 0.4, 0.8, 0.4, 0, -0.4, -0.8, -0.4][i % 8]
        c = round(base + swing, 2)
        vol = 20000 - 4000 * abs(swing) / 0.4 + (i % 5) * 100  # heavier near the middle
        high = 102.5 if i == 70 else c + 0.2  # one late spike sets a prior-day high above the value area
        rows.append(row(t, c - 0.05, high, c - 0.2, c, int(vol)))
        t += timedelta(minutes=5)
    return rows


def agg15(rows5):
    out = []
    for i in range(0, len(rows5), 3):
        g = rows5[i:i + 3]
        out.append({"t": g[0]["t"], "o": g[0]["o"], "h": max(r["h"] for r in g),
                    "l": min(r["l"] for r in g), "c": g[-1]["c"], "v": sum(r["v"] for r in g),
                    "n": 30, "vw": g[-1]["c"]})
    return out


def today15(bars):
    t = datetime(2026, 12, 21, 9, 30, tzinfo=EST)
    return [row(t + timedelta(minutes=15 * i), *b) for i, b in enumerate(bars)]


def symbol(trend, prev_base, today_bars):
    p5 = prev5(prev_base)
    return {"1Day": daily(trend), "1Hour": hourly(trend), "5Min": p5,
            "15Min": agg15(p5) + today15(today_bars)}


# (open, high, low, close, volume)
UPTR_TODAY = [
    (100.9, 101.2, 100.6, 100.8, 30000),   # 09:30
    (100.8, 100.9, 100.0, 100.1, 20000),   # 09:45
    (100.1, 100.2, 99.4, 99.5, 15000),     # 10:00 pullback on lower volume
    (99.5, 99.6, 98.6, 99.55, 12000),      # 10:15 hammer (signal candle)
    (99.6, 105.0, 99.5, 104.5, 90000),     # 10:30 not complete at decision time
    (104.5, 106.0, 104.0, 105.5, 90000),   # 10:45 not complete at decision time
]
FLAT_TODAY = [
    (103.0, 103.4, 102.8, 103.2, 30000),
    (103.2, 103.6, 103.0, 103.5, 20000),
    (103.5, 103.9, 103.3, 103.8, 15000),
    (103.8, 104.2, 103.6, 104.0, 12000),
    (104.0, 104.5, 103.9, 104.4, 12000),
    (104.4, 104.8, 104.2, 104.6, 12000),
]

DATA = {"_synthetic": True, "feed": "sip", "bars": {
    "UPTR": symbol("up", 100.0, UPTR_TODAY),
    "FLAT": symbol("up", 100.0, FLAT_TODAY),
    "DOWN": symbol("down", 100.0, UPTR_TODAY),
}}

if __name__ == "__main__":
    with open(OUT, "w") as f:
        json.dump(DATA, f, indent=0, sort_keys=True)
        f.write("\n")
