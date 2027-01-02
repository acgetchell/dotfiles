# Complete Review Graph Planning

For late Cargo benchmark requirements, retain the exact target list, feature
selection, Cargo options, and harness arguments after `--`. Build-only
`--no-run`, Criterion `-- --test`, and measurement commands are distinct proof
obligations. A `bench-<target>` recipe (underscores become hyphens) is required
only when its inspected literal command or variadic argument expansion preserves
those selections. Parameterless timing recipes cannot replace fixture checks.
Complex or unsupported recipe expressions retain the focused command.
Missing required Cargo features still block dispatch. Add accepted specialist
requirements through `reconcile-validation-requirements` on the unchanged
captured epoch; no source mutation is needed to create this continuation.

Use this specification when changing planning behavior or diagnosing a
rejected plan. Ordinary review execution follows the
[runtime contract](runtime-contract.md) and the planner CLI.

[The planner](../scripts/review_graph_plan.py) owns routing closure, path
validation, coalescing, epochs, acceptance, resume and completion for all
profiles. Adaptive grouped execution may place a node in a worker or the
coordinator. Isolated execution additionally partitions fresh-worker epochs.

## Contents

- [Routing Inputs](#routing-inputs)
- [Worker Budget And Epochs](#worker-budget-and-epochs)
- [Hard Deadline Contract](#hard-deadline-contract)
- [Node And Validation Identity](#node-and-validation-identity)
- [Scheduling And Discovery](#scheduling-and-discovery)
- [Failure And Resume](#failure-and-resume)
- [Late Validation Expansion](#late-validation-expansion)
- [Completion Gate](#completion-gate)
- [Deterministic Dry Run](#deterministic-dry-run)

## Routing Inputs

`references/schemas/planning-input.schema.json` is the versioned public
input schema. Build it with `scripts/review_graph_bootstrap.py`, which merges the
trusted `capture_scope.py` manifest, binds every validation requirement to the
captured fingerprint triple, and returns aggregate JSON-path diagnostics before
planning. Bootstrap also runs the planner and emits a terminal bundle; the
planner CLI accepts that bundle only to print its embedded plan unchanged. Do
not discover required capture fields by retrying planner failures or feed the
nested `planning_input` back through the documented bootstrap-to-plan sequence.

Load `routing-catalog.json` under one or more approved skill roots. Validate for
every catalog entry:

- a unique catalog ID and nonblank router and rule IDs
- known layer, target kind, and priority
- one existing skill path inside an approved root
- frontmatter `name` equal to the declared skill ID
- existing required static references
- at least one semantic trigger

The [catalog](routing-catalog.json) defines shared glob lists in `path_groups`.
Expand an entry's groups in order, append its `path_patterns` and drop duplicates.
Combine `excluded_path_groups` and `excluded_path_patterns` the same way.
Referencing an undefined or empty group fails planning. In an unrestricted
baseline or release-readiness capture, nonempty `whole_repository_path_patterns`
replace the inclusion patterns. Exclusions still apply to projection matches.

[Direct specialists](../../repo-review/references/check-routing.md#surface-matrix)
supply classifier signals under `review-graph` and feed repository synthesis
without a separate language router. Assess each matching leaf explicitly.

Accept sparse semantic `routing_overrides` from consulted routers. Expand them
deterministically into one routing decision per owned catalog entry before
closure validation. The planner derives router, rule, skill, resolved path,
priority, requirement, and synthesis identity; sparse inputs containing those
catalog-owned fields are rejected. After expansion, reject missing, duplicated,
unknown, unconsulted, or mismatched entries exactly as before.

Each path-matched specialist needs an explicit semantic decision: selected,
exactly reused, evidence-backed `not-applicable`, excluded, or blocked. Missing
decisions fail planning with the unresolved catalog IDs; inspect the captured
contracts and supply decisions before retrying. A file extension is not evidence
that every language specialist applies. Overrides may also add semantic triggers
beyond path matches. Only unmatched, untriggered omissions become
`not-applicable`. Mandatory classifier surfaces, independent review, synthesis,
and package-build safeguards retain their existing requirements.

Whole-repository `baseline`/`release-readiness` scopes also require captured-path
accounting independently of specialist closure. `captured_path_inventory` compares
captured paths with selected/exactly reused leaf `review_surface` ownership; other
node modes and context reads cannot fill that gap. Unassigned paths require
`captured_path_dispositions` or expanded leaf ownership before dispatch. The
[baseline path assessment](baseline-release.md#assess-captured-paths) defines the
dependency, historical/archive, and user-excluded choices and receipt sidecar.
Restricted captures retain their explicit scope; whole-repository accounting does
not turn a branch review into a baseline audit.

Include every captured Rust file in the style candidates, including build
scripts and fixture-only changes. If a driver written in another language
builds Rust, select the Rust router and `rust.style` for the driver explicitly.
Require the [embedded Rust evidence](../../rust-production-review/references/embedded-rust.md)
from the source reader before synthesis.

Reconcile [per-specialist policy exclusions](partial-audits.md#classify-exclusions-before-dispatch)
through `review_scope_exclusions` before dispatch. Preserve a reason and bound
policy source for every excluded path. On unrestricted baseline and
release-readiness captures, check each selected or exactly reused specialist
with `requires_whole_repository_coverage` independently.

- `rust.style` covers every captured `.rs` file, including nested workspace
  modules, build scripts, and fixtures.
- `rust.iter-control` covers captured `.rs` files under `src/`, `tests/`,
  `examples/`, and `benches/` at the root and in nested workspace members.

Only exclusions bound to that specialist reduce its required paths. Other
reviewers can share ownership. A candidate match alone still leaves room for a
reasoned `not-applicable` decision or, for a specialist such as `rust.scientific`,
a review focused on a specific formula or test oracle.

Selected leaves require a concrete scope, evidence, reason, priority, owners,
references, validators, and synthesis dependency. Convert every selected leaf
to a required review commitment. Convert a selected independent target to an
`independent-review` node. Preserve an `exact-evidence-reused` leaf or
independent target as typed non-executable evidence with its exact
requirement-to-evidence mapping; do not create a worker node for it. Selected
synthesis catalog entries must match the declared synthesis skill set exactly.

For exhaustive routing documents, normalize `captured_paths` and every
`review_surface` as portable repository-relative paths. Every selected or
exact-evidence-reused leaf and independent surface must be contained in the
captured path set. Apply the same containment rule to declared additional-node
coverage, which represents repository paths; reject traversal, absolute paths,
normalized duplicates, and out-of-scope coverage before dispatch. Parse every
document Boolean as an exact JSON Boolean and reject strings, numbers, and
nulls rather than coercing their truthiness.

For every selected or exactly reused independent-review path, record a
trusted-capture `captured_path_line_bounds` entry derived from the bytes covered
by the captured source identity. Before planning, independently recapture the
exact repository root, mode, base ref, pathspecs, and source state; reject the
document if any capture identity or declared line bound differs. Use the current
captured side for present files, the captured base side for deleted files, and
the greatest addressable line across the inspected sides when both are relevant;
use zero only for a repository-level or otherwise non-line-bearing path. Reject
missing, duplicate, negative, non-integer, or out-of-scope entries. Carry this
ordered path/bound tuple in the plan digest and independent evidence
expectation; a caller or result artifact cannot supply, substitute, or enlarge
it.

Allowed dispositions are:

- `selected`: applicable required review work, regardless of executor
- `not-applicable`: inspected trigger did not apply
- `exact-evidence-reused`: current graph validator verified an exact report;
  require an evidence ID
- `user-excluded`: outside the user's explicit scope; retain as a limitation
- `budget-deferred`, `capability-blocked`, or `failed`: completion-blocking

Routers do not own budgeting. Treat a router's `budget-deferred` decision as a
blocker and retain the applicable work in the complete graph. Assign worker or
coordinator execution only after routing. Partition into epochs only when
scheduling isolated execution.

## Worker Budget And Epochs

Coverage partitions do not remove specialist requirements. A delta audit retains
the original owned surface in the plan; runtime-bound `audit_delta_reviews`
combines exact reused unit coverage with fresh inspection of affected paths.
See [runtime-contract.md](runtime-contract.md#mutation-handoffs-and-proof) for
partition dependencies, findings provenance, and external staging continuation.
External metadata transitions preserve original source identity and actual
observed captures separately, without creating an agent repair epoch.

Adaptive grouped execution does not require a lifetime worker budget. Schedule
the complete dependency graph and use workers opportunistically without
changing selected coverage.

Exact reused review evidence is not part of the executable graph, consumes no
worker creation, and receives no execution epoch or dependency edge. Its routed
mapping remains a proof prerequisite for synthesis and completion.

Reserve every node suffix encoded by exact reused `review:`, `validation:`, or
`artifact://` identities before allocating new nodes. Reject any remaining
executable/reuse evidence overlap during planning, before materialization.

For isolated execution, use a positive per-root fresh-worker budget, defaulting
to 24, and reserve at least one creation for recovery/finalization. When
authoritative lifetime capacity is known, use its lower ceiling for the current
root. Missing lifetime telemetry selects adaptive grouped execution unless the
user required isolated-only.

For every profile, plan the complete graph before dispatch. A transition plan
may contain selected leaves, required validators, independent review,
syntheses, planned fixes, and revalidations. After any fix runs, that plan and
its source state are historical: persist its fix/revalidation reports in the
invalidation history, recapture, reroute, and create a new final-state plan.
The final plan used to derive `RepositoryReviewProofExpectation` contains only
audit, independent-review, validation, and synthesis nodes plus exact
non-executable reuse. For isolated execution, partition each plan's topological
schedule into epochs satisfying:

```text
nodes in one epoch + recovery/finalization reserve <= effective root budget
```

Do not delete or reclassify applicable nodes to fit. Priority controls order
within dependency constraints, never coverage. A graph with later epochs is
valid to start but remains incomplete until every epoch finishes. Each later
epoch records that a fresh root may be required.

Persist:

- configured/effective budget and reserve
- complete node count and dependency graph
- every epoch and node ID
- current/future root requirements
- routing ledger and requirement-to-node mapping
- validation units and synthesis dependencies

Execution epochs exist only for isolated scheduling (`isolated`,
`isolated-only`, or the isolated portion preceding mixed fallback). Adaptive
grouped execution has no epochs, and routing never assigns one.

## Hard Deadline Contract

Treat every user or runtime time budget as a hard deadline in grouped,
isolated, isolated-only, and mixed execution. Record the monotonic deadline,
per-node elapsed caps, and coordinator, validation, and fix/revalidation
reserves in the plan. Before every worker dispatch or coordinator execution,
use `bounded_node_dispatch_seconds` or an equivalent monotonic calculation to
limit the node to the remaining dispatch window after all reserves.

When no dispatch window remains, start no new node. Preserve and verify every
accepted result, account for every unrun, unaccepted, or invalidated node, and
use the profile's failure or resume behavior. A deadline never permits routing
coverage to be deleted, a required node to be reclassified, or an incomplete
proof to be reported complete. If useful time remains after isolated execution
fails, an isolation preference may use grouped fallback under
[`execution-feasibility.md`](execution-feasibility.md#failure-and-fallback);
isolated-only may not.

## Node And Validation Identity

Optional `pre_review_validation_requirement_ids` selects complete coalesced
validator units in declared order before semantic fanout. The plan retains their
IDs as `pre_review_validation_nodes`; this scheduling barrier is digest-bound
and separate from semantic predecessors. All selected units must pass through
the ordinary evidence gates. See [repair validation](repair-validation.md) for
aggregate coverage, stop-on-failure, and exact final-evidence reuse.

Keep these concepts separate:

- routing catalog candidate
- exhaustive routing decision
- selected review requirement
- coalesced worker node
- validation requirement and coalesced validation unit
- exact evidence-reuse mapping
- synthesis node
- execution epoch

The final proof must map every executable node in the recaptured final-state
`GraphPlan` to one unique accepted evidence ID, including requirement-free
synthesis. Reject a final proof expectation containing `fix` or `revalidation`
nodes: those source-mutating transition reports belong only to separately
verified invalidation history. Also reject missing planned nodes, reused
evidence assigned to an executable node, and evidence identity that differs
from the planned node. Each planned review node retains the planner-derived
skill digest and ordered static-reference path/digest pairs. Each planned
validator retains those provenance identities plus a canonical digest of its
exact coalesced `ValidationUnit`. The bundle gate compares record expectations
and envelopes to these plan-owned values; a caller cannot rebuild both sides
around substituted skill bytes, references, commands, working directories, or
canonical recipes.
Allow accepted non-node review evidence only for the exact reuse IDs declared
by the planner. Preserve each exact requirement-to-evidence mapping unchanged
through the routing assessment, graph plan, proof expectation, and proof, and
verify its complete envelope and artifact before accepting synthesis or
completion.

For each planned or exactly reused independent review, preserve the exact
concrete change target and ordered normalized review-surface paths through the
routing identity, `WorkerNode`, planner-derived evidence identity, dispatch
expectation, and bundle gate. Neither the worker artifact nor a caller-supplied
expectation may substitute a different target or path set.

When the target is the generated comparison for a branch, staged, or worktree
capture, its review surface must include every captured change. An additional
independent node may inspect a narrower explicit target. Its coverage and
evidence belong to that node. The required independent review retains its
own target and coverage.

Coalesce review requirements only when all of these match:

```text
skill ID and resolved absolute path
mode and exact review surface
instruction and static-reference paths
```

Retain every router/rule/requirement/owner and derive every requirement's
synthesis edge independently on the coalesced node.

Coalesce validation only when all of these match:

```text
scope/worktree/repository-state fingerprints
exact commands or canonical recipe
working directories
environment and toolchain
features/configuration and platform
artifact owner
mutation/locking compatibility
expected workspace effects, isolation requirement, and exact isolation root
```

Map every validation requirement to exactly one unit and accepted execution or
verified reuse. A failed validator is evidence for its owning reviewer, not an
automatic review finding.

Require at least one baseline validator in every review scope. The validation
requirement's `baseline: true` identifies the repository check (such as
`just ci`); it does not select baseline review scope or expand captured paths.
A minimal branch template therefore marks its repository check `baseline: true`
while retaining `requested_scope: branch`. Other targeted units may use false.
The bootstrap help and validation-requirement schema expose this distinction.
The [branch starter](bootstrap-starter.md) supplies this contract from explicit
operator choices and demonstrates external artifacts with checkout execution.
Require all applicable language
production syntheses, `repository-independent-review` for concrete change
targets, and `repository-production-review` for final broad reconciliation.

## Scheduling And Discovery

Topologically order nodes, using priority only among ready nodes:

1. `required-routing-synthesis`
2. `correctness-invariants`
3. `required-validation`
4. `supporting-quality`
5. `optional-hygiene`

Every selected applicable leaf is required even when its priority is
`optional-hygiene`.

Before and after every dispatch, verify all three source fingerprints. After an
accepted audit or independent result, validate every routing handoff. A handoff
is closed only when its catalog decision becomes selected, exact-reused, or
explicitly user-excluded. Replan the complete remaining graph and epochs before
dependent synthesis. Reconcile each accepted handoff against the exact routing
ledger: selected, exactly reused, and explicitly user-excluded catalog entries
become `resolved_handoff_ids`; only genuinely new triggers remain in
`unresolved_handoff_ids`. The two disjoint sets together equal the globally
unique handoff IDs in accepted review evidence, and any unresolved ID blocks
completion. Persist the typed handoff-to-catalog mapping and verify it against
the accepted artifact before deriving either classification.

After an authorized fix, persist the S0→S1 fix and revalidation reports,
recapture S1 fingerprints, invalidate affected S0 reports, rerun repository and
affected surface routers, and build a fresh S1 plan without transition nodes.
Add newly applicable skills and rerun affected audit, validation, independent
review, and synthesis. Record stale, transition, and replacement evidence in
invalidation history rather than overwriting history or importing S0→S1 nodes
into the S1 proof.

Use `advance-after-mutation` for this transition. It records the serialized
repair epoch, accepts exactly one new capture, routes newly touched paths, moves
stale old-plan nodes to terminal `awaiting-replan`, and emits replacement
identities with lineage. Old immutable dispatches cannot be scheduled from that
state.

Supply the immediately preceding `previous_capture`, not the initial planning
template's capture. Its fingerprint triple must equal the prior plan state.
`capture_scope.py` records per-path content/type/mode identities for the whole
repository and an index identity. Current repository fingerprints bind those maps
and the capture context together. Compare the maps to derive `changed_paths`, including repeated
edits to already-dirty files, additions, removals, and mode changes. Reject
caller-declared deltas that differ, capture-boundary changes, and HEAD, branch,
or index mutation before publication. Older manifests without these identities
require a fresh pre-repair capture; status strings cannot recover content deltas.

If external staging occurs after the saved repair capture, additionally supply
`post_repair_capture`. Keep `new_capture` as the real pre-staging repair capture.
The runtime verifies the repair delta first, independently recaptures the live
post-staging state, and composes the repair with the existing metadata-only
continuation. It requires complete content/type/mode, scope, HEAD, branch, and
boundary equality between those last two captures. See the conditional
[repair-plus-staging procedure](state-transitions.md#external-staging-during-repair-publication).

`newly_touched_paths` is the new captured inventory minus the previous captured
inventory, never minus node-owned coverage. Invalidate changed-path owners,
expanded or changed review contracts, applicable instruction dependencies, and
their transitive downstream nodes. Validator ownership comes from its captured
paths, not the commands stored in its node coverage. Verified optional `sources`
also contribute inspected nearby-contract dependencies.

For supplied accepted audit `sources`, preserve original artifacts and verify
complete compiler-bound ownership, inspected dependencies, instructions,
skill/reference identities, and unchanged inputs between content-bound v3
captures. Only predecessor-free, complete audits without reuse-blocking caveats
qualify. Typed execution facts and validator context are retained;
scope omissions, unclassified limitations and unresolved uncertainty block reuse.
Unavailable environmental checks block readiness independently; failed checks
retain an owning recheck disposition after source/dependency assessment. See the
[audit context fields](audit-context.md).
Before preserving an audit, reconcile each delegated validation requirement
against the replacement plan. A changed execution identity or missing requirement
keeps the audit executable with `validation-requirements-changed`; the worker
must assess the current validation contract. Unchanged commands can bind through
the verified source-only transition without rewriting the original digest.
Convert their exact routed requirements to non-executable reuse before
materialization; exclude their original IDs from the stale set. Required
validators, independent reviews, and syntheses still execute against the new
capture. Current evidence must pass the unchanged-input checks for reuse; never assert reuse solely because a node was unaffected.

The plan's `audit_reuse_transitions` binds each original evidence ID, source and
target states, artifact digest and persisted source locations, and current
instruction digests. `reuse_source_snapshots` stores the needed origin/target
captures once, shared across transitions. These records participate in the plan
digest and final proof verification. Neither the original envelope nor its raw
artifact is rewritten. Repeated epochs verify prior reuse and retain its origin
only while the inputs still match; a changed dependency returns it to execution.

`next-ready`, `synthesis-bundle` with a plan, and `finalize-proof` discover and
reverify these sources automatically. Synthesis exposes both original and
verified source states. Missing/tampered artifacts or changed instruction/skill
files block consumption and require repair or replanning. The output's `capture`
is the next epoch's previous capture; `lifecycle_input` drives the new graph.

Derive synthesis edges in the planner. Every synthesis waits for required
validation, its routed audits and validators, and its routed exact reuse.
`repository-production-review` also depends on every selected non-repository
synthesis and every exact-reuse mapping. Caller predecessor lists may add but
not omit these dependencies.

## Failure And Resume

Adaptive grouped scheduling reserves one coordinator audit lane alongside known
available worker lanes through `schedule-ready`. Known occupied slots require
no attempted creation, synthetic failure, or wait. Pending reservations consume
lanes separately from journal-bound started work; a completed worker may still
occupy a host slot. Keep all required coverage and immutable dispatch ancestry.

Capacity-only creation races or uncertain capacity permit one unchanged-dispatch
retry after waiting up to 30 seconds for host lifecycle progress. Unexpected
creation errors go directly to profile fallback with their actual diagnostic.
Append `in-flight` only after creation succeeds. Exhausting the bounded retry
follows the profile rules below; never replay accepted reviews or validators to
recover capacity. Isolated-only scheduling and its failure/resume rules remain
unchanged; it has no coordinator lane.

In adaptive grouped execution, a failed worker creation or pre-acceptance worker
result selects coordinator execution for that exact node. Preserve the failed
attempt, do not change routing, and continue independent work.

In isolated execution, stop creating workers after the first creation failure
or exhausted current epoch. An isolation preference may continue the missing
graph adaptively after recording fallback. If no isolated evidence was accepted,
the resulting profile is grouped, not mixed. Only accepted isolated evidence
followed by actual grouped fallback selects mixed. Isolated-only preserves
completed raw reports and emits a manifest containing:

```text
captured fingerprints and verification command
catalog version and exhaustive routing ledger
complete graph and current/future epochs
failed attempt and capacity evidence
accepted nodes and immutable raw-report locations
undispatched/unaccepted nodes with exact skill paths and dependencies
outstanding validation mappings and syntheses
unresolved handoffs and post-fix routing state
```

Before emitting this manifest, require accepted and unaccepted node IDs to be
known, unique, and disjoint. A failed node cannot be accepted and must appear in
both undispatched and unaccepted output.

Never substitute a completed worker for a later node. Coordinator execution is
permitted only after adaptive execution or mixed fallback is declared and must
produce the same accepted evidence envelope. A later root may resume only after
matching all fingerprints and revalidating routing closure. If fingerprints
changed, recapture and replan.

Accept a result after its elapsed cap only when the complete native report
arrived and every ordinary isolation, skill, reference, structure, and
fingerprint check passes.

## Late Validation Expansion

Accepted review `validation_requirements` are proof obligations, not advisory
text. `next-ready` reparses journal-bound artifacts and blocks synthesis for an
unmapped requirement or a command/directory/environment/dependency mismatch.
`finalize-proof` performs the same reconciliation even if every original node
already has accepted evidence. A generic CI pass cannot cover a different
validation identity.

Materialized review dispatches carry each planned unit's complete non-narrative
execution identity and canonical digest. An audit that confirms a planned need
references the dispatched requirement ID and digest instead of reconstructing
commands, directories, or environment. Audit-specific reason and expected
evidence remain provenance only: different narratives can map to the same unit.
Unknown references and conflicting restatements fail compilation; a full
requirement with a genuinely new identity still enters late expansion.

Use `reconcile-validation-requirements` with `--journal`, `--dispatches`,
`--current-capture`, and an input containing `plan` and `source_state` to inspect
requirements and their exact origin/digest. To expand, supply `artifact_store`
and full `validation_requirements` from the planning schema. Keep the discovered
requirement ID, ordered commands, working directory for each command, environment,
and dependency policy; explicitly plan toolchain, platform, expected artifacts,
isolation, and remaining execution fields. Units must be required and source-bound.
An existing requirement ID cannot be repurposed for different commands.
Before expansion, the runtime checks Cargo benchmark target `required-features`,
requires a repository canonical `just` benchmark recipe when one exists, checks
non-isolated working directories against the captured current state, and rejects
post-remediation-only evidence in a review-only source epoch.

Alternatively, record an actual user scope decision in `user_exclusions`, using
the returned `originating_evidence_id`, `requirement_id`, `requirement_digest`,
and a specific `reason`. Do not infer exclusion from unavailable capacity or a
passing unrelated check. Exclusions remain visible in synthesis and final proof.

Wait for quiescent execution with no in-flight work or nodes awaiting replan.
Expansion can retain a [compiled blocked source audit](state-transitions.md#validation-expansion-and-recovery)
only when its evidence verifies, it reports no source or Git mutation, and
both fingerprint observations match the current source state. Recover all
other blocked nodes first. Independent validators may run while the audit
remains in `retained_blocked_node_ids`. Dependent synthesis and final
readiness still wait for the audit.

Expansion coalesces only the new requirements, preserves existing validator units and
accepted non-synthesis artifacts, and adds validators to synthesis dependencies.
It emits an immutable plan revision, dispatch set, and journal with reverified
acceptance events under an external expansion directory. Follow the returned
`lifecycle_input_path`, `dispatches_path`, and `journal_path`; preserve the original
journal and artifacts as lineage. Source fingerprints do not change, no mutation
epoch is fabricated, and accepted CI/audit workers are not redispatched. Previously
accepted synthesis must be refreshed because its evidence inputs changed.

The hashed synthesis `plan_context` includes consulted-router closure, routing
exceptions and exclusions, exact review reuse, requirement-to-node and validation
evidence mappings, late-validation reconciliation, and catalog-handoff closure.
This is a runtime-derived compact projection, not a coordinator-authored ledger.

## Completion Gate

Report `complete` only when:

- every selected applicable requirement completed or has exact verified reuse
- no applicable requirement appears only as a meaningful/budget skip
- every consulted catalog is exhaustive and path-valid
- no budget-deferred, capability-blocked, or failed routing disposition remains
- every late handoff is resolved
- every accepted late validation need has matching required validator evidence
  or an exact explicit user exclusion
- routing was rerun after every surface-changing fix
- every epoch and selected node completed and was accepted
- required documentation/citation coverage completed
- baseline and all required validation completed
- applicable language and repository synthesis completed
- required independent review completed for a concrete change
- accepted reports match the final source fingerprints or have verified
  unchanged-input audit reuse; isolated completion has no isolation failure
- final findings, changes, validation, and lifecycle ledgers reconcile

Bind completion to the exact planner-derived proof expectation and proof, the
complete review and validation records, the typed artifact manifest, and the
trusted verifier payload boundary. The completion gate must invoke the evidence
bundle verifier itself and derive review, validation, synthesis,
independent-review, and exact-reuse coverage only after it succeeds; caller
lists and flags may only confirm the derived values and must fail on any
inconsistency.

`not-applicable`, exact verified reuse, and explicit user exclusion are routing
dispositions, not executed skills. User exclusion may yield complete only for
the explicitly narrowed request and must remain visible in limitations.

## Deterministic Dry Run

Use a portable JSON input with `consulted_routers` plus sparse
`routing_overrides`. The planner derives skill paths from the catalog and
expands the exhaustive ledger. A caller can also supply the complete `routing_decisions` ledger.

Use a repository-owned `just` recipe when one wraps this dry run. Otherwise,
save the [bootstrap bundle](bootstrap-starter.md) and use the original
[review interpreter](python-environment.md) with the retained skills for that
output stem. This example uses `bootstrap.json`.

```sh
bundle="$REVIEW_PROOF/bootstrap.json"
frozen="$REVIEW_PROOF/bootstrap.runtime/skills"
"$REVIEW_PYTHON" -E -s "$frozen/review-graph/scripts/review_graph_plan.py" \
  --input "$bundle" \
  --repository-root "$(jq -er '.planning_input.repository_root' "$bundle")" \
  --catalog "$frozen/review-graph/references/routing-catalog.json" \
  --skill-root "$frozen"
```

The output must show the complete worker graph, resolved skill paths,
requirement mappings, validation units, execution epochs, routing closure, and
continuation requirements. Run the planner tests and surface-routing matrix
before relying on changed routing behavior.
