# ak-day-trader

A paper-money, agent-based day-trading assistant. See `README.md` for the overview and `docs/requirements.md` for the requirements and design. Paper money only: no real money, no live broker keys.

No em-dashes anywhere in this repo's prose (docs, `README.md`, code comments). Where a sentence reaches for one, rewrite it instead with a comma, colon, period, parentheses, or a conjunction, whichever the sentence actually wants; never do a blind character substitution.

Any subagent you dispatch starts with a fresh context window. Some harnesses fork the parent conversation by default, and a fork inherits the parent's context, which is what the subagent was meant to escape.

## Agent skills

### Issue tracker

GitHub Issues on `abhishekkalyan/ak-day-trader`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Canonical names, unchanged. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
