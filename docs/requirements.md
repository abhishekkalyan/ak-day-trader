# ak-day-trader: requirements and high-level design

Date: 2026-11-22 | Updated: 2026-11-29 | Author: Abhishek | Status: draft for review

## Purpose and scope

ak-day-trader is a personal, paper-money day-trading assistant: a team of AI agents that finds intraday candidates, analyses them, proposes trades, checks risk and places simulated orders, with every handoff saved to a persistent store.

In scope for version 1:

- Paper trading only. No real money and no live broker keys.
- One user, one machine, and one market to start: large, liquid US shares. UK shares are deferred.
- A research and learning tool that produces a full audit trail of why each simulated trade happened.

Out of scope: live trading, advice for other people, and high-frequency or tick-level strategies.

## Goals and non-goals

The goal is to learn, with no financial risk, whether an agent-orchestrated process can produce disciplined, explainable intraday decisions worth taking further.

Goals:

- Run a full daily cycle in paper mode: scan, analyse, propose, risk check, approve, execute, monitor, review.
- Make every decision traceable from signal to outcome.
- Let agents orchestrate the flow, with clear handoff points saved in a persistent store.
- Build the system spec-first and test-first, in thin slices.
- Produce honest performance numbers, including slippage and fees.

Non-goals:

- Guaranteeing or optimising profit.
- Tick-by-tick or latency-sensitive trading. Cadence is minutes, not milliseconds.
- Replacing the risk rules with model judgement.

## Guiding principles

Five principles decide trade-offs in the design.

1. Agents reason, code enforces. Agents propose and orchestrate. Limits, approvals and the kill switch are enforced in code at the tool boundary, never only in a prompt.
2. Handoffs go through the store. Agents never call each other directly. Each reads a record, works in a fresh context and writes a typed result.
3. Paper first, honestly. Simulated results must model slippage and fees, and success criteria are set before the first run.
4. Explainable by default. Every order links back to the signal, analysis, proposal and risk decision that produced it.
5. Build in thin slices. Each slice works end to end, is tested first, and is reviewed before the next one.

## Functional requirements

The system must support one full paper-trading day, end to end. Each requirement is testable.

| ID | Requirement |
| --- | --- |
| F1 | Scan the chosen market on a schedule and write ranked candidates to the store. |
| F2 | For each candidate, produce a catalyst analysis (news, filings, events) and a technical analysis (levels, trend, entry and exit zones). |
| F3 | Produce a trade proposal in a fixed schema: symbol, side, size, entry, stop, target, thesis, and links to its analyses. |
| F4 | Check every proposal against hard limits and write an approve or reject risk decision with reasons. |
| F5 | Require human approval for each order at first, with a setting to relax this later within limits. |
| F6 | Place simulated orders through a paper broker only, and record orders and fills. |
| F7 | Monitor open positions and raise exit or adjust tasks when conditions change. |
| F8 | Run an end-of-day review that scores outcomes against each thesis and writes lessons for the next day. |
| F9 | Provide a kill switch that halts new orders and flags open positions. |
| F10 | Produce a daily report: trades, reasons, P&L, slippage, rule breaches and lessons. |
| F11 | Resume safely after a crash without duplicating tasks or orders. |

## Strategy specification (version 1)

Decided on 2026-11-29. The first strategy is a long-only intraday pullback strategy. The numeric values below were accepted on 2026-12-20 as the version 1 starting values. They must be fixed in configuration before the first run, then left unchanged for the whole run.

Scope:

| Item | Decision |
| --- | --- |
| Market | Large, liquid US shares. UK shares are deferred until a usable UK data source is found. |
| Direction | Long only (buy low, sell the same day) |
| Holding time | 1 to 4 hours, flat before the close |
| Entry style | Pullback in an uptrend |
| Risk per trade | 1% of the account |
| Paper account | 10,000 USD on an Alpaca paper account (see [ADR 0002](adr/0002-alpaca-paper-broker.md)) |
| Trading window | Entries 14:45 to 17:30 UK time, flat by 20:45. (The deferred UK window was entries 08:15 to 12:00, flat by 16:15.) |

Rules, each of which must be testable:

| ID | Rule |
| --- | --- |
| S1 | Trend filter: the daily close is above the 50-day average with higher highs and higher lows, and the 1-hour chart is also rising. Otherwise the share is not a candidate. |
| S2 | Levels: compute the previous session's volume profile (point of control, value area low, value area high), plus the previous day's high and low and recent swing lows. |
| S3 | Pullback: on the 15-minute chart, price dips into one of the S2 support levels, ideally on lower volume than the rise before it. |
| S4 | Entry trigger: a bullish candle (hammer or bullish engulfing) forms at that level. Buy above the high of the signal candle. |
| S5 | Skip the trade if price closes below the value area low and cannot reclaim it, if reward is under 2 times risk, or if the company reports earnings that day. |
| S6 | Stop: below the lower of the dip low and the value area low, plus a small buffer. A stop is mandatory. |
| S7 | Size: shares = floor(account x 1% / (entry - stop)), then capped by the exposure limit. |
| S8 | Exit: target the nearest resistance (value area high, previous day's high or a high-volume level), at least 2 times risk away. Sell half at the target and move the stop to the entry price for the rest. Exit after 2 hours without progress and always before the window closes. |
| S9 | Daily limits: at most 3 trades a day, and stop for the day after 2 losing trades. |

Volume profile notes:

- Volume profile needs real traded volume, which shares have. Forex and CFD tick volume is not suitable.
- The profile must say which period it covers, because the point of control changes with the period chosen.
- The technical analyst computes the profile from intraday bars, so the data source must supply volume.

## Agent roles and handoffs

Agents never call each other. Each reads a task from the store, works in a fresh context and writes a result, and the orchestrator routes the next task.

![Agent roles and handoffs: all agents read and write the persistent store, and only the executor, behind a code-enforced gate, reaches the paper broker](images/architecture.svg)

The executor is the only agent with broker access, and the gate in code blocks any order that lacks an approved risk record.

| Agent | Job | Reads | Writes |
| --- | --- | --- | --- |
| Orchestrator | Plans the day, creates and routes tasks, handles failures | Task table, store summaries | tasks |
| Scanner | Finds and ranks intraday candidates | Market data | signals |
| Catalyst analyst | News, filings and events for each candidate | signals, news | analysis |
| Technical analyst | Levels, trend, entry and exit zones | signals, price bars | analysis |
| Strategist | Combines analyses into a proposal with stop and target, and reads past lessons | analysis, lessons | proposals |
| Risk officer | Applies the limits and may veto a trade | proposals, positions | risk_decisions |
| Approval | Human accepts or rejects each order, at first every order | proposals, risk_decisions | approval flag on the risk decision |
| Executor | Places paper orders once the gate passes | Approved proposals | orders, fills |
| Monitor | Watches open positions and raises exit tasks | positions, price bars | tasks, positions |
| Reviewer | Scores the day, writes lessons and the daily report | All records | journal, lessons |

## Persistence and handoff contract

The store is the only channel between agents. A handoff is a record written by one agent and read, by pointer, by the next.

Starting choice: SQLite for structured records (tasks, orders, fills, positions) and plain files for narrative output (theses, reviews). A single machine does not need a database server.

Task lifecycle: pending, claimed, done, failed or blocked. An agent claims a task atomically, so two agents never run the same one.

| Record | Written by | Read by |
| --- | --- | --- |
| signals | Scanner | Orchestrator, analysts |
| analysis | Catalyst and technical analysts | Strategist |
| proposals | Strategist | Risk officer, approval |
| risk_decisions | Risk officer | Executor, approval |
| orders and fills | Executor | Monitor, reviewer |
| positions | Executor, monitor | Orchestrator, monitor |
| journal and lessons | Reviewer | Strategist, report |

Contract rules:

- Every record has an id, a schema version, a content hash, a timestamp and the id of the task that produced it.
- Agents receive pointers (record ids), not copies of earlier output.
- Each agent starts with a fresh context window and reads only what its task points to.
- Writes are idempotent: repeating a task must not create a second order.

## Safety and risk controls

No order reaches the paper broker unless code confirms an approved risk decision for that exact proposal. This check lives in the broker tool, so an orchestrator or agent mistake cannot bypass it.

Hard controls, enforced in code:

- The broker tool refuses any order without an approved risk decision whose proposal hash matches.
- Limits on position size, total exposure, trades per day and daily loss. Numeric values are set in configuration and agreed before the first run.
- A mandatory stop on every proposal.
- A kill switch that blocks new orders until a human clears it.
- Paper mode is the only mode. Live credentials are never stored in the project.

Agent-level controls:

- The risk officer may reject a trade the rules would allow. It may never approve one the rules forbid.
- News and web text is treated as untrusted input, since it can contain instructions meant to mislead an agent.
- Only the executor holds the broker tool. Other agents are read-only.

## Data and broker requirements

The data and broker choices must meet these needs.

- Intraday bars at one-minute or five-minute resolution, with a clear statement of delay and gaps.
- News and filings, each with a publication timestamp, so analysis never uses information from the future.
- Symbol normalisation in one place, so a vendor never returns an empty result that an agent then fills with an invented price.
- A paper broker with an API, order types for market, limit and stop orders, and positions and fills that can be read back.
- A fallback order for data vendors, with failures recorded in the store.
- Free or low-cost sources for the first version. Free data can lag, so results must be checked against the broker before they are trusted.

Decision (2026-12-20): the paper broker is Alpaca paper trading, with Alpaca market data, recorded in [ADR 0002](adr/0002-alpaca-paper-broker.md). It supersedes the 2026-11-29 decision to use the Trading 212 practice account, which was made when UK shares were in scope. Trading 212 remains a possible later adapter behind the broker interface.

Consequences:

- One vendor supplies both bars and orders, so there is no price reconciliation step between a broker feed and a data feed.
- The paper account is in USD, so there is no currency conversion for sizing or P&L.
- Alpaca paper fills do not model slippage, price improvement or regulatory fees, so the evaluation still models them.
- The broker tool accepts only the paper base URL, so live trading cannot be reached by a configuration mistake.

Decision (2026-11-29): US shares come first, with Alpaca market data supplying intraday bars. UK shares follow once a UK data source is chosen, since Alpaca covers "US Stocks & ETFs" only and lists global stocks as not included. The UK candidates and their evidence are in [market-data-source.md](research/market-data-source.md). From Alpaca's documentation, read on 2026-11-29:

- Bars come from `GET https://data.alpaca.markets/v2/stocks/bars`, with minute to month timeframes (for example `5Min`, `15Min`) and fields for open, high, low, close, volume, trade count and VWAP.
- The `feed` parameter picks the source: `sip` covers all US exchanges, `iex` covers the Investors Exchange only. IEX is the only feed usable without a subscription for real-time data.
- Without real-time access, requests default to ending 15 minutes before now, which suggests the free plan can read full-market (SIP) bars older than 15 minutes. This must be confirmed with the account before it is relied on.
- The free plan allows 200 historical calls a minute and history back to 2016.

Consequences:

- The previous session's volume profile (S2) must be built from full-market SIP volume. IEX carries only part of US volume, so an IEX-only profile would put the point of control in the wrong place.
- Live triggers (S3, S4) can use IEX in real time or SIP 15 minutes late. Which one is used, and its delay, is recorded with each signal.

## Paper-trading evaluation and success criteria

The paper run counts as a success only if it meets criteria fixed before it starts. Paper fills are optimistic, so the evaluation models slippage and fees.

Measures to record for every day and for the whole run:

- Net P&L after modelled fees and slippage, and P&L against a simple benchmark for the market.
- Maximum drawdown, win rate, average win against average loss, and number of trades.
- Rule breaches, rejected proposals and reasons, and any order blocked by the gate.
- Agreement between the thesis written at entry and what happened.
- Cost per day for model calls, and failures or retries.

Proposed run rules, to be confirmed:

- Run for at least four to six weeks of market days before drawing conclusions.
- Fix the risk limits and the pass or fail thresholds before day one, and do not change them mid-run.
- Keep a human approval step for every order for the whole first run.
- Treat a good result as a reason to test further, never as evidence the strategy works.

Pass or fail thresholds (fixed 2026-12-20, not to be changed mid-run). The run passes only if all of these hold:

| Measure | Threshold |
| --- | --- |
| Length | 6 weeks of US market days |
| Number of trades | At least 30 |
| Net P&L after modelled fees and slippage | Above 0 |
| Maximum drawdown | Under 5% of the paper account |
| Rule breaches and gate bypasses | Zero |

Even a pass is a reason to test further, not evidence that the strategy works.

## Run cadence and approval

Decided on 2026-12-20.

- **Pre-market prep:** one job before the US open runs the scan, the levels and the previous-session volume profile for the day's candidates.
- **Intraday loop:** every 5 minutes inside the trading window, the task loop looks for entry triggers and monitors open positions and stops.
- **Time zone:** the windows in the strategy table are given in UK time. Implement them in New York time (entries 09:45 to 12:30, flat by 15:45), because the US and UK clock changes differ by a few weeks in March and in October or November, and the UK-time figures shift in those weeks.
- **Approval:** the human approves or rejects each order at a terminal prompt. The prompt sits behind a small interface so chat or phone can replace it later.

## Non-functional requirements

| Area | Requirement |
| --- | --- |
| Reliability | Resume after a crash from the store. A repeated task never creates a duplicate order. |
| Auditability | Every order traces back to a signal, analysis, proposal and risk decision. Records are append-only. |
| Repeatability | Agent output varies between runs, so decisions are saved and replayed from the store, not regenerated. |
| Latency | Cycle time in minutes. No requirement for tick-level speed. |
| Cost | Model and data cost per day is tracked and capped by a configured budget. |
| Security | Secrets live outside the repository. No live credentials. Untrusted text is never executed as instructions. |
| Testability | Risk, gate and broker logic have automated tests. Agents are tested with recorded inputs. |
| Portability | Runs on one machine. Store and broker are behind small interfaces so they can change later. |

## Build approach

The project lives in its own repository, ak-day-trader. The build is spec-driven and test-first: sharpen the terms, write a spec, split it into thin end-to-end slices with blocking links, build each slice test-first, review it, then open a pull request. Use prototypes for open design questions, such as whether an agent loop fits the cadence, and research notes for broker and data-source facts.

Suggested slice order, to be confirmed in the spec:

1. Store and task lifecycle, with claim and resume.
2. Paper broker wrapper with the gate that requires an approved risk decision.
3. Risk engine and kill switch.
4. One thin path: scanner to proposal to risk decision, saved to the store.
5. Approval step and executor.
6. Monitor, then reviewer and daily report.
7. Remaining analysts and the orchestrator loop.

## Constraints and compliance

- Paper money only for this version. Moving to live trading is a separate decision with its own requirements.
- Before any live trading, confirm with the employer's compliance team what rules cover personal trading accounts and outside business interests.
- The system is a personal research tool. Its output is not investment advice.
- Day-trading rules differ by market and broker (for example, US pattern day trader rules). They must be checked for the chosen market before any live use.
- Free data sources may be unofficial, delayed or rate-limited, and their terms of use must be respected.
- The repository must not contain secrets, API keys or personal account details.

## Open questions and decisions needed

- [x] Which market first: large, liquid US shares only (decided 2026-12-20, narrowed from US and UK on 2026-11-29 because UK data feeds are hard to use).
- [x] Which paper broker: Alpaca paper trading (decided 2026-12-20, see [ADR 0002](adr/0002-alpaca-paper-broker.md); the 2026-11-29 choice of the Trading 212 practice account is superseded).
- [x] Which market data feed supplies intraday bars with volume for US shares: Alpaca market data (decided 2026-11-29).
- [ ] Deferred: which market data feed supplies intraday bars with volume for UK shares (eToro to test first, then IBKR or FMP, see [market-data-source.md](research/market-data-source.md)). Not needed for version 1.
- [x] Confirm the free Alpaca plan returns SIP bars older than 15 minutes, so the volume profile uses full-market volume. Confirmed 2026-12-20 with `scripts/probe-alpaca-bars.py`: for AAPL on 2026-12-18 the SIP 1, 5 and 15 minute bars summed to 99.8% of the SIP daily volume, while IEX carried only about 3% of regular-hours volume, so use the SIP feed. Still untested: how fresh the newest SIP bar is during market hours (the market was closed when probed).
- [x] Orchestration approach: Claude Agent SDK with a SQLite store and a deterministic task loop in code (decided 2026-12-20, see [ADR 0001](adr/0001-orchestration-agent-sdk-sqlite.md)). Implementation language: Python (decided 2026-12-20).
- [x] Confirm the proposed numeric values in the strategy specification (1% risk, 2 times reward, 3 trades a day) and set pass or fail thresholds for the paper run (decided 2026-12-20, see the evaluation section).
- [x] How does the human approve an order: a terminal prompt for version 1 (decided 2026-12-20).
- [x] Run cadence and how market hours and pre-market preparation are handled: one pre-market prep job, then a 5-minute loop inside the window, implemented in New York time (decided 2026-12-20).
- [x] Confirm the keys the system will run on can read SIP history, since the Alpaca docs say a paper-only account is entitled to IEX data only. Confirmed 2026-12-20: the probe that read SIP history (99.8% of daily volume) used Alpaca paper keys. Real-time SIP access for paper keys is untested and not needed for the previous-session volume profile.
- [ ] Check Alpaca's API reference for trading rate limits, reading positions and fills back, and how to express S8 (half exit, then stop to entry) with bracket orders.
- [ ] Whether TradingAgents is added later as an optional pre-market analyst.

## Reference projects reviewed

None is adopted as is. Each informs one part of the design. Facts below come from the projects' own pages, read on 2026-11-22.

| Project | What it informs |
| --- | --- |
| [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) | Intraday skill flow (scan, news, entry, exit, risk, broker), paper trading through Alpaca MCP, approval before any order. |
| [HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) | Backtest validation, fee and slippage reruns, paper accounts, broker permission levels and a kill switch. Its README says broker trading is experimental. |
| [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) | Analyst, debate, trader and risk pipeline, memory and reflection, symbol and benchmark handling. Daily decisions only, no broker interface. |
| [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) | Paper mode with an approval step and a hash-chained session ledger. |
| [anthropics/financial-services](https://github.com/anthropics/financial-services) | Patterns for skills and agents that stage work for human sign-off. It is not a trading engine. |
| [mattpocock/skills](https://github.com/mattpocock/skills) | A public skill set: parallel fresh-context subagents and pointer-based handoffs. |
