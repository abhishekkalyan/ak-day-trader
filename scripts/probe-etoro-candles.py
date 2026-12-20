#!/usr/bin/env python3
"""Probe eToro's Public API candles for an LSE share.

Answers the eToro open questions in docs/research/market-data-source.md:
does each candle carry non-zero volume, do intraday sums match the daily
candle, are the auction bars (08:00 and 16:30 London) populated, how far
back do 1, 5 and 15 minute candles go, and how stale is the newest candle.

Usage:
    export ETORO_API_KEY=...  ETORO_USER_KEY=...
    python3 scripts/probe-etoro-candles.py            # defaults to VOD.L
    python3 scripts/probe-etoro-candles.py BARC.L

Standard library only. Makes about six requests, well inside the rate limit.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = "https://public-api.etoro.com/api/v1"
LONDON = ZoneInfo("Europe/London")
INTRADAY = ["OneMinute", "FiveMinutes", "FifteenMinutes"]
AUCTION_TIMES = {"08:00", "16:30"}  # LSE opening auction uncross, closing auction


def get(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "x-api-key": os.environ["ETORO_API_KEY"],
        "x-user-key": os.environ["ETORO_USER_KEY"],
        "x-request-id": str(uuid.uuid4()),
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        body = err.read().decode(errors="replace")[:500]
        sys.exit(f"HTTP {err.code} for {path}: {body}")
    finally:
        time.sleep(1.1)  # stay well under 60 requests a minute


def find_instrument(symbol):
    fields = "instrumentId,displayname,internalSymbolFull,exchangeID,internalExchangeName,instrumentType"
    found = get("/market-data/search", {"fields": fields, "internalSymbolFull": symbol, "pageSize": 10})
    items = [i for i in found.get("items", []) if str(i.get("internalSymbolFull", "")).upper() == symbol.upper()]
    if not items:
        print(f"No exact match for {symbol}. Search returned:")
        print(json.dumps(found.get("items", [])[:10], indent=2))
        sys.exit(1)
    print("Instrument:", json.dumps(items[0]))
    return items[0]["instrumentId"]


def candles(instrument_id, interval, count=1000):
    data = get(f"/market-data/instruments/{instrument_id}/history/candles/desc/{interval}/{count}")
    groups = data.get("candles") or []
    rows = groups[0].get("candles", []) if groups else []
    return sorted(rows, key=lambda c: c["fromDate"])


def parse_time(stamp):
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # assumption: naive stamps are UTC
    return moment


def report(interval, rows):
    print(f"\n== {interval}: {len(rows)} candles")
    if not rows:
        return {}
    first, last = parse_time(rows[0]["fromDate"]), parse_time(rows[-1]["fromDate"])
    age = datetime.now(timezone.utc) - last
    zero = sum(1 for c in rows if not c.get("volume"))
    print(f"   range: {first.isoformat()} to {last.isoformat()} (raw stamp of newest: {rows[-1]['fromDate']})")
    print(f"   newest candle age: {age} (compare with market hours to judge delay)")
    print(f"   zero-volume candles: {zero} of {len(rows)}")

    per_day = defaultdict(float)
    for c in rows:
        local = parse_time(c["fromDate"]).astimezone(LONDON)
        per_day[local.date()] += c.get("volume") or 0
        if local.strftime("%H:%M") in AUCTION_TIMES and interval != "FifteenMinutes":
            print(f"   auction bar {local:%Y-%m-%d %H:%M} London: volume {c.get('volume')}")
    return per_day


def main():
    for var in ("ETORO_API_KEY", "ETORO_USER_KEY"):
        if not os.environ.get(var):
            sys.exit(f"Set {var} first (eToro: Settings, Trading, API Key Management).")
    symbol = sys.argv[1] if len(sys.argv) > 1 else "VOD.L"
    instrument_id = find_instrument(symbol)

    sums = {interval: report(interval, candles(instrument_id, interval)) for interval in INTRADAY}

    daily = candles(instrument_id, "OneDay", 10)
    print("\n== Daily volume vs summed intraday volume (London dates)")
    print(f"   {'date':<12}{'OneDay':>14}" + "".join(f"{i:>16}" for i in INTRADAY))
    for c in daily:
        day = parse_time(c["fromDate"]).astimezone(LONDON).date()
        cells = "".join(f"{sums[i].get(day, 0):>16,.0f}" for i in INTRADAY)
        print(f"   {day!s:<12}{c.get('volume') or 0:>14,.0f}{cells}")
    print("\nAlso compare one day's OneDay volume with the LSE's published daily volume for the share.")


if __name__ == "__main__":
    main()
