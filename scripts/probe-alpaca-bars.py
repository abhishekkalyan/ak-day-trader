#!/usr/bin/env python3
"""Probe Alpaca market data bars for a US share.

Answers the open question in docs/requirements.md: can this account read
full-market (SIP) bars for the previous session, so the volume profile uses
all US volume rather than the IEX slice? Also measures how much of the
volume IEX carries and how fresh each feed's newest bar is.

Usage:
    export APCA_API_KEY_ID=...  APCA_API_SECRET_KEY=...
    python3 scripts/probe-alpaca-bars.py            # defaults to AAPL
    python3 scripts/probe-alpaca-bars.py MSFT

Standard library only. Makes about eight requests.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = "https://data.alpaca.markets/v2/stocks/bars"
NEW_YORK = ZoneInfo("America/New_York")


def bars(symbol, timeframe, start, end=None, feed="sip"):
    """Return (bars, error). Follows pagination."""
    params = {"symbols": symbol, "timeframe": timeframe, "start": start.isoformat(),
              "feed": feed, "limit": 10000, "adjustment": "raw"}
    if end:
        params["end"] = end.isoformat()
    rows = []
    while True:
        req = urllib.request.Request(BASE + "?" + urllib.parse.urlencode(params), headers={
            "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as err:
            return rows, f"HTTP {err.code}: {err.read().decode(errors='replace')[:300]}"
        rows += (data.get("bars") or {}).get(symbol, [])
        if not data.get("next_page_token"):
            return rows, None
        params["page_token"] = data["next_page_token"]


def stamp(bar):
    return datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))


def volume(rows, start=None, end=None):
    return sum(b["v"] for b in rows if (start is None or stamp(b) >= start) and (end is None or stamp(b) < end))


def main():
    for var in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        if not os.environ.get(var):
            sys.exit(f"Set {var} first (Alpaca dashboard, API keys).")
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "AAPL").upper()
    now = datetime.now(timezone.utc)

    # 1. Previous complete session, from SIP daily bars ending 20 minutes ago.
    daily, err = bars(symbol, "1Day", now - timedelta(days=10), now - timedelta(minutes=20))
    if err:
        sys.exit(f"SIP daily bars failed, so this account cannot read SIP history: {err}")
    today = now.astimezone(NEW_YORK).date()
    done = [b for b in daily if stamp(b).astimezone(NEW_YORK).date() < today]
    if not done:
        sys.exit(f"No complete session in the last 10 days: {daily}")
    session = done[-1]
    day = stamp(session).astimezone(NEW_YORK).date()
    open_ = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NEW_YORK)
    close = datetime(day.year, day.month, day.day, 16, 0, tzinfo=NEW_YORK)
    early = datetime(day.year, day.month, day.day, 4, 0, tzinfo=NEW_YORK)
    late = datetime(day.year, day.month, day.day, 20, 0, tzinfo=NEW_YORK)
    print(f"{symbol}, previous session {day}: SIP daily bar volume {session['v']:,}")

    # 2. Intraday SIP and IEX bars for that session.
    print(f"\n{'feed':<5}{'tf':<7}{'bars':>6}{'zero-vol':>10}{'regular hours':>16}{'4:00 to 20:00':>16}{'vs daily':>10}")
    results = {}
    for feed in ("sip", "iex"):
        for tf in ("1Min", "5Min", "15Min"):
            rows, err = bars(symbol, tf, early, late, feed)
            if err:
                print(f"{feed:<5}{tf:<7}  failed: {err}")
                continue
            reg, full = volume(rows, open_, close), volume(rows)
            zero = sum(1 for b in rows if not b["v"])
            results[(feed, tf)] = reg
            print(f"{feed:<5}{tf:<7}{len(rows):>6}{zero:>10}{reg:>16,}{full:>16,}{full / session['v']:>10.1%}")

    if ("sip", "5Min") in results and ("iex", "5Min") in results and results[("sip", "5Min")]:
        share = results[("iex", "5Min")] / results[("sip", "5Min")]
        print(f"\nIEX carries {share:.1%} of regular-hours SIP volume for this session.")

    # 3. Freshness of the newest bar per feed (meaningful while the market is open).
    print("\nNewest 1Min bar today:")
    start = datetime(today.year, today.month, today.day, 4, 0, tzinfo=NEW_YORK)
    for feed in ("iex", "sip"):
        rows, err = bars(symbol, "1Min", start, None, feed)
        if err:
            print(f"   {feed}: failed: {err}")
        elif not rows:
            print(f"   {feed}: no bars yet today (market closed?)")
        else:
            print(f"   {feed}: {rows[-1]['t']}, {now - stamp(rows[-1])} old")


if __name__ == "__main__":
    main()
