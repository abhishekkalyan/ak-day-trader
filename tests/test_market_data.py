import json
import os
import unittest
from datetime import date
from decimal import Decimal as D
from urllib.parse import parse_qs, urlparse

from daytrader.levels import (
    prior_day_high_low,
    swing_lows,
    volume_profile,
)
from daytrader.market_data import (
    AlpacaBarsClient,
    MarketDataError,
    normalise_symbol,
    parse_bars,
    previous_session_bars,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "synthetic_5min.json")


def load_fixture():
    with open(FIXTURE) as f:
        return json.load(f, parse_float=D)


class TestSymbols(unittest.TestCase):
    def test_normalises_case_and_whitespace(self):
        self.assertEqual(normalise_symbol("  aapl "), "AAPL")

    def test_class_share_uses_dot(self):
        self.assertEqual(normalise_symbol("brk-b"), "BRK.B")
        self.assertEqual(normalise_symbol("BRK.B"), "BRK.B")

    def test_rejects_empty_and_garbage(self):
        for bad in ("", "   ", None, "AAPL;DROP", "TOOLONGSYMBOL", "12"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                normalise_symbol(bad)


class TestParse(unittest.TestCase):
    def test_parses_bars_in_time_order(self):
        bars = parse_bars(load_fixture(), "aapl")
        self.assertEqual(len(bars), 8)
        self.assertEqual(bars[1].high, D("100.9"))
        self.assertEqual(bars[1].volume, 1000)
        self.assertEqual(bars, sorted(bars, key=lambda b: b.start))
        self.assertIsNotNone(bars[0].start.tzinfo)

    def test_empty_result_is_an_error_not_an_empty_list(self):
        with self.assertRaises(MarketDataError):
            parse_bars({"bars": {"AAPL": []}}, "AAPL")
        with self.assertRaises(MarketDataError):
            parse_bars({"bars": None}, "AAPL")
        with self.assertRaises(MarketDataError):
            parse_bars({"bars": {"MSFT": [{}]}}, "AAPL")


class FakeTransport:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, headers))
        return self.pages.pop(0)


class TestClient(unittest.TestCase):
    def env(self):
        return {"APCA_API_KEY_ID": "id-for-test", "APCA_API_SECRET_KEY": "secret-for-test"}

    def test_missing_keys_raise(self):
        with self.assertRaises(MarketDataError):
            AlpacaBarsClient(env={}, transport=FakeTransport([]))

    def test_defaults_to_sip_and_sends_expected_request(self):
        t = FakeTransport([load_fixture()])
        client = AlpacaBarsClient(env=self.env(), transport=t)
        bars = client.get_bars("aapl", "5Min", "2026-12-18T00:00:00Z", "2026-12-19T00:00:00Z")
        self.assertEqual(len(bars), 8)
        url, headers = t.calls[0]
        parsed = urlparse(url)
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
                         "https://data.alpaca.markets/v2/stocks/bars")
        q = parse_qs(parsed.query)
        self.assertEqual(q["symbols"], ["AAPL"])
        self.assertEqual(q["feed"], ["sip"])
        self.assertEqual(q["timeframe"], ["5Min"])
        self.assertEqual(headers["APCA-API-KEY-ID"], "id-for-test")

    def test_follows_pagination(self):
        data = load_fixture()
        rows = data["bars"]["AAPL"]
        p1 = {"bars": {"AAPL": rows[:3]}, "next_page_token": "tok"}
        p2 = {"bars": {"AAPL": rows[3:]}, "next_page_token": None}
        t = FakeTransport([p1, p2])
        client = AlpacaBarsClient(env=self.env(), transport=t)
        bars = client.get_bars("AAPL", "5Min", "2026-12-18T00:00:00Z")
        self.assertEqual(len(bars), 8)
        self.assertEqual(parse_qs(urlparse(t.calls[1][0]).query)["page_token"], ["tok"])

    def test_rejects_unknown_feed(self):
        with self.assertRaises(ValueError):
            AlpacaBarsClient(env=self.env(), transport=FakeTransport([]), feed="otc")

    def test_secret_not_in_url(self):
        t = FakeTransport([load_fixture()])
        AlpacaBarsClient(env=self.env(), transport=t).get_bars("AAPL", "5Min", "2026-12-18T00:00:00Z")
        self.assertNotIn("secret-for-test", t.calls[0][0])


class TestPreviousSession(unittest.TestCase):
    def test_keeps_only_regular_hours_of_latest_prior_day(self):
        bars = parse_bars(load_fixture(), "AAPL")
        day, session = previous_session_bars(bars, today=date(2026, 12, 21))
        self.assertEqual(day, date(2026, 12, 18))
        self.assertEqual(len(session), 6)  # pre-market and after-hours bars dropped
        self.assertNotIn(99999, [b.volume for b in session])

    def test_ignores_today(self):
        bars = parse_bars(load_fixture(), "AAPL")
        with self.assertRaises(MarketDataError):
            previous_session_bars(bars, today=date(2026, 12, 18))


class TestProfile(unittest.TestCase):
    """Hand-checked fixture: bin size 1.00, typical price (h+l+c)/3.

    The fixture (tests/fixtures/synthetic_5min.json) is SYNTHETIC: hand-built in
    Alpaca's response format and labelled AAPL for realism. It is not a
    recording of real market data. Abhishek accepted it in place of the recorded
    AAPL day that issue #14 asks for.

    Bins: 100 -> 1000, 101 -> 5000, 102 -> 2000, 103 -> 500. Total 8500.
    POC is the 101 bin (centre 101.5). 70% of 8500 is 5950. From 5000 the
    larger neighbour is the 102 bin (2000 vs 1000), giving 7000 >= 5950, so the
    value area is bins 101 and 102: low edge 101.0, high edge 103.0.
    """

    def profile(self):
        bars = parse_bars(load_fixture(), "AAPL")
        day, session = previous_session_bars(bars, today=date(2026, 12, 21))
        return volume_profile(session, bin_size=D("1.00"), session_date=day, symbol="AAPL", feed="sip")

    def test_poc_val_vah(self):
        p = self.profile()
        self.assertEqual(p.poc, D("101.5"))
        self.assertEqual(p.val, D("101.0"))
        self.assertEqual(p.vah, D("103.0"))
        self.assertEqual(p.total_volume, 8500)

    def test_states_period_and_source(self):
        p = self.profile()
        self.assertEqual(p.session_date, date(2026, 12, 18))
        self.assertEqual(p.symbol, "AAPL")
        self.assertEqual(p.feed, "sip")
        self.assertEqual(p.bin_size, D("1.00"))
        self.assertEqual(p.value_area_pct, D("0.70"))

    def test_high_volume_bins_listed(self):
        p = self.profile()
        self.assertEqual(p.volume_by_bin[D("101.5")], 5000)
        self.assertEqual(sum(p.volume_by_bin.values()), 8500)

    def test_is_pure(self):
        bars = parse_bars(load_fixture(), "AAPL")
        _, session = previous_session_bars(bars, today=date(2026, 12, 21))
        a = volume_profile(session, bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")
        b = volume_profile(session, bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")
        self.assertEqual(a, b)

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            volume_profile([], bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")
        bars = parse_bars(load_fixture(), "AAPL")
        with self.assertRaises(ValueError):
            volume_profile(bars, bin_size=D("0"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")
        with self.assertRaises(ValueError):
            volume_profile(bars, bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL",
                           feed="sip", value_area_pct=D("1.5"))

    def test_rejects_zero_total_volume(self):
        bars = parse_bars(
            {"bars": {"AAPL": [{"t": "2026-12-18T14:30:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 0}]}}, "AAPL")
        with self.assertRaises(ValueError):
            volume_profile(bars, bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")

    def test_value_area_stops_at_edge_of_profile(self):
        bars = parse_bars(
            {"bars": {"AAPL": [{"t": "2026-12-18T14:30:00Z", "o": 10, "h": 10, "l": 10, "c": 10, "v": 100}]}},
            "AAPL")
        p = volume_profile(bars, bin_size=D("1"), session_date=date(2026, 12, 18), symbol="AAPL", feed="sip")
        self.assertEqual((p.val, p.poc, p.vah), (D("10"), D("10.5"), D("11")))


def rows_bars(rows, symbol="X"):
    return parse_bars({"bars": {symbol: [
        {"t": "2026-12-18T14:30:00Z", "o": p, "h": p, "l": p, "c": p, "v": v} for p, v in rows]}}, symbol)


def profile_of(rows):
    return volume_profile(rows_bars(rows), bin_size=D("1"), session_date=date(2026, 12, 18),
                          symbol="X", feed="sip")


class TestProfileTies(unittest.TestCase):
    def test_poc_tie_goes_to_lower_price(self):
        p = profile_of([(D("10.5"), 100), (D("12.5"), 100)])
        self.assertEqual(p.poc, D("10.5"))

    def test_value_area_growth_tie_goes_up(self):
        # Bins 10:100, 11:300 (POC), 12:100. Target 350, held 300, neighbours tie.
        p = profile_of([(D("10.5"), 100), (D("11.5"), 300), (D("12.5"), 100)])
        self.assertEqual(p.val, D("11"))
        self.assertEqual(p.vah, D("13"))

    def test_gap_bin_is_empty_and_value_area_crosses_it(self):
        p = profile_of([(D("10.5"), 600), (D("12.5"), 400)])
        self.assertNotIn(D("11.5"), p.volume_by_bin)
        self.assertEqual(p.poc, D("10.5"))
        self.assertEqual((p.val, p.vah), (D("10"), D("13")))
        self.assertEqual(p.total_volume, 1000)


class TestDaylightSaving(unittest.TestCase):
    def test_summer_open_is_1330_utc(self):
        def row(t, v):
            return {"t": t, "o": 1, "h": 1, "l": 1, "c": 1, "v": v}
        bars = parse_bars({"bars": {"X": [
            row("2026-07-10T13:25:00Z", 1),   # 09:25 EDT, pre-market
            row("2026-07-10T13:30:00Z", 2),   # 09:30 EDT, the open
            row("2026-07-10T19:55:00Z", 3),   # 15:55 EDT
            row("2026-07-10T20:00:00Z", 4),   # 16:00 EDT, closed
        ]}}, "X")
        day, session = previous_session_bars(bars, today=date(2026, 7, 13))
        self.assertEqual(day, date(2026, 7, 10))
        self.assertEqual([b.volume for b in session], [2, 3])


class TestLevels(unittest.TestCase):
    def test_prior_day_high_low_uses_regular_hours(self):
        bars = parse_bars(load_fixture(), "AAPL")
        _, session = previous_session_bars(bars, today=date(2026, 12, 21))
        self.assertEqual(prior_day_high_low(session), (D("103.9"), D("100.1")))

    def test_swing_lows(self):
        def bar(low):
            return parse_bars({"bars": {"X": [{"t": "2026-12-18T14:30:00Z", "o": low, "h": low + 5,
                                               "l": low, "c": low, "v": 1}]}}, "X")[0]
        lows = [D(x) for x in (10, 8, 6, 9, 11, 7, 5, 8, 12)]
        bars = [bar(x) for x in lows]
        self.assertEqual(swing_lows(bars, left=2, right=2), [D(6), D(5)])
        self.assertEqual(swing_lows(bars[:3], left=2, right=2), [])


if __name__ == "__main__":
    unittest.main()
