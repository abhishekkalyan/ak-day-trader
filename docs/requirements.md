# ak-day-trader: requirements and high-level design

Date: 2026-11-22 | Author: Abhishek | Status: draft for review

## Purpose and scope

ak-day-trader is a personal, paper-money day-trading assistant: a team of AI agents that finds intraday candidates, analyses them, proposes trades, checks risk and places simulated orders, with every handoff saved to a persistent store.

In scope for version 1:

- Paper trading only. No real money and no live broker keys.
- One user, one machine, one market to start (to be chosen, see open questions).
- A research and learning tool that produces a full audit trail of why each simulated trade happened.

Out of scope: live trading, advice for other people, and high-frequency or tick-level strategies.

## Goals and non-goals

The goal is to learn, with no financial risk, whether an agent-orchestrated process can produce disciplined, explainable intraday decisions worth taking further.

Goals:

- Run a full daily cycle in paper mode: scan, analyse, propose, risk check, approve, execute, monitor, review.
- Make every decision traceable from signal to outcome.
- Let agents orchestrate the flow, with clear handoff points saved in a persistent store.
- Build the system with Nagare so the build itself is spec-driven and test-first.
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

## Agent roles and handoffs

Agents never call each other. Each reads a task from the store, works in a fresh context and writes a result, and the orchestrator routes the next task.

```mermaid
flowchart TB
    O["Orchestrator<br/>routes work, never trades"]
    S[("Persistent store<br/>tasks, records, journal, lessons")]
    SC[Scanner]
    CA[Catalyst analyst]
    TA[Technical analyst]
    ST[Strategist]
    RO[Risk officer]
    MO[Monitor]
    RV[Reviewer]
    subgraph GATE["Code-enforced gate: no approved risk record, no order"]
        AP["Approval<br/>human, at first"]
        EX["Executor<br/>only agent with broker access"]
    end
    PB["Paper broker<br/>simulated fills"]
    O <--> S
    SC <--> S
    CA <--> S
    TA <--> S
    ST <--> S
    RO <--> S
    AP <--> S
    EX <--> S
    MO <--> S
    RV <--> S
    EX --> PB
```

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

The data and broker choices depend on the market, which is still open. Whatever is chosen must meet these needs.

- Intraday bars at one-minute or five-minute resolution, with a clear statement of delay and gaps.
- News and filings, each with a publication timestamp, so analysis never uses information from the future.
- Symbol normalisation in one place, so a vendor never returns an empty result that an agent then fills with an invented price.
- A paper broker with an API, order types for market, limit and stop orders, and positions and fills that can be read back.
- A fallback order for data vendors, with failures recorded in the store.
- Free or low-cost sources for the first version. Free data can lag, so results must be checked against the broker before they are trusted.

Candidate approach: a broker paper account reached through an MCP server, as the day-trader-skill project does with Alpaca, subject to the market decision.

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

## Build approach using Nagare

The project lives in its own repository, ak-day-trader, with Nagare's skills copied in. The build follows Nagare's main flow: sharpen the idea, write a spec, split it into tickets, build test-first, review, open a pull request, then run a retro.

1. Run `/setup-nagare` once to record the issue tracker, triage labels and domain doc layout.
2. Run `/grill-with-docs` on this document to settle terms such as signal, proposal, risk decision and gate, and record them in `GLOSSARY.md` and decision records.
3. Run `/to-spec`, then `/to-tickets`, to produce thin end-to-end slices with blocking links.
4. Run `/implement` for sequential work or `/implement-spec` for parallel tickets. Both build test-first and close out with `/code-review`.
5. Use `/prototype` for open design questions, such as whether an agent loop fits the cadence, and `/research` for broker and data-source facts.
6. Open pull requests with `/pr` and finish each cycle with `/retro`.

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

- [ ] Which market first: US stocks, crypto or FX? Crypto trades around the clock, which makes paper testing easier. US stocks match the Alpaca-style flow.
- [ ] Which paper broker and which data feed for the first version?
- [ ] Orchestration approach: Claude Agent SDK subagents with a SQLite store, Nagare-style skills with a script layer, or LangGraph with a checkpointer?
- [ ] Numeric risk limits and pass or fail thresholds for the paper run.
- [ ] How does the human approve an order: terminal, chat or phone?
- [ ] Run cadence and how market hours and pre-market preparation are handled.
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
| [mattpocock/skills](https://github.com/mattpocock/skills) | A public skill set with the same structure as Nagare: parallel fresh-context subagents and pointer-based handoffs. |
