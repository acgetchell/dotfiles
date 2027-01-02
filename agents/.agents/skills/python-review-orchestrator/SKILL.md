---
name: python-review-orchestrator
description: "Coordinate Python reviews spanning multiple contracts; use a focused skill for a single review concern."
---

# Python Review Orchestrator

Coordinate focused Python skills. Select each specialist independently from the contracts in the supplied scope.
Use [python-error-handling](../python-error-handling/SKILL.md) when failure
propagation, reporting or recovery affects callers. Carry its evidence into
production synthesis.

Route every Python code scope, including fixture-only changes, through
`python-style-hygiene` for the [embedded Python check](../python-production-review/references/embedded-python.md).
Assign ordinary behavior without a narrower source owner to the
[runtime audit](../python-production-review/SKILL.md#review-graph-source-audit)
before graph synthesis. Require source evidence before production synthesis. For changed subprocess
arguments, include unchanged test doubles in the caller trace.
Route potential [DRY](../review-graph/references/dry.md) violations across
modules and scripts to `python-simplification-review`.

## Ground Rules

Existing user authorization remains valid for the same operation and scope
across turns. A review is read-only; requested fixes include relevant local
edits and safe checks, but do not imply Git mutations or publication.

- Do not mutate git state unless the user has explicitly authorized that operation and scope.
- Respect repository-local instructions before inspecting or editing files.
- Honor an exact parent scope instead of narrowing it silently.

## Graph-Routing Mode

When `review-graph` requests a declarative handoff, read
[`review-graph/references/routing-handoff.md`](../review-graph/references/routing-handoff.md)
and apply the [specialist routing table](references/check-routing.md#individual-skill-routing)
to its records instead of running this skill's standalone pass loop.
Return semantic decisions for every matched specialist, including justified
`not-applicable` decisions, and additions beyond path matches. The planner rejects
unassessed matches, expands unmatched omissions, and selects mandatory synthesis. Preserve the
build-portability requirement for package mode, build metadata, installed
modules, or entry points, and attach exact validation requirements only to
selected records. Do not load specialist bodies, validate, synthesize, edit,
create subagents, or recursively invoke an orchestrator in graph-routing mode.

For a directly requested Python orchestration outside graph-routing mode, read
[`references/standalone-workflow.md`](references/standalone-workflow.md)
completely and follow its scope, routing, trace, validation, and reporting
workflow.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
