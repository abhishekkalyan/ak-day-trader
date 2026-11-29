# Market data source for LSE intraday bars

Question: which source should ak-day-trader use for 1 to 15 minute bars with real exchange-traded volume on large LSE shares (FTSE 100 and FTSE 250), for a UK individual, personal non-commercial use? Trading 212's Public API has no price or candle endpoint (see [requirements.md](../requirements.md)).

All sources were read on 2026-11-29. "Silent" means the primary source does not say.

## Recommendation

**Primary: Interactive Brokers (IBKR) API, with the LSE UK Level 1 subscription.** It is the only candidate whose primary sources show exchange-licensed real-time LSE data at a retail price: "LSE UK (L1)" costs GBP 1.00 a month for a non-professional subscriber [IB1]. Historical TRADES bars carry "total traded volume" per bar [IB3], so the volume profile is built from exchange trade data rather than an aggregator. IB (U.K.) Limited is FCA-regulated in London, so a UK resident can open an account [IB1]. Caveats: it needs an IBKR account (separate from Trading 212) holding at least USD 500 equity to keep market data subscriptions [IB1]; the API runs through a local TWS or IB Gateway process; historical requests are paced at 60 per ten minutes [IB2]; and IB filters some trade types out of TRADES volume, so its volume runs lower than an unfiltered feed [IB3].

**Fallback: Financial Modeling Prep (FMP) Premium.** A plain REST API with no extra brokerage account. Premium is the cheapest plan whose 1, 5, 15, 30 minute and 1 and 4 hour stock charts cover "US, UK, and Canada Exchanges", at USD 69 a month, or USD 49 a month billed yearly, with 750 calls a minute [FMP1]. Its terms grant a personal, non-commercial licence and explicitly allow FMP data to be passed to a personal AI assistant for your own analysis [FMP2], which matches an agent setup. Caveats: FMP does not say whether UK bars are real-time or delayed, which venue the volume comes from, or whether auction volume is included [FMP1][FMP3]; and the terms forbid storing data so as to build a standalone archive that substitutes for the subscription [FMP2]. Volume quality must be checked against IBKR or the exchange before the fallback is trusted.

Key caveats for both:

- Neither primary source states whether opening and closing auction volume is included in intraday bars. This matters: in a free Yahoo sample, the 08:00 and 16:30 bars for VOD.L had zero volume (see [Yahoo Finance](#yahoo-finance-via-yfinance)).
- Neither source matches Trading 212's own prices, so the reconciliation step in requirements.md still applies.
- If the user does not want a second brokerage account, swap the order: FMP primary, and accept that volume quality is unverified until tested.

## Comparison of surviving candidates

| Criterion | IBKR API | FMP Premium | EODHD Active Trader | Twelve Data | Yahoo (yfinance) |
| --- | --- | --- | --- | --- | --- |
| 1. UK availability | Yes, IB (U.K.) Ltd, FCA-regulated [IB1] | Yes, self-serve personal plans [FMP1] | Yes, self-serve [EOD1] | Yes, self-serve [TD1] | No signup needed |
| 2. Free tier / cheapest paid tier that fits | No data-only plan; LSE UK L1 GBP 1.00/month non-pro, plus USD 500 minimum equity [IB1] | Free: 250 calls/day, EOD only. Premium: USD 69/month or USD 49/month yearly [FMP1] | Free: 20 calls/day, no intraday. Active trader: USD 29.99/month or USD 299.90/year [EOD1] | Free: 8 credits/min, US only. LSE needs Grow (from USD 29/month) at minimum [TD1][TD2] | Free |
| 3. LSE delay | Real-time with subscription; delayed LSE is 15 minutes [IB1] | Silent for UK [FMP1] | Intraday bars are finalised 2 to 3 hours after close; live quotes 15 to 20 minutes delayed [EOD2][EOD3] | LSE row says "EOD" [TD2]; Pro promises "real-time EU", but LSE is not named [TD1] | Silent; sample bars covered the full session |
| 4. LSE intraday coverage and history | LSE covered [IB1]; bars of 30 seconds or less unavailable after six months, larger bars silent [IB2] | 1 min to 4 hour for UK on Premium [FMP1]; depth for UK intraday silent | LSE listed [EOD4]; 5m and 1h from October 2020, 1m "not guaranteed" [EOD2] | VOD listed on LSE via public endpoint (tested); intraday availability for LSE silent [TD2] | Tested: 1m for last 8 days, 5m and 15m for last 60 days |
| 5. Volume accuracy | Exchange trade data, filtered for some trade types [IB3]; auctions silent | Source and auctions silent | Footer says pricing is "not using exchanges data feeds", aggregated by VWAP from 100+ sources [EOD5] | Silent | Opening and closing bars showed zero volume; 5m bar sum did not match reported day volume (tested) |
| 6. Rate limits | 60 historical requests per 10 minutes; no identical request within 15 seconds [IB2] | 750 calls/minute; 50 GB per 30 days [FMP1] | 1,000/min, 100,000 calls/day; intraday costs 5 calls [EOD1][EOD2] | 55 to 377 credits/min on Grow [TD1] | Unpublished |
| 7. Terms for personal use | Non-professional means a natural person not registered or acting as an adviser [IB1]; API terms not read | Personal only; no redistribution; no archive that substitutes for the subscription; personal AI use allowed [FMP2] | Non-pro may "store, manipulate, and analyze" for private use; no redistribution [EOD5] | Store for internal use; no caching beyond documented timeframes [TD3] | Yahoo terms bar automated data collection without prior permission [Y1] |
| 8. Ease of use | Official TWS API (Python, Java, C++, C#) via local Gateway [IB4]; no official TypeScript | REST; no maintained official SDK found [FMP4] | REST; official Python library [EOD6] | REST and WebSocket; official Python SDK [TD4] | Unofficial Python library [Y2] |

## Candidates

### Interactive Brokers API

- Fees: "LSE UK (L1)" is GBP 1.00 (non-professional) and GBP 56.00 (professional) a month; "LSE UK (L2)" GBP 7.00 non-professional [IB1].
- Free delayed data is offered on other products "where available"; the delayed table lists "LSE UK" at 15 minutes [IB1].
- Minimum equity to "subscribe and maintain market data" for an individual is USD 500 [IB1].
- Pacing: identical requests within 15 seconds, six or more for the same contract within two seconds, or more than 60 within ten minutes, cause a pacing violation. Bars of 30 seconds or less are unavailable once older than six months [IB2].
- TRADES bars give "total traded volume"; IB's feed is filtered for some trade types (combos, block trades, derivatives), so volume is lower than an unfiltered feed [IB3].
- Silent: whether historical bars need the L1 subscription, whether the paper account inherits the live account's subscriptions, and whether LSE auction prints are in TRADES bars.
- Not read: IB's API licence terms on storing data.

### Financial Modeling Prep

- Plans for personal use: Basic USD 0 (250 calls/day, end of day), Starter USD 29 or USD 19 yearly ("US Coverage"), Premium USD 69 or USD 49 yearly ("UK and Canada Coverage", "Intraday Charts"), Ultimate USD 139 or USD 99 yearly ("Global Coverage", "1 Minute Intraday Charting") [FMP1].
- The pricing table lists each of the 1 Min to 4 Hour Interval Stock Chart endpoints on Premium as "Symbol Limited to US, UK, and Canada Exchanges" [FMP1]. The two statements on 1 minute bars (Premium table vs Ultimate feature list) conflict; confirm after signup.
- "Real-time Data" is "Included" on Starter and Premium, but the page does not say this applies to UK symbols [FMP1].
- Endpoint: `https://financialmodelingprep.com/stable/historical-chart/5min?symbol=...`, bars include volume [FMP3]. The docs show only a US example (AAPL); the UK symbol format was not confirmed (the demo key is rejected).
- Terms (updated 2026-11-17): licence "solely for your own personal, non-business and non-commercial purposes"; no redistribution or sharing of derived signals; no retaining data "for the purpose or with the effect of creating or reconstituting a standalone copy, archive"; personal AI assistant use is permitted [FMP2].

### EODHD

- Active trader plan (EOD plus intraday) USD 29.99/month or USD 299.90/year, 100,000 calls/day, 1,000/min; free plan has no intraday [EOD1].
- Intraday API: intervals 1m, 5m, 1h only (no 15m, so 15 minute bars must be built from 5m). Non-US 5m and 1h from October 2020. Data is "delayed and finalized about 2-3 hours after the market close". 5 calls per request. Max range per request 120 days (1m), 600 days (5m) [EOD2].
- That delay makes EODHD usable for the previous session's volume profile but not for the 15 minute pullback trigger during the session.
- The site disclaimer states pricing comes from "OTC, peer to peer trades and trading platforms over 100+ sources", aggregated "via VWAP method" [EOD5]. This is boilerplate on the terms page, but taken at face value it conflicts with the need for real exchange volume.
- Not chosen as fallback for those two reasons.

### Twelve Data

- LSE (XLON) is listed with minimum individual plan "Grow" and delay "EOD" [TD2]. The XLON page also lists "EOD" and does not mention intraday [TD5].
- Grow adds "EOD global equities and ETFs market data"; Pro adds "Real-time EU market data" from USD 99/month [TD1]. Whether LSE intraday bars are available on Grow or Pro is ambiguous.
- A real-time UK venue exists only as the Cboe Europe add-on [TD1], which is Cboe's own book, not LSE volume.
- Public `/stocks` endpoint (no key) returned VOD on LSE, MIC XLON, currency GBp (tested 2026-11-29).
- Not chosen: LSE intraday is not confirmed by any primary source.

### Yahoo Finance via yfinance

- Works without a key: `query1.finance.yahoo.com/v8/finance/chart/VOD.L` returned 5 minute bars with volume (tested 2026-11-29).
- Lookback (from the endpoint's own error messages): "Only 8 days worth of 1m granularity data are allowed to be fetched per request"; 5m "must be within the last 60 days" (tested).
- On 2026-11-27 the 08:00 and 16:30 5m bars had zero volume, and the sum of 5m volume (39.4m) did not match the reported `regularMarketVolume` (28.7m) (tested). Volume is not reliable for a volume profile without further checks.
- yfinance says the Yahoo API "is intended for personal use only", that it is not affiliated with Yahoo, and to refer to Yahoo's terms [Y2]. Yahoo's terms prohibit accessing or collecting data "using any automated means" without express prior permission (section 2(d)(9)) [Y1]. The US terms were read; the UK version was not checked.
- Not chosen: terms forbid the automated use this project needs. Usable only for a one-off manual sanity check.

### eToro Public API

Added after the first pass, at the user's request.

- Candles: `GET /api/v1/market-data/instruments/{instrumentId}/history/candles/{direction}/{interval}/{candlesCount}`, intervals `OneMinute`, `FiveMinutes`, `TenMinutes`, `FifteenMinutes`, `ThirtyMinutes`, `OneHour`, `FourHours`, `OneDay`, `OneWeek`; at most 1000 candles per call [ET1].
- Volume: each candle has a `volume` field, "Trading volume during the candle period" [ET1]. The docs do not say whether that is exchange volume or eToro's own, and the example response shows `0` volume. Silent on auctions.
- UK coverage: eToro added more than 1,000 UK stocks in 2024 through a London Stock Exchange market data agreement [ET4]. eToro's own LSE quote pages say "Delayed prices by LSE PLC" [ET5], but that is the website; the API docs are silent on delay and history depth [ET1][ET3].
- Access and cost: the API needs a verified eToro account [ET3]; no API price is published, and the Builders' Economy terms are marked "BETA PRODUCT" [ET6]. Countries are not listed beyond eToro reserving the right to limit access "to any user, area, or jurisdiction" [ET6]. A demo environment with simulated balances exists [ET7].
- Rate limits: the candles reference says 120 requests per 60 seconds, shared with nine other market data endpoints [ET1]; the rate limits page says 60 per minute for standard reads, per user key, rolling window [ET2]. The two pages disagree.
- Terms: "Permitted Use" covers tools for personal use with your own account [ET6]. The same terms forbid caching Licensed Content "beyond what is reasonably required for the Permitted Use" and forbid "create separate databases" from it, and say third-party data may be personal use only [ET6]. Disputes go to the courts of the British Virgin Islands [ET6].
- Ease of use: plain REST and a WebSocket (`wss://ws.etoro.com/ws`) with a candles channel [ET8]; examples use `fetch` and Python `requests`, no official SDK found [ET8].
- Verdict: a plausible free alternative to FMP, but not ranked until a test shows real, non-zero LSE volume that matches the exchange's daily total, and states the delay. It also means a second brokerage account, like IBKR, but with no published data fee.

## Dropped

- Alpaca market data: equities coverage is "US Stocks & ETFs" only [ALP1].
- Polygon, now Massive: stock data is a "comprehensive suite of U.S. stock market data", venues all US [MAS1]; cheapest stocks plan USD 199/month [MAS2].
- Alpha Vantage: intraday is premium-only (from USD 49.99, free is 25 requests/day) [AV2]; the docs give LSE examples (TSCO.LON) for daily, weekly and monthly series but only US examples for intraday, and are silent on LSE intraday [AV1]. Not worth a paid test given the alternatives.
- LSEG / London Stock Exchange direct: since January 2025 LSE and Turquoise real-time data end-user charges are waived for Private Investors, delivered through retail brokers and licensed redistributors; the page offers no direct product for individuals [LSE1]. The 2026 market data policy PDF was blocked (HTTP 403), so the delayed-data and non-display rules were not read.

## Open questions

1. IBKR: does requesting historical LSE bars through the API require the LSE UK L1 subscription, and does a paper account use the live account's subscriptions? Needs an account.
2. IBKR: are LSE opening and closing auction prints included in TRADES bars? Test by comparing a day's bar volume sum with the official LSE daily volume.
3. FMP: for UK symbols on Premium, are bars real-time or delayed, how far back do 1, 5 and 15 minute bars go, what is the symbol format (for example `VOD.L`), and is volume LSE-only or all UK venues? Needs a paid key.
4. FMP: does caching a rolling window of bars locally (for the volume profile and backtests) fall within "personal use", given the ban on building an archive? A human reading of the terms, or a question to FMP.
5. Twelve Data: are LSE intraday bars available on Grow, or only on Pro? A support question or a free-key test.
6. Human decision: is opening and funding (USD 500) an IBKR account acceptable just for data? If not, promote FMP to primary.
7. Volume scope: the strategy should decide whether the profile uses LSE order book volume only or all UK venues (Cboe, Turquoise, off-book). No source here documents which it returns.
8. eToro: for an LSE share (for example VOD), do API candles carry non-zero volume that sums to the LSE daily total, are they delayed, and how far back do 1, 5 and 15 minute candles go? Needs a verified eToro account and API key.
9. eToro: which rate limit applies to candles, 60 or 120 a minute? The two docs pages disagree.

## Sources

All read on 2026-11-29.

- [IB1] Interactive Brokers UK, Research, News and Market Data pricing: https://www.interactivebrokers.co.uk/en/pricing/research-news-marketdata.php
- [IB2] IB TWS API, Historical Data Limitations: https://interactivebrokers.github.io/tws-api/historical_limitations.html
- [IB3] IB TWS API, Historical Bar Data: https://interactivebrokers.github.io/tws-api/historical_bars.html
- [IB4] IB TWS API documentation home: https://interactivebrokers.github.io/tws-api/
- [FMP1] FMP pricing: https://site.financialmodelingprep.com/developer/docs/pricing
- [FMP2] FMP Terms of Service, including Acceptable Data Use Policy, AI Use Policy and Market Data Terms (updated 2026-11-17): https://site.financialmodelingprep.com/terms-of-service
- [FMP3] FMP 5 Min Interval Stock Chart API: https://site.financialmodelingprep.com/developer/docs/stable/intraday-5-min
- [FMP4] FMP GitHub repo (last pushed 2023-03-19, a usage description, not a maintained SDK): https://github.com/FinancialModelingPrepAPI/Financial-Modeling-Prep-API
- [EOD1] EODHD pricing: https://eodhd.com/pricing
- [EOD2] EODHD Intraday Historical Data API: https://eodhd.com/financial-apis/intraday-historical-data-api
- [EOD3] EODHD Live (delayed) API: https://eodhd.com/financial-apis/live-realtime-stocks-api
- [EOD4] EODHD supported exchanges: https://eodhd.com/financial-apis/list-supported-exchanges
- [EOD5] EODHD terms and conditions: https://eodhd.com/financial-apis/terms-conditions
- [EOD6] EODHD Python library: https://github.com/EodHistoricalData/EODHD-APIs-Python-Financial-Library
- [TD1] Twelve Data pricing (individual): https://twelvedata.com/pricing and https://twelvedata.com/pricing.md, and reference https://twelvedata.com/llms-full.txt
- [TD2] Twelve Data exchanges: https://twelvedata.com/exchanges
- [TD3] Twelve Data terms: https://twelvedata.com/terms
- [TD4] Twelve Data Python SDK: https://github.com/twelvedata/twelvedata-python
- [TD5] Twelve Data XLON page: https://twelvedata.com/exchanges/xlon
- [Y1] Yahoo Terms of Service (US): https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html
- [Y2] yfinance README: https://github.com/ranaroussi/yfinance
- [ALP1] Alpaca, About Market Data API: https://docs.alpaca.markets/docs/about-market-data-api
- [MAS1] Massive stocks overview: https://massive.com/docs/rest/stocks/overview
- [MAS2] Massive pricing: https://massive.com/pricing
- [AV1] Alpha Vantage documentation: https://www.alphavantage.co/documentation/
- [AV2] Alpha Vantage premium: https://www.alphavantage.co/premium/
- [LSE1] London Stock Exchange, Real-Time Market Data for Retail Investors: https://www.londonstockexchange.com/equities-trading/market-data/retail-investor-market-data-end-user-fee-waiver
- [ET1] eToro API reference, Get instrument candle history: https://api-portal.etoro.com/api-reference/market-data/get-instrument-candle-history
- [ET2] eToro API, Rate Limits: https://api-portal.etoro.com/core/getting-started/rate-limits
- [ET3] eToro API docs introduction: https://api-portal.etoro.com/
- [ET4] eToro press release, London Stock Exchange partnership (2024): https://www.etoro.com/news-and-analysis/press-releases/trading-and-investing-platform-etoro-teams-up-with-the-london-stock-exchange-to-offer-etoro-users-access-to-over-1000-additional-uk-stocks/
- [ET5] eToro market page, LSEG.L: https://www.etoro.com/markets/lseg.l
- [ET6] eToro Builders' Economy, Public API and App Store Terms of Use (17 February 2026): https://www.etoro.com/wp-content/uploads/2026/03/Master_eToro_Builders_Economy_Terms_17-Feb-2026-clean_R.pdf
- [ET7] eToro Builders, Getting Started: https://builders.etoro.com/learn/getting-started-with-etoro-api-v2
- [ET8] eToro Builders, Real-Time Market Data with WebSockets: https://builders.etoro.com/learn/real-time-market-data-websocket
- Not readable (HTTP 403): LSE Schedule B Market Data Policy 2026, https://docs.londonstockexchange.com/sites/default/files/documents/schedule-b-market-data-policy-2026.pdf
- Public endpoint tests (no key), 2026-11-29: `https://api.twelvedata.com/stocks?exchange=LSE&symbol=VOD`; `https://query1.finance.yahoo.com/v8/finance/chart/VOD.L` with intervals 1m, 5m, 15m.
