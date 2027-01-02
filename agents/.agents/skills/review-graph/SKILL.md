---
name: review-graph
description: "Coordinate an exhaustive review across code, tooling, and docs with isolated judgments and a verified evidence record."
---

# Review Graph

Cover every applicable focused review; scripts own evidence identity and
reconciliation.

Read [the runtime contract](references/runtime-contract.md). Execute scripts;
inspect implementations only for failures or requested changes.

For PRs or platform-sensitive changes, apply
[platform/CI gates](references/platform-ci-review.md) before routing and final
reporting; missing skill reads or CI inspection block completion.

## Profiles

Routine delivery is the default; formal certification is explicit. Bootstrap freezes runtime/skills before planning; follow its commands.
Recovery/certification: [run profiles](references/run-profiles.md).

- **Adaptive grouped** (default): run read-only nodes concurrently across worker
  and coordinator lanes; permit worker-failure fallback.
- **Isolated**: fresh worker per node with declared adaptive fallback.
- **Isolated-only**: fresh workers without fallback; resume manifest when blocked.

`fork_turns: "none"` workers receive compact execution views, applicable
instructions/references, and lazy schema/provenance access. Coordinator execution records
`worker_created: false`, `fresh_context: false` under the same contract.

## Capture And Authorization

- Honor repository instructions, scope, base and exclusions. Default to branch.
  “Review this repo” selects baseline. For a delivery branch add `--base <PR-base>`.
  Report `review_scope` and `independent_review` before dispatch, specialist
  coverage and scope at delivery. Enable release readiness when requested.
- Run `capture_scope.py` before routing and after each authorized repair batch.
- Bootstrap with `review_graph_bootstrap.py` and follow its receipt's `next_command`.
  Starters: [branch just ci](references/bootstrap-starter.md), [baseline-release](references/baseline-release.md).
  Reserve `--full-output` for diagnosis.
- Fix only when authorized and never mutate Git state.
- [Lease managed proof storage](references/managed-storage.md) outside the checkout.
  Prefer safe ignored builds. Pause resumable runs.

## Route Compactly And Exhaustively

1. Classify paths and run `review_graph_runtime.py routing-projection` with
   capture mode, requested/captured paths, consulted routers and
   `captured_python_example_paths`. For shell fences executing Python, consult
   `python-review-orchestrator` and select `python.style` even if capture missed them.
2. Inspect contracts against matches and semantic triggers. Use the surface's
   `references/check-routing.md` or [repository matrix](../repo-review/references/check-routing.md)
   for direct specialists. Leave orchestrator bodies unloaded.
3. Submit `routing_overrides` for every matched specialist and semantic addition.
   Select, justify inapplicability, reuse exact evidence, exclude or report a blocker.
   [Routing handoff](references/routing-handoff.md) covers late discoveries.
   Resolve them before dependent work. Every applicable leaf remains required.

Apply [DRY](references/dry.md) across languages, tooling and docs.

Run the dormant [TypeSafe experiment](references/routing-experiment.md) only when
requested. Freeze ordinary routing first; preserve its decisions and proof gates.

## Execute Review Nodes

Run `materialize-dispatches` and follow the [worker contract](references/runtime-contract.md#review-workers)
with frozen `dispatch.skill_path` and owned paths. Honor command policy.
Workers publish compact payloads and return receipts. The compiler owns
fingerprints, digests, evidence IDs, execution metadata and native output.
Coalesce identical skill/source/scope reviews,
retaining every requirement's ownership.

Capture before and after execution. Accept only `compile-node` verified evidence.
Recovery uses [replacement](references/state-transitions.md#replace-an-invalidated-audit)
or [continuation/exclusions](references/partial-audits.md).

For a concrete change target, run `repository-independent-review` once on the
finished change, fresh and conclusion-blind; repeat only when subsequent changes
affect its judgment. It supplies structured judgments and observed fingerprints;
the compiler renders native sections and verifies them through `compile-node`.
Never send it specialist findings or synthesis context.

Use one comprehensive initial review and batch authorized fixes, including
requested optional findings. Follow the [bounded lifecycle](references/bounded-lifecycle.md):
check `review-control` before editing; permit two content-changing batches unless
explicitly extended. Format before capture, reuse eligible evidence, and verify
affected contracts. Pending CI or bookkeeping never independently restarts review.

At repair boundaries, follow [repair validation](references/repair-validation.md)
to schedule cheap canonical checks before affected review fanout.

## Validate Once

Before fanout, run `preflight-validation`; resolve blockers or retain blocked evidence.
Inspect `instruction_preflight` before fanout; follow
[instruction delivery](references/instruction-corpora.md) after context loss.

Collect exact validation requirements from accepted compact payloads. Coalesce
only identical source, command or recipe, working-directory, environment,
toolchain, feature, platform, artifact, and mutation-lock identities.
Narrative request and skip wording do not force duplicate execution; the plan
retains their per-requirement provenance.

Run each coalesced unit once through `review-validator` with fresh context and
its compact dispatch. Publish `ValidationPayload` without artifact identities;
snapshot immediately before/after execution and compile against both snapshots.
Keep one owner per execution, including reasoned red/green overlap. Failed
validation remains owner evidence. Unexpected outputs are rejected; adjacent
build intermediates require isolation. For launch/execution failures, use the
bounded [recovery operations](references/state-transitions.md) and declared
[executor permissions](references/validation-preflight.md).

## Synthesize From A Compact Bundle

Give synthesis workers the `synthesis-bundle` canonical hashed view, digest,
accepted predecessor IDs, and exclusions. Keep complete predecessor reports and
raw artifacts in the proof store.

## Complete And Report

Journal verified events with `journal-append`. Follow the scheduler's
continuations on a current capture. Use `advance-after-mutation` after
authorized repairs to recapture, invalidate stale nodes, and materialize the
replacement graph.
For unchanged-content Git edits, use `resume-after-external-metadata`.
Interleaved repair/staging: [attributed continuation](references/state-transitions.md#interleaved-repairs-and-staging).
External edits: [resume-after-external-source](references/state-transitions.md#external-source-edits).
For explicitly requested verification after handoff, use
[verify-post-handoff](references/state-transitions.md#verification-requested-after-handoff).
Declare semantic `git_dependencies` to preserve source-discovery audits; follow
its continuation and [state transitions](references/state-transitions.md).
Retain both Git captures and the user's index.
Authorized commits: [commit/CI handoff](references/state-transitions.md#authorized-commit-and-native-ci-handoff).
Follow the [delivery contract](references/runtime-contract.md#mutation-handoffs-and-proof).
Use `report-delivery` for routine work and `finalize-proof` for explicit
certification. Report affected verification and pending CI. Claim certification
only when the proof verifier returns `complete` and the platform/CI gate is
reconciled. Proof alone cannot establish CI inspection.

On user stop, interrupt workers immediately and persist `review-control action: stop`.
Separate delivered fixes, verification, CI, and proof; unfinished stopped/bounded
runs remain partial.

Report findings, changes, validation, blockers, skills, proof status, repository
state, and manifest location. Keep exhaustive evidence in the proof store.

Report stage costs as measured, estimated, or unavailable using
[graph accounting](references/routing-experiment.md#account-for-the-whole-graph).
Set external `REVIEW_GRAPH_USAGE_LEDGER` for runtime timings; preserve unknown
counts and failed/unfinished attempts.

Review outcomes: [typed contract](references/typed-results.md); read on rejection. Missing evidence stays blocked.
