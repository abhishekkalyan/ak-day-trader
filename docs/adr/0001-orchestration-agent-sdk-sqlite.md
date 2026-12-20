# 1. Orchestrate with the Claude Agent SDK, SQLite and a deterministic task loop

Date: 2026-12-20 | Status: accepted

## Context

`docs/requirements.md` fixes several constraints on orchestration: the store is the only channel between agents, records are append-only and replayable, each agent starts with a fresh context and reads only what its task points to, and the gate that blocks unapproved orders lives in code at the broker tool. The system must run unattended on a schedule, resume after a crash without duplicating orders, and test agents with recorded inputs.

Three approaches were considered:

- **A. Claude Agent SDK with a SQLite store**: a worker loop in our own code claims a task and makes one fresh SDK call per agent role.
- **B. Markdown skills with a script layer**: Claude Code skills drive the flow and scripts read and write the store.
- **C. LangGraph with a checkpointer**: a graph whose checkpointer persists state between nodes.

## Decision

Use **A**, with a **deterministic orchestrator written in code** rather than an LLM orchestrator agent.

- A worker loop claims tasks from the SQLite task table and routes by task type. Claim, resume and idempotency are implemented by us, as the requirements already specify.
- Each agent role that needs judgment (catalyst analyst, technical analyst, strategist, reviewer) is one independent SDK call with a fresh context. Agents never call each other.
- The risk officer, executor, gate, kill switch and most of the monitor and scanner are plain code.
- Only the executor holds the broker tool, and the gate lives inside that tool.
- Each SDK call's input and output are recorded against its task so a day can be replayed from the store.

## Consequences

- We write and test the runner (a few hundred lines) and the approval step ourselves.
- The store stays the single source of truth. There is no second state system.
- Replay and testing with recorded inputs are straightforward.
- It runs unattended as an ordinary process under a scheduler.
- This departs slightly from the "Orchestrator" agent in the requirements: routing starts as code. An LLM orchestrator can be added later if failure handling needs judgment.

## Rejected

- **B** depends on an interactive Claude Code session, which is awkward to schedule and weaker for enforcing determinism and replay. It remains useful for prototyping.
- **C** adds a second, opaque state store beside ours, which conflicts with the store being the only channel and with replay from append-only records.

## Open follow-ups

- Read the Agent SDK's current docs before the first slice: per-agent tool restrictions, structured output, and how to record calls for replay.
- Choose the implementation language (Python or TypeScript).
