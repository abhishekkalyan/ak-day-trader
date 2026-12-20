# ak-day-trader

An AI-agent, paper-money day-trading assistant. A team of agents scans for intraday candidates, analyses them, proposes trades, checks risk and places simulated orders. Every handoff between agents is saved to a persistent store, so each decision can be traced and replayed.

> **Status:** requirements and design. There is no trading code yet.
> **Paper money only.** No real money, no live broker keys. This is a personal research tool and not investment advice.

## What it will do

One paper-trading day, end to end:

1. **Scan** the chosen market and rank intraday candidates.
2. **Analyse** each candidate for catalysts (news, filings, events) and technicals (levels, trend, entry and exit zones).
3. **Propose** a trade with size, entry, stop, target and a written thesis.
4. **Check risk** against hard limits, then ask a human to approve (at first, every order).
5. **Execute** on a simulated paper account and record fills.
6. **Monitor** open positions, then **review** the day and write lessons for tomorrow.

## How it is designed

Agents never call each other. Each one reads a task from the store, works in a fresh context and writes a typed result. An orchestrator agent routes the next task.

Guiding principles:

1. **Agents reason, code enforces.** Limits, approvals and the kill switch live in code at the tool boundary, never only in a prompt.
2. **Handoffs go through the store.** Typed records, passed by pointer.
3. **Paper first, honestly.** Slippage and fees are modelled, and success criteria are fixed before the first run.
4. **Explainable by default.** Every order traces back to the signal, analysis, proposal and risk decision behind it.
5. **Build in thin slices.** Each slice works end to end, is tested first and is reviewed.

## Documents

- [Requirements and high-level design](docs/requirements.md): scope, requirements F1 to F11, agent roles, the persistence contract, safety controls, evaluation criteria, open questions.

## Building it

The build goes in thin slices, each working end to end, tested first and reviewed. Suggested slice order (to be confirmed in the spec): store and task lifecycle, paper broker with the gate, risk engine and kill switch, one thin scanner-to-proposal path, approval and executor, monitor and reviewer, then the remaining analysts and the orchestrator loop.

## Repository layout

```
docs/                  requirements and design, research notes, tracker config
scripts/               spike scripts that probe market-data sources
CLAUDE.md, AGENTS.md   instructions for coding agents working in this repo
GLOSSARY.md            domain glossary
```

Application code lives under `src/daytrader/`, with tests in `tests/`. Run the tests with `PYTHONPATH=src python3 -m unittest discover -s tests -t .` (standard library only).

## Licence and disclaimer

The code and docs are MIT licensed. See [LICENSE](LICENSE). Nothing in this repository is investment, legal or tax advice. Day trading is risky and most day traders lose money. Before any live trading, check the rules for your market and broker, and any rules from your employer that cover personal trading.
