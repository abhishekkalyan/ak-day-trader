"""Alpaca market data: symbol normalisation, bars client and session selection.

Symbol normalisation lives here and only here. A vendor result with no bars is
an error (MarketDataError), never an empty list that a caller could fill with an
invented price. API keys come from environment variables and are never logged.
The network is reached only through an injectable transport, so tests never
touch it.
"""

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
NEW_YORK = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
FEEDS = ("sip", "iex")

_SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


class MarketDataError(Exception):
    """The vendor returned nothing usable, or the client is misconfigured."""


@dataclass(frozen=True)
class Bar:
    start: datetime  # timezone-aware, bar open time
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


def normalise_symbol(raw):
    """Return the canonical US symbol (upper case, class shares as BRK.B) or raise ValueError."""
    if not isinstance(raw, str):
        raise ValueError(f"symbol must be a string, got {raw!r}")
    sym = raw.strip().upper().replace("-", ".")
    if not _SYMBOL.match(sym):
        raise ValueError(f"not a valid US symbol: {raw!r}")
    return sym


def _dec(value):
    return Decimal(str(value))


def parse_bars(payload, symbol):
    """Turn an Alpaca bars payload into Bars in time order. Empty is an error."""
    sym = normalise_symbol(symbol)
    rows = ((payload or {}).get("bars") or {}).get(sym)
    if not rows:
        raise MarketDataError(f"no bars returned for {sym}")
    try:
        bars = [
            Bar(
                start=datetime.fromisoformat(r["t"].replace("Z", "+00:00")),
                open=_dec(r["o"]), high=_dec(r["h"]), low=_dec(r["l"]), close=_dec(r["c"]),
                volume=int(r["v"]),
            )
            for r in rows
        ]
    except (KeyError, ValueError, TypeError, ArithmeticError) as err:
        raise MarketDataError(f"malformed bar for {sym}: {err!r}") from err
    return sorted(bars, key=lambda b: b.start)


def _urllib_transport(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp, parse_float=Decimal)


class AlpacaBarsClient:
    """Reads historical bars. Defaults to the SIP feed (full-market volume).

    transport(url, headers) -> parsed JSON; injectable for tests.
    """

    def __init__(self, env=None, transport=None, feed="sip"):
        if feed not in FEEDS:
            raise ValueError(f"feed must be one of {FEEDS}, got {feed!r}")
        env = os.environ if env is None else env
        self._key = env.get("APCA_API_KEY_ID")
        self._secret = env.get("APCA_API_SECRET_KEY")
        if not self._key or not self._secret:
            raise MarketDataError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY in the environment")
        self._transport = transport or _urllib_transport
        self.feed = feed

    def get_bars(self, symbol, timeframe, start, end=None):
        sym = normalise_symbol(symbol)
        params = {"symbols": sym, "timeframe": timeframe, "start": start, "feed": self.feed,
                  "limit": 10000, "adjustment": "raw"}
        if end:
            params["end"] = end
        headers = {"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret,
                   "Accept": "application/json"}
        rows = []
        while True:
            data = self._transport(BARS_URL + "?" + urlencode(params), headers)
            rows += ((data or {}).get("bars") or {}).get(sym) or []
            token = (data or {}).get("next_page_token")
            if not token:
                break
            params["page_token"] = token
        return parse_bars({"bars": {sym: rows}}, sym)


def previous_session_bars(bars, today):
    """Return (session_date, regular-hours bars) for the latest session before `today`.

    Pre-market and after-hours bars are dropped. Raises MarketDataError if none.
    """
    by_day = {}
    for b in bars:
        local = b.start.astimezone(NEW_YORK)
        if local.date() < today and REGULAR_OPEN <= local.time() < REGULAR_CLOSE:
            by_day.setdefault(local.date(), []).append(b)
    if not by_day:
        raise MarketDataError(f"no regular-hours bars before {today}")
    day = max(by_day)
    return day, by_day[day]
