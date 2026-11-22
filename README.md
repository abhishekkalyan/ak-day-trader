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

```mermaid
flowchart TB
    O["Orchestrator<br/>routes work, never trades"]
    S[("Persistent store<br/>tasks, records, journal, lessons")]
    A["Scanner, Catalyst analyst,<br/>Technical analyst, Strategist"]
    RO[Risk officer]
    subgraph GATE["Code-enforced gate: no approved risk record, no order"]
        AP["Approval<br/>human, at first"]
        EX["Executor<br/>only agent with broker access"]
    end
    PB["Paper broker<br/>simulated fills"]
    MR["Monitor and Reviewer"]
    O <--> S
    A <--> S
    RO <--> S
    AP <--> S
    EX <--> S
    MR <--> S
    EX --> PB
```

Guiding principles:

1. **Agents reason, code enforces.** Limits, approvals and the kill switch live in code at the tool boundary, never only in a prompt.
2. **Handoffs go through the store.** Typed records, passed by pointer.
3. **Paper first, honestly.** Slippage and fees are modelled, and success criteria are fixed before the first run.
4. **Explainable by default.** Every order traces back to the signal, analysis, proposal and risk decision behind it.
5. **Build in thin slices.** Each slice works end to end, is tested first and is reviewed.

## Documents

- [Requirements and high-level design](docs/requirements.md): scope, requirements F1 to F11, agent roles, the persistence contract, safety controls, evaluation criteria, open questions.
- [Nagare reference](docs/nagare.md): the original Nagare README this repository started from.

## Building it with Nagare

This repository started as a copy of [Nagare](docs/nagare.md), a set of plain markdown agent skills, and the build follows its main flow:

`/grill-with-docs` -> `/to-spec` -> `/to-tickets` -> `/implement` or `/implement-spec` (test-first with `/tdd`, closed out by `/code-review`) -> `/pr` -> `/retro`

To get started:

1. Copy or link the skills into your agent's skills directory (`scripts/link-skills.sh` links them for Claude Code and similar harnesses).
2. Run `/setup-nagare` once to record the issue tracker, triage labels and domain doc layout.
3. Run `/grill-with-docs` on `docs/requirements.md` to settle the domain terms.
4. Run `/to-spec` and `/to-tickets`, then build slice by slice.

Suggested slice order (to be confirmed in the spec): store and task lifecycle, paper broker with the gate, risk engine and kill switch, one thin scanner-to-proposal path, approval and executor, monitor and reviewer, then the remaining analysts and the orchestrator loop.

## Repository layout

```
docs/                  requirements and design, plus Nagare docs pages
skills/                Nagare skills (engineering, productivity)
.claude-plugin/        plugin manifest for the skills
scripts/               helper scripts for linking and listing skills
CLAUDE.md, AGENTS.md   instructions for coding agents working in this repo
GLOSSARY.md            domain glossary (still Nagare's, to be replaced for trading terms)
```

Application code will be added under its own folder as the slices are built.

## Licence and disclaimer

The skills and tooling are MIT licensed, with the original copyright notice kept in [LICENSE](LICENSE). Nothing in this repository is investment, legal or tax advice. Day trading is risky and most day traders lose money. Before any live trading, check the rules for your market and broker, and any rules from your employer that cover personal trading.

## Nagare skills reference

These split on one axis: who can invoke them. **User-invoked** skills are reachable only when you type them (e.g. `/grill-me`); their job is to orchestrate. **Model-invoked** skills can be invoked by you _or_ reached for automatically by the agent when the task fits; they hold the reusable discipline. A user-invoked skill may invoke model-invoked skills, but never another user-invoked one.

### Engineering

Skills for daily code work.

**User-invoked**

- **[ask-nagare](./skills/engineering/ask-nagare/SKILL.md)**: Ask which skill or flow fits your situation. A router over the user-invoked skills in this repo.
- **[grill-with-docs](./skills/engineering/grill-with-docs/SKILL.md)**: Grilling session that also builds your project's domain model, sharpening terminology and updating `GLOSSARY.md` and ADRs inline.
- **[triage](./skills/engineering/triage/SKILL.md)**: Move issues through a state machine of triage roles.
- **[improve-codebase-architecture](./skills/engineering/improve-codebase-architecture/SKILL.md)**: Scan a codebase for deepening opportunities, present them as a visual HTML report, then grill through whichever one you pick.
- **[setup-nagare](./skills/engineering/setup-nagare/SKILL.md)**: Configure this repo for the engineering skills (issue tracker, triage labels, domain doc layout). Run once per repo before using the other engineering skills.
- **[to-spec](./skills/engineering/to-spec/SKILL.md)**: Turn the current conversation into a spec and publish it to the issue tracker. No interview, just synthesizes what you've already discussed.
- **[to-tickets](./skills/engineering/to-tickets/SKILL.md)**: Break any plan, spec, or conversation into a set of tracer-bullet tickets, each declaring its blocking edges, as native blocking links on GitHub or Azure DevOps.
- **[implement](./skills/engineering/implement/SKILL.md)**: Build the work described by a spec or set of tickets, driving `/tdd` at pre-agreed seams and closing out with `/code-review` before committing.
- **[implement-spec](./skills/engineering/implement-spec/SKILL.md)**: Implement a whole spec on one integration branch. Works the tickets as a task graph, running implementer subagents across the ready frontier for maximum concurrency, then closes out with `/code-review`.
- **[wayfinder](./skills/engineering/wayfinder/SKILL.md)**: Plan a huge chunk of work, more than one agent session can hold, as a shared map of decision tickets on the issue tracker, and resolve them one at a time until the way to the destination is clear.
- **[retro](./skills/engineering/retro/SKILL.md)**: Suggest improvements to the coding agent's environment (navigation, automated checks, coding standards, steering files, tooling) after a session, most severe first.

**Model-invoked**

- **[prototype](./skills/engineering/prototype/SKILL.md)**: Build a throwaway prototype to answer a design question, either a single shareable HTML file for state/logic questions, or several radically different UI variations toggleable from one route.
- **[diagnosing-bugs](./skills/engineering/diagnosing-bugs/SKILL.md)**: Disciplined diagnosis loop for hard bugs and performance regressions: build a feedback loop that goes red on this bug → minimise → hypothesise → instrument → fix → regression-test.
- **[research](./skills/engineering/research/SKILL.md)**: Investigate a question against high-trust primary sources and capture the findings as a cited Markdown file in the repo, run as a background agent.
- **[tdd](./skills/engineering/tdd/SKILL.md)**: Test-driven development with a red-green-refactor loop. Builds features or fixes bugs one vertical slice at a time.
- **[domain-modeling](./skills/engineering/domain-modeling/SKILL.md)**: Actively build and sharpen a project's domain model: challenge terms against the glossary, stress-test with edge-case scenarios, and update `GLOSSARY.md` and ADRs inline.
- **[codebase-design](./skills/engineering/codebase-design/SKILL.md)**: Shared discipline and vocabulary for designing deep modules: a lot of behaviour behind a small interface, placed at a clean seam, testable through that interface.
- **[code-review](./skills/engineering/code-review/SKILL.md)**: Two-axis review of the diff since a fixed point: **Standards** (does it follow the repo's coding standards, plus a Fowler smell baseline?) and **Spec** (does it faithfully implement the originating issue/spec?), run as parallel sub-agents so neither pollutes the other.
- **[pr](./skills/engineering/pr/SKILL.md)**: The shape a pull request body should take: a summary as the smallest visual that makes the change clear, before/after evidence that it works, and a merge-danger call (one-way or two-way door, plus blast radius).
- **[wizard](./skills/engineering/wizard/SKILL.md)**: Generate an interactive bash wizard that walks a human through steps only they can perform: provisioning infrastructure, setting up credentials or CI secrets, walking an unfamiliar third-party dashboard, or running a one-off migration or cutover.

### Productivity

General workflow tools, not code-specific.

**User-invoked**

- **[grill-me](./skills/productivity/grill-me/SKILL.md)**: Get relentlessly interviewed about a plan or design until every branch of the design tree is resolved.
- **[handoff](./skills/productivity/handoff/SKILL.md)**: Compact the current conversation into a handoff document so another agent can continue the work.
- **[teach](./skills/productivity/teach/SKILL.md)**: Teach the user a new skill or concept over multiple sessions, using the current directory as a stateful teaching workspace.
- **[to-questionnaire](./skills/productivity/to-questionnaire/SKILL.md)**: Turn a decision you can't answer alone into a Markdown questionnaire for the one person who can, filled in async, or together over a meeting. It grills you about the send (who it's for, what you need back), not the subject.
- **[wait-what](./skills/productivity/wait-what/SKILL.md)**: Fire this the moment a message doesn't land. The agent re-pitches it with the context you're missing, in plain English, using your `GLOSSARY.md` vocabulary.

**Model-invoked**

- **[grilling](./skills/productivity/grilling/SKILL.md)**: Interview the user relentlessly about a plan, decision, or idea until every branch of the design tree is resolved. The reusable interview primitive behind `grill-me`, `grill-with-docs`, `triage`, `wayfinder` and `improve-codebase-architecture`.
- **[writing-for-agents](./skills/productivity/writing-for-agents/SKILL.md)**: Writing documents for agents: skills, AGENTS.md/CLAUDE.md, and any doc an agent reaches by a pointer.
