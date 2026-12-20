# ak-day-trader

Domain glossary for the paper-money day-trading assistant. Terms are added as they are settled; see `docs/requirements.md` for the full design.

## Language

**Signal**:
A scanner's ranked intraday candidate, written to the store.

**Proposal**:
A trade plan in a fixed schema: symbol, side, size, entry, stop, target, thesis, and links to its analyses.

**Risk decision**:
An approve or reject verdict on a **Proposal**, with reasons, checked against hard limits in code.

**Gate**:
The code-enforced check at the tool boundary that lets the executor reach the paper broker only with an approved **Risk decision**.

**Store**:
The persistent record through which agents hand off typed tasks and results. Agents never call each other directly.

## Flagged ambiguities

- None yet. Run a glossary pass over `docs/requirements.md` to settle remaining terms.
