---
name: python-production-review
description: "Perform a broad Python production audit, or reconcile specialist evidence and remaining integration risks."
---

# Python Production Review

## Choose The Mode

### Orchestrated Mode

Use the handoff from the invoking coordinator.

- Do not load the standalone checklist in orchestrated mode.
- Treat specialist findings and validation as established evidence.
- Inspect cross-cutting integration and concerns that remain genuinely unowned.
- Do not repeat API design, parsing, error handling, CLI, scientific, notebook, support-tooling, packaging, or test checklists.

#### Direct Python coordinator

When `python-review-orchestrator` runs directly, use its per-specialist review
trace and shared validation ledger as the synthesis handoff. Reconcile the
recorded findings, fixes, and remaining integration risks. Follow the parent's
validation workflow for any uncovered integration path.

#### Review graph synthesis node

When `review-graph` dispatches this node, consume the compiler-produced compact
`SynthesisBundle` and only the accepted evidence it supplies. Remain read-only.
Return missing integration evidence or stale validation as an exact blocker for
the coordinator. Do not request full predecessor artifacts, inspect fresh source,
edit, run validators, route work, load another review skill, or create subagents.

### Standalone Mode

Use for direct reviews without an orchestrator.

- Read [`references/standalone-review.md`](references/standalone-review.md).
- Select only checklist sections that match the changed surface.
- Bring in focused skills when a concern requires their deeper workflow.

## Ownership Boundaries

Route primary ownership as follows:

- packaging, built artifacts, install behavior, runtime matrices, extras, and entry points: `python-build-portability`
- public and materially shared API concepts, signatures, typing, and compatible evolution: `python-api-design`
- user-facing CLI and application behavior: `python-cli-review`
- invariant-bearing input parsing and domain models: `python-parse-dont-validate`
- `python-error-handling` for failure propagation, translation, recovery and diagnostic boundaries
- mathematical and numerical validity: `python-scientific-review`
- development, release, benchmark, fixture, and CI scripts: `python-support-scripts`
- notebook structure and reproducibility: `jupyter-notebook-review`
- test design and durable evidence: `python-test-quality`
- justified code, test, and fixture pruning: `python-simplification-review`
- workflow mechanics, validators, and tool versions: `project-tooling-review`

Retain final responsibility for integration among those surfaces and for ordinary reusable Python modules that match none of them.

## Residual Review

For standalone and non-graph orchestration, inspect the relevant contracts below.
Graph synthesis evaluates only accepted evidence for those concerns.

### Public And Cross-Module Contracts

Use `python-api-design` for material public or cross-module interface changes.
Reconcile its caller contracts with parsing, installed imports, runtime effects,
and exception/resource behavior; do not repeat the API checklist when focused
evidence is available. Retain ordinary runtime correctness for reusable modules
with no narrower owner.

When annotation evaluation or the Python floor changes, read
[annotation compatibility](../python-build-portability/references/annotation-compatibility.md).

### Correctness And State

Trace accepted input through coordinated mutation, cache and index coherence, retries,
idempotence and post-error state. Check partial failures and atomic replacement.
Build a valid replacement before publishing coordinated changes.
Parsing owns construction invariants. Retain cross-component lifecycles here.

### Exceptions And Diagnostics

Reconcile error-handling evidence with resource ownership and observable
post-failure state. Where no specialist was needed, check for lost causes,
suppressed errors and ambiguous recovery across components.

Check library log propagation and application ownership of handlers.

### Resource And Lifetime Contracts

Check deterministic cleanup of files, sockets, subprocesses, temporary paths,
database connections, locks, iterators, context managers and background work
on early return, exceptions, cancellation, partial iteration, shutdown and
later acquisition failure. Flag unclear ownership, import-time acquisition,
callbacks retaining objects unexpectedly and generators without a documented
close path.

### Async And Concurrency

When async, threads, processes, signals, or callbacks are present, check cancellation, task ownership, shutdown, blocking calls in async contexts, race-prone shared state, lock scope, queue backpressure, exception propagation, and deterministic testing. Recommend a dedicated specialist only when this surface grows enough to justify one.

### Security And Privacy

Check reachable unsafe deserialization, shell construction, path traversal,
broad deletion, temporary-file exposure, secret logging, private-record output,
dynamic imports and trust in environment variables or external metadata.

Standalone reviews must run [scripts/embedded_python.py](scripts/embedded_python.py)
on the supplied Python scope. Trace fixed and interpolated strings through
wrappers into `python -c`, dynamic execution and generated scripts. Apply the
[shared check](references/embedded-python.md), including test fixtures.
In synthesis require the source reader's locations, risks, dispositions
and coverage. Report missing evidence as blocked without rerunning the check.

### Integration And Simplification

Reconcile contracts across modules, installed entry points, generated artifacts, documentation examples, and external consumers. Look for duplicated adapters, obsolete compatibility layers, redundant wrappers, or abstractions that make invariants harder to see. Recommend deletion only when callers and validation evidence support it.

Use `python-simplification-review` for material deletion or consolidation work.
Reuse its evidence when selected; do not repeat the pruning pass during synthesis.

## Final Validation

Keep implementation defects open until the original failing behavior is
verified. Extra cases, shell scripts and passing unrelated tests cannot
establish a Python repair. Require focused pytest evidence.

Apply one validation ledger in all execution modes, keyed by source/environment state,
built artifact and installation-target identity, Python/platform/dependency
configuration, instrumentation, and exact validator or test selection. In graph
synthesis mode, consume the accepted parent ledger without running or adding
validators; return uncovered integration requirements to the coordinator as
blockers. In standalone mode, create the ledger, reuse matching evidence, and
add validation only for an uncovered integration path. In non-graph
orchestrated mode, use the parent ledger and its
[full CI rules](../python-review-orchestrator/references/check-routing.md#escalate-to-full-ci).
Complete a user- or repository-required gate even after focused tests pass.
Record their overlap once. Repeat optional validation for changed inputs,
different configurations, or nondeterminism diagnosis.

Key platform entries by the actual executor and distinguish native runs from
focused emulation. Emulated boundary coverage cannot satisfy a native platform
configuration, and unexecuted matrix cells remain limitations. If available
native CI for the same source state fails after local or modeled checks passed,
preserve the contradiction as a readiness blocker until the defect is fixed
and current native evidence is reconciled.

## Output

In orchestrated mode, synthesize specialist outcomes, remove duplicate findings, identify cross-cutting blockers, and name residual risk. In standalone mode, lead with findings ordered by severity and list focused skills or checklist sections used. Always report validation performed, reused ledger evidence, and meaningful limitations.

In a `review-graph` synthesis node, use the dispatched
[SynthesisPayload schema](../review-graph/references/schemas/synthesis-payload.schema.json).
Return `readiness_verdict`: `ready` when required evidence reconciles and no
actionable finding remains, `not-ready` when findings remain, or `blocked` when
required evidence or routing is incomplete. Put exact reasons in
`verdict_reasons`; preserve finding ownership, dispositions, and source-finding
references, predecessor coverage, routing closure, validation results, and
cross-surface risks in their dedicated fields. A completed review and passing
validators do not imply repository readiness.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
