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

Use `references/routing-catalog.json` through `scripts/review_graph_plan.py`,
which owns catalog/router/rule IDs, skill paths, priorities, and synthesis dependencies.

1. Classify captured paths. For Markdown shell fences feeding Python, consult
   `python-review-orchestrator` and select `python.style` even when capture misses them.
2. Run `review_graph_runtime.py routing-projection` with capture mode, requested/captured paths,
   consulted routers and `captured_python_example_paths`. Inspect candidates, matches and
   semantic triggers. Resolve ownership and applicability using the surface's
   `references/check-routing.md`. Leave orchestrator bodies unloaded.
3. Inspect the affected contracts and return `routing_overrides` for each matched
   specialist: select it, justify `not-applicable`, reuse exact evidence, or record
   an exclusion/blocker. Include semantic additions even without path matches.
   Omit catalog-owned identity fields. File extensions alone cannot select a language suite.
4. The planner rejects unassessed path-matched specialists. It retains mandatory
   classifier surfaces, independent review, and syntheses, expands unmatched
   omissions to `not-applicable`, and verifies exhaustive closure.

Every applicable leaf remains required; resolve late handoffs before dependent work.

Run the dormant [TypeSafe experiment](references/routing-experiment.md) only when
requested. Freeze ordinary routing first; preserve its decisions and proof gates.

## Execute Review Nodes

Dispatch leaves with their frozen `dispatch.skill_path` and owned paths. Workers publish
`ReviewPayload` audits or `SynthesisPayload` syntheses through dispatch-bound
commands. The runtime validates, binds approval retries, and atomically persists
their bytes. Return publication receipts; `compile-node` reads persisted payloads.
Workers never author fingerprints, digests, evidence IDs, execution metadata,
canonical Markdown, or machine-evidence JSON. Use
`review_graph_runtime.py materialize-dispatches` for planner-owned dispatches.

The materialized command policy is authoritative. Review nodes attest to every
command and do not execute validator-owned commands without an exact duplicate
authorization; authorized results remain explicit reusable evidence.
Audits reference dispatched planned-validation IDs/digests instead of restating
execution identities.
Identical skill/source/scope leaves execute once; each catalog requirement
retains ownership of the coalesced judgment and evidence.

Capture before/after execution. Run `compile-node` with node ID, signed
dispatches, captures and journal. Accept only compiler-verified sealed evidence.
Recovery: [replacement](references/state-transitions.md#replace-an-invalidated-audit) or [continuation/exclusions](references/partial-audits.md).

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

Journal verified lifecycle events with `journal-append`. With a current capture,
use `schedule-ready` for grouped/mixed lanes or `next-ready` for isolated dispatches;
follow returned continuations. `next-ready --output-dir` creates immutable generations.
Reconcile accepted handoffs before expansion; only new triggers reroute. Use
`advance-after-mutation` after authorized repairs to recapture, invalidate stale
nodes, and materialize the replacement graph.
For unchanged-content Git edits, use `resume-after-external-metadata`.
Interleaved repair/staging: [attributed continuation](references/state-transitions.md#interleaved-repairs-and-staging).
External edits: [resume-after-external-source](references/state-transitions.md#external-source-edits).
For explicitly requested verification after handoff, use
[verify-post-handoff](references/state-transitions.md#verification-requested-after-handoff).
Declare semantic `git_dependencies` to preserve source-discovery audits; follow
its continuation and [state transitions](references/state-transitions.md).
Retain both Git captures and the user's index.
Authorized commits: [commit/CI handoff](references/state-transitions.md#authorized-commit-and-native-ci-handoff).
For routine delivery, run `report-delivery` and disclose affected verification
and outstanding CI; its report remains uncertified. For explicit certification,
run `finalize-proof` with the signed dispatch set and journal after every
applicable review and validation requirement has accepted non-stale evidence.
It derives the mappings, manifest, and `RepositoryReviewProof`; report complete
only when its verifier returns `complete` and the platform/CI gate is reconciled.
Proof completeness does not establish CI inspection. Report repository readiness from
the routine verified delivery report, or typed synthesis for certification,
separately from proof completeness and validation success.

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
