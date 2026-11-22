# Issue tracker: Azure DevOps

> **Status: unverified.** These commands were written from Microsoft's Azure CLI documentation and have not been run against a live Azure DevOps organisation. Test every operation on a sandbox project before relying on it, and fix this file where reality differs.

Specs and tickets for this repo live as Azure DevOps (ADO) work items. Use the Azure CLI with the `azure-devops` extension (`az boards`, `az repos`). If your organisation prefers an approved ADO MCP server, map each operation below to the equivalent tool and record the mapping here.

ADO calls issues **work items**. In these skills, "issue" and "ticket" mean a work item.

## Setup (once per machine and repo)

- Sign in: `az login`. Add the extension if missing: `az extension add --name azure-devops`.
- Set defaults so commands can omit flags: `az devops configure --defaults organization=https://dev.azure.com/<org> project=<project>`.
- Record the org, project, repo name, **process template** (Agile, Scrum, CMMI or custom), and the work item types and states below. Work item type and state names depend on the process, so read them from the project instead of assuming:
  - Types: `az boards work-item type list --output table`
  - Relation types: `az boards work-item relation list-type`

## Vocabulary mapping

| Skill concept | ADO work item |
| --- | --- |
| Spec | Feature (or Epic for a very large spec) |
| Ticket | Product Backlog Item (Scrum) or User Story (Agile) |
| Wayfinder map | Feature or Epic tagged `wayfinder:map` |
| Wayfinder decision ticket | Child work item of the map, tagged `wayfinder:<type>` |
| Triage role | Tag with the same name (see `triage-labels.md`) |
| Blocking edge ("blocked by A") | **Predecessor** link to A (A is the Predecessor, this ticket is its Successor) |
| Parent / sub-issue | **Parent** link |
| Claim | Set **Assigned To** |
| Closed / done | The process's final state (for example `Done` in Scrum, `Closed` in Agile) |

Fill in the exact type and state names for this project here: `<spec type>`, `<ticket type>`, `<done state>`, `<in-progress state>`.

## Conventions

- **Create a work item**: `az boards work-item create --type "<type>" --title "..." --description "..."`. Descriptions are HTML in ADO, so use simple HTML (`<p>`, `<ul>`, `<li>`, `<code>`), or write Markdown only if the project has Markdown enabled for that field. Set acceptance criteria with `--fields "Microsoft.VSTS.Common.AcceptanceCriteria=..."` where the type has that field.
- **Read a work item**: `az boards work-item show --id <id> --expand relations --output json`. Use `az boards work-item relation show --id <id>` for relations with friendly names.
- **List / search**: `az boards query --wiql "SELECT [System.Id], [System.Title], [System.State] FROM WorkItems WHERE [System.TeamProject] = @project AND [System.Tags] CONTAINS '<tag>' AND [System.State] <> '<done state>'" --output json`.
- **Parent link**: `az boards work-item relation add --id <child> --relation-type parent --target-id <parent>`. A work item can have only one parent. (Alternatively set `--fields "System.Parent=<parent>"` when creating.)
- **Blocking**: on the *blocked* ticket, add a Predecessor link to each blocker: `az boards work-item relation add --id <blocked> --relation-type predecessor --target-id <blocker>`. Create tickets in dependency order (blockers first) so real IDs exist. Check the accepted relation names with `az boards work-item relation list-type`.
- **Count open blockers**: read the ticket's relations (`show --expand relations`), keep those that are Predecessor links, fetch each predecessor's `System.State`, and count the ones that are not the done state. Zero means the ticket can start.
- **Comment**: `az boards work-item update --id <id> --discussion "..."`.
- **Apply / remove tags**: the `System.Tags` field is one semicolon-separated string and a write **replaces** it. Always read the current tags first, then write the full new list: `az boards work-item update --id <id> --fields "System.Tags=<tag1>; <tag2>"`.
- **Assign (claim)**: `az boards work-item update --id <id> --assigned-to "<user email>"`. Claim is the session's first write on a ticket. Before claiming, re-read the ticket; if it is already assigned or no longer startable, stop.
- **Change state**: `az boards work-item update --id <id> --state "<state>"`.
- **Close**: post the explanation with `--discussion`, then set the done state.

## Pull requests

- **Create**: `az repos pr create --title "..." --description "..." --source-branch <branch> --target-branch <default branch> --work-items <id> [<id>...]`. Add `--draft true` for a draft PR. Link the work items so the PR appears on each ticket.
- **Link or unlink work items**: `az repos pr work-item add --id <pr> --work-items <id>`.
- **Update**: `az repos pr update --id <pr> ...`. To mark a draft ready for review, check `az repos pr update --help` for the draft flag in your CLI version.
- Reviewers, required policies and branch policies are set in ADO. Never bypass policy (`--bypass-policy`) from a skill.
- Reference work items in commits and PR titles as `AB#<id>`.

**PRs as a request surface: no.** `/triage` works on work items only.

## When a skill says "publish to the issue tracker"

Create a work item of the spec type (for `to-spec`) or the ticket type (for `to-tickets`), tagged with the `ready-for-agent` role.

## When a skill says "fetch the relevant ticket"

Read it with `az boards work-item show --id <id> --expand relations`, plus its discussion.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single work item with **child** work items as tickets.

- **Map**: a Feature or Epic tagged `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body in its description.
- **Child ticket**: a work item with a **Parent** link to the map, tagged `wayfinder:<type>` (`research`, `prototype`, `grilling`, `task`). Once claimed, it is assigned to the driving dev.
- **Blocking**: Predecessor links, as under Conventions.
- **Frontier query**: list the map's child work items (the map's relations of type Child, or a WIQL query on the map's children), drop the ones in the done state, drop any with an open Predecessor (see **Count open blockers**) or an assignee. The first in map order wins.
- **Claim**: `az boards work-item update --id <n> --assigned-to "<user email>"`, the session's first write.
- **Resolve**: post the answer with `--discussion`, set the done state, then append a context pointer (gist + link) to the map's Decisions-so-far.

## Known unknowns to settle during the pilot

- Exact CLI behaviour for HTML vs Markdown descriptions on your project.
- Whether your process allows the Predecessor link between your chosen types.
- How cleanly parallel agents claim tickets (check for assignee races before relying on `/implement-spec` with several subagents).
- Service identity and permissions for the agent: least privilege, with an audit trail.
