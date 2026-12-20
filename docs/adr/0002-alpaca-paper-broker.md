# 2. Use Alpaca paper trading as the broker for version 1

Date: 2026-12-20 | Status: accepted | Supersedes the 2026-11-29 decision in `docs/requirements.md` to use the Trading 212 practice account

## Context

The Trading 212 practice account was chosen on 2026-11-29 when version 1 covered US and UK shares and Alpaca could not trade UK shares. Version 1 is now US shares only (decided 2026-12-20), so that reason no longer applies. Trading 212 also brings costs that Alpaca does not:

- Its Public API is in beta and has no market data endpoint, so a second vendor supplies bars and prices must be reconciled between two feeds before every proposal.
- Its paper account is in GBP while US shares trade in USD, which leaves a currency conversion question for sizing (S7) and P&L.
- Whether its practice account fills orders realistically was never checked.

Alpaca already supplies the intraday bars (the probe in `scripts/probe-alpaca-bars.py` confirmed full-market SIP bars for the previous session) and has a paper trading environment.

## Decision

Use **Alpaca paper trading** for orders, positions and the paper account in version 1, alongside Alpaca market data. Keep the broker behind the small interface the requirements already call for, so Trading 212 or another broker can be added as an adapter later.

## What Alpaca's documentation says

From the Alpaca docs pages on paper trading, orders and user protection, read on 2026-12-20:

- The paper base URL is `https://paper-api.alpaca.markets`. Paper accounts have their own API keys, different from a live account's. Anyone globally can create a paper-only account.
- The paper API spec is the same as live. Order types are market, limit, stop and stop-limit, plus trailing stop. Bracket orders (`order_class` of `bracket`, with `take_profit` and `stop_loss` legs) are supported with `day` or `gtc` time in force, not in extended hours. The exit legs activate only after the entry fills.
- Paper fills happen only when an order becomes marketable. Paper does not model market impact, slippage from latency, queue position, price improvement or regulatory fees. About 10% of eligible orders receive a partial fill of random size. Order size is not checked against quoted size.
- The default paper balance is $100,000 in USD, and it can be set when an account is created or reset.
- Wash-trade protection applies to paper accounts. Conflicting orders are rejected, with bracket, OCO and trailing-stop orders excepted.

## Consequences

- No second vendor and no price reconciliation step between a broker feed and a data feed. The Trading 212 reconciliation requirement is dropped.
- The currency question disappears: the paper account is in USD. The paper account size becomes 10,000 USD (it was 10,000 GBP), set when the account is created or reset.
- Paper fills are optimistic, so slippage and fees must be modelled by us in the evaluation, as the requirements already say.
- A bracket order attaches the stop and target to the entry, which fits the mandatory stop (S6). Rule S8 sells half at the target and then moves the stop to the entry price, and a single bracket order may not express that. Exits for S8 may need separate orders, and the docs say replacing an OTO order is not yet supported. This must be settled when the executor slice is designed.
- Credentials are an Alpaca paper key pair, held outside the repository, with the paper base URL as the only trading endpoint. The executor's broker tool must refuse any other base URL, so live trading cannot happen by configuration mistake.

## Open follow-ups

- Resolved 2026-12-20: the paper docs say a paper-only account is entitled to IEX market data, but the probe that read full-market SIP history used paper keys, so paper keys can read SIP bars older than 15 minutes. Real-time SIP access for paper keys is untested and not needed for the previous-session volume profile.
- The pages read did not state trading API rate limits, how positions and fills are read back, or which feed drives paper fills. Check these in the API reference before the executor slice.
- Whether fractional shares work inside bracket orders is not stated. Version 1 can use whole shares, as S7 already takes the floor.
