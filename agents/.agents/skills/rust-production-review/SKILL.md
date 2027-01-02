---
name: rust-production-review
description: "Perform a broad Rust production audit, or reconcile specialist evidence and residual integration risks."
---

# Rust Production Review

Rust-orchestrator passes use the shared [execution-v1 contract](../rust-review-orchestrator/references/execution-v1.md).

Respect edition, MSRV, features, targets, safety and semver contracts.
Prioritize observable defects, broken invariants, unsoundness, scientific errors and release risk.

## Select the Mode

### Orchestrated final synthesis

Use this mode when `review-graph` or `rust-review-orchestrator` invokes the skill
after focused passes.

- Consume prior scope, selected skills, explicit skips, findings, fixes, and validators.
- Do not load the standalone checklist or rerun completed specialists.
- Revisit an earlier concern only when later edits invalidate its evidence or the handoff exposes a contradiction.
- Focus on residual dependency, unsafe, performance, simplification, validation, and cross-contract integration risk.
- Deduplicate findings and issue the final severity and readiness verdict.
- In a `review-graph` synthesis node, remain read-only and evidence-only. Do not
  edit, run validators, route work, or create subagents. Return missing or stale
  validation as an exact blocker for the coordinator.
- Consume the compiler-produced compact `SynthesisBundle`; do not request or
  load complete predecessor artifacts.

### Standalone broad review

For direct production, release or baseline audits, read
[standalone review](references/standalone-review.md), then apply the residual workflow.

## Ground Rules

- Read repository-local guidance before reviewing or editing.
- Default to changed Rust files and nearby contract owners.
- Use whole-repository baseline mode only when explicitly requested.
- Keep diagnostic reviews read-only. Apply fixes and run new validation only in
  standalone mode when explicitly authorized; graph synthesis is always
  read-only.
- Do not mutate git state without explicit permission.
- Verify current compiler, Cargo, dependency, and target behavior from authoritative sources when version sensitivity matters.
- Treat compilation, tests, model checking, dynamic analysis, independent scientific evidence, and reasoning as complementary.

## Scope and Evidence

Record:

- mode, files, packages, features, and targets in scope
- edition, MSRV, safety policy, semver promise, and supported configurations
- prior specialist evidence in orchestrated mode
- dependency changes, unsafe boundaries, performance claims, and available validators
- user-owned or unrelated work that must remain untouched

Provide table-ready evidence when invoked by an orchestrator or `review-graph`.

## Residual Workflow

In graph synthesis, assess these concerns only through accepted evidence and
return gaps to the coordinator. Source inspection and new checks below apply to
standalone or non-graph orchestration within its authorized scope.

### 1. Reconcile dependencies and integration

Check resolved APIs, enabled features, public exposure and stale transitive
assumptions after removals. Route manifest and publishing policy to
`rust-cargo-hygiene` and workflow mechanics to `project-tooling-review`.

Validate one dependency migration at a time where practical. Separate
behavioral, API, feature, MSRV and target effects.

### 2. Reconcile unsafe and trust boundaries

Identify `unsafe`, FFI, raw-pointer, unchecked-index, uninitialized-memory, layout, and external-invariant boundaries not already covered. Require a local safety argument, minimal unsafe scope, documented caller obligations, and evidence that safe code cannot violate the assumptions.

For raw pointers and `NonNull`, assess `try_cast_aligned` for alignment and
`cast_slice` for element counts. Before forming references, separately prove
bounds, provenance, initialization, validity, aliasing and lifetimes.

Require representative measurements and proportionate safety proofs for
unsafe optimizations. Where unsafe is forbidden, verify enforcement.

Standalone reviews run [scripts/embedded_rust.py](scripts/embedded_rust.py)
on scoped Rust and Python drivers. Apply the [embedded Rust check](references/embedded-rust.md)
to fixed and interpolated source, including fixtures and generated modules.
In synthesis require the source reader's compiler traces, risks, dispositions
and coverage. Report missing evidence as blocked without rerunning the check.

### 3. Review residual performance and simplification

Reuse `rust-invariant-performance` and `rust-simplification-review` evidence.
Apply [DRY](../review-graph/references/dry.md) to cross-module behavior.
Check residual complexity, hot-path copies and allocations, stale caches,
redundant APIs, helpers, tests and superseded custom machinery.

Require measurement for non-obvious performance changes and proof before deletion. Preserve behavior, invariants, errors, feature coverage, diagnostics, and regression value.

### 4. Reconcile validation and release risk

Map every material behavior, API, feature, target, scientific, or
state-transition change to evidence. In graph synthesis mode, consume accepted
validation without running or adding validators; return uncovered integration
requirements to the coordinator as blockers. In standalone mode, add only
missing integration validators. In non-graph orchestrated mode, follow the
parent validation workflow and add only uncovered evidence. Do not infer full
support from one toolchain, target, feature set, test suite, or benchmark.

If a late fix affects an earlier contract, return it to the owning skill and refresh its evidence before final classification.

## Severity

- **P0 — Release blocker:** unsoundness, undefined behavior through FFI/unsafe, build failure on a supported configuration, invariant corruption, data race, scientifically invalid result, or tests unable to detect critical failure.
- **P1 — Must fix:** reachable wrong behavior, failure-atomicity defect, recoverable public panic, serious compatibility or portability break, lost typed failure, or untested critical path.
- **P2 — High value:** meaningful API, maintainability, performance, diagnostic, or test improvement that need not block a preserved release.
- **P3 — Optional:** low-risk cleanup; keep this category small.

For every finding, show file/line evidence, the trigger and observable consequence, the violated contract, the smallest credible correction, and required validation. Distinguish confirmed defects from unavailable-evidence hypotheses.

## Final Report

In graph synthesis mode, return the dispatched
[SynthesisPayload](../review-graph/references/schemas/synthesis-payload.schema.json):
typed `readiness_verdict` (`ready`, `not-ready`, `blocked`) and `verdict_reasons`,
canonical findings with owner/disposition/source references, predecessor
coverage, routing closure, validation reconciliation, and cross-surface risks.
Remaining actionable findings mean `not-ready`; missing required evidence
means `blocked`. Keep readiness separate from graph completion and validator success.

Lead with unresolved P0/P1 findings. Include the readiness verdict, findings by severity, prior specialist outcomes and resolved contradictions, dependency/unsafe/deletion candidates, validators and exact results, supported configurations actually demonstrated, deferred work and residual risk, files changed, and confirmation that no git state mutation occurred when true.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
