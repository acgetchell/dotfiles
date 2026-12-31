# Review State Transitions

Load for content repairs, external staging, or late validation/routing changes.
Apply the [bounded lifecycle](bounded-lifecycle.md) before another source-editing
batch or comprehensive restart; transitions retain the run-wide repair count.

## Replace An Invalidated Audit

For incomplete inspection on unchanged source, use
[partial audit continuation](partial-audits.md#continue-published-partial-evidence).
It preserves completed judgments and can reconcile policy-backed archive
exclusions discovered after blocked publication.

If an accepted audit applied the wrong checklist, first finish compiling other
in-flight work, then explicitly invalidate the mistaken node. For the
[isolated helper](python-environment.md#select-the-review-interpreter), use
the run's `REVIEW_PYTHON` and frozen `RUNTIME`. For a wrapper, preserve the
exact generated command prefix, environment and working directory. Substitute
the current run's paths and node ID in both templates.

```sh
"$REVIEW_PYTHON" -E -s "$RUNTIME" journal-append \
  --input <lifecycle.json> --journal <execution.jsonl> \
  --node-id <audit-node> --status invalidated \
  --reason 'Applied the wrong specialist checklist'
```

Create a request from the current lifecycle's `plan`, `source_state`, and any
`external_metadata_transitions`. Add a fresh `artifact_store` under
`$REVIEW_PROOF`, the invalidated `node_id` and a concrete `reason`.

```sh
"$REVIEW_PYTHON" -E -s "$RUNTIME" replace-invalidated-audit \
  --input <replacement-request.json> --journal <execution.jsonl> \
  --dispatches <dispatches.json> --current-capture <capture.json> \
  --output <replacement-result.json>
```

Follow the returned lifecycle, dispatch, journal, and capture paths. The runtime
requires unchanged source, quiescent execution, and one invalidated dependency
closure; unrelated invalidations must be reconciled separately. It preserves the invalidated
journal, payload, and compiled evidence by digest; the original plan cannot admit
more work. The affected dependency closure gets fresh node/evidence identities,
and the audit starts with full owned scope and no inherited judgment. Give the
replacement worker only its execution view and raw inputs, never the invalidated
conclusions. Unaffected accepted audits and validators remain bound to their
original evidence.

One replacement is permitted per specialist requirement set and source state;
another semantic mistake remains blocked. An identical request can recover its
saved result. Replacement leaves content-repair counters, the configured worker
budget, and reserve unchanged. It does not authorize content changes or a comprehensive
restart, and cannot revive a stopped run.

## Validation Expansion And Recovery

For completed software DOI checks needing canonical metadata, use
[software DOI reconciliation](software-doi-reconciliation.md). It adds a focused
validator while retaining the original failed execution; it is not launch recovery.

Accepted late validation requirements block synthesis/proof until exactly planned
or explicitly user-excluded. Run
`reconcile-validation-requirements --input <request.json> --journal <journal>
--dispatches <dispatches.json> --current-capture <capture.json> --output <result.json>`.
Supply `plan` and `source_state` to inspect discoveries. Expand with
`validation_requirements` (planning-schema objects) and `artifact_store`, or
`user_exclusions` bound to returned origin, requirement ID/digest, and reason.
Follow returned lifecycle/journal/dispatch paths. Source state and accepted
audits/CI remain; synthesis inputs refresh. Wait for active workers before expansion.
Details: [planning-contract.md](planning-contract.md#late-validation-expansion).

In an audit payload, give a new command request one `working_directory`.
Use `.` for the checkout root or a canonical nested path, including spaces.
The compiler binds it to the captured checkout before sealing the execution
identity. When expanding the plan, repeat that directory once per command
in `working_directories`. Traversal, aliases and symlinks are unsafe.
When replaying older relative requests, reconciliation uses the run's
repository root for comparison and preserves the sealed request and digest.
If the frozen runtime predates this support, leave that runtime intact and
[replace the affected audit](#replace-an-invalidated-audit) on unchanged source
with the canonical absolute directory in the new submission.

To change a planned disposable build location before launch, follow
[Cargo output relocation](validation-preflight.md#cargo-output-relocation).

A compiled blocked source audit may remain while independent late validators are
added on unchanged source. Its dispatch, blocked status, reason, and sealed
evidence remain intact; `retained_blocked_node_ids` makes that explicit. The
runtime verifies blocked evidence as well as accepted evidence and carries its
discovered obligations. New validators follow their own dependencies; dependent
synthesis and final readiness still wait for the blocked audit. Active work,
source mutation, uncompiled blocks, and other blocked node modes require their
existing continuation/recovery paths. Expansion never promotes a blocker to
success or authorizes source edits. After `begin-repair`, reconcile late
requirements on the unchanged source before repair replanning; keep the returned
lifecycle, journal, and dispatch set together.

For uncertainty about an exact dependency version, reuse the managed toolchain
environment resolved during preflight, including its `CARGO_HOME` and registry
or vendor/source-replacement configuration. Searching only the ambient Cargo
registry establishes a discovery limitation, not absence. Inspect the locked
version there; if fetching or compilation is needed, plan that exact validation
obligation within existing permissions. Retain the original blocked evidence
until affected verification resolves the uncertainty.

When accepted reviewers use the same requirement ID for distinct execution
contracts, give the full additions unique planned IDs, such as
`ubuntu-ci.audit-001` and `ubuntu-ci.audit-002`. Supply
`validation_requirement_bindings`, each with the returned
`originating_evidence_id`, original `requirement_id`, `requirement_digest`, and
its `planned_requirement_id`. Bindings retain the original immutable obligations;
commands, working directories, environment, and dependency policy must still
match exactly. Multiple origins may bind one planned requirement only when its
execution contract satisfies every origin. An ambiguous origin binding is
rejected. Use the returned digests rather than reconstructing or editing evidence.

For infrastructure failures before checks start, run `recover-validation-launch`
with the same four path flags as reconciliation. Supply `plan`, `source_state`,
`artifact_store`, validator `node_id`, `failure_kind` (`cache-access`,
`command-launch`, or `executor-permission`), `checks_started: false`, concrete
`reason` and `remedy`, replacement `environment`, and `permission_change` (`none`
when unchanged). Use observed launch diagnostics to justify the classification;
short elapsed time alone is insufficient. At least the environment or permission
must change. Environment text records the binding; the executor must actually
apply the stated remedy before running commands.
When permissions change, also supply `executor_permissions` (`use_default` or
`require_escalated`) so the replacement dispatch binds the required tool mode.

Keep the original timing manifest and launch files. When the execution tool
denied the launch before the timer ran on unchanged source, include a single
`prelaunch_denial` in the launch recovery request. Supply the validator's
`node_id`, `command_started: false`, the first launch's `receipt_path` and
`launch.digest` as `launch_digest`, and the exact worker limitation as
`diagnostic`. Only the coordinator can provide this evidence. An interrupted
command already started and cannot use launch recovery.

Recovery requires compiled blocked evidence, unchanged source/workspace, and
quiescent execution without active or source-mutated nodes. Unrelated blocked
nodes retain their dispatches, reasons, and available evidence; each eligible
validator can recover separately. Recovery rejects executed passed/failed checks,
planning blockers, and a second recovery of the same node/source. The revised
plan preserves accepted audits and successful validators, snapshots the prior
journal and dispatches, and binds the original failure, metadata, and sealed payload by
digest. Synthesis exposes this history through `validation_recoveries`.
Late validation expansion works after the replacement validator finishes.
Follow `continuation_path`: it names the lifecycle, journal, dispatches, current
capture, and next-ready output directory together. Never mix old and new paths.
Keep historical artifacts available; altered or missing evidence blocks reuse.
History and continuation files publish atomically, with the continuation
manifest last. An interrupted publication can retry the identical request
without leaving partial final files or overwriting existing evidence.

For an executor permission denial or the bound macOS Taplo sandbox panic
**after checks start**, use the separate
`recover-validation-execution` operation with the same CLI file arguments.
Its [input example](runtime-operation-examples-v1.json#/recover-validation-execution)
requires `checks_started: true`, `failure_kind: executor-permission`, a concrete
causal `reason`, `remedy`, replacement `environment`, non-`none` `permission_change`,
and `executor_permissions` (`use_default` or `require_escalated`) different from
the failed executor's mode. The replacement unit must retain that mode change
when the plan is restored. Changing the environment description alone cannot
qualify. Plan the [private caches and bound log](validation-preflight.md#general-planning-example)
before launching an ordinary validator. Explain why
the failure comes from the execution environment; an ordinary assertion failure,
short run, or desire to rerun is insufficient. Permission text never grants
approval; use the actual execution tool's permission mechanism.

This bounded path accepts a **single failed command**, including an aggregate
such as `just ci` whose internal tests passed before socket binding failed.
It requires accepted failed owner evidence, unchanged source captures, and
quiescent execution. Multi-command units are ineligible: the runtime does not
splice ledgers or replay separately passed commands. Other successful units
remain accepted and retain their dispatches. The pre-launch and execution
paths share one recovery allowance per node/source; another failed attempt
remains failed evidence and cannot trigger an automatic retry loop.

`failure_evidence` supplies the original `before_capture`, `after_capture`,
`workspace_before`, and `workspace_after` file paths and an exact `diagnostic`
present in the immutable execution evidence. For a DOI plan, omit `log_path`.
The compiler binds the failure diagnostic and permission error number to the
timing receipt. Recovery retains those original bytes as `failure.jsonl`.

For ordinary validators, supply the declared `log_path` and the verbatim
diagnostic from that log. The
[macOS Taplo panic](../../review-validator/references/macos-taplo-sandbox.md)
also requires the failed unit's bound macOS/Darwin platform, Taplo toolchain,
`workspace-write` environment, and default executor permissions. Its full panic
excerpt must appear on one line in execution evidence; only this signature
allows whitespace normalization against the multiline log. Generic panic text
or an unbound diagnostic cannot establish executor failure.
The log must be a recorded `kind: log` file artifact
with a content digest; directory-only or missing logs cannot prove this recovery.
The runtime verifies log bytes, snapshot node/source bindings, artifact identities,
and the compiled workspace audit. Approved cache/output changes are permitted;
unexpected source changes are not. Existing compiled artifacts can use their
original snapshots without republishing a payload.

Recovery archives the log bytes, both captures, both workspace snapshots,
original plan, journal, and dispatches, and binds the failed report, metadata,
and sealed payload by digest. Reusable output paths may subsequently change;
the archived failure log remains immutable. The new attempt has distinct
runtime-owned evidence and artifact IDs and a changed executor identity. It
retains the logical validation node and requirements, so the early gate remains
pending until the replacement passes. Final partial proofs and synthesis retain
the original failure under `validation_recoveries`; a successful replacement
satisfies the active requirement without erasing that history. Follow the
returned continuation paths together. Never alter source or Git metadata to
unlock a retry, and never delete failure evidence to manufacture a clean result.

### Authorized retry after a tool probe timeout

When a started aggregate such as `just ci` fails during tool startup, keep
the failed result. A focused pass can help diagnose the failure. Only the
complete original command can satisfy the gate.

Use `recover-validation-execution` with the same CLI files and
[request fields](runtime-operation-examples-v1.json#/recover-validation-execution)
as above. Ask the user to authorize **one full retry** for the identified
failure and remedy. Record that decision only after approval.

- Set `checks_started` and `retry_authorized` to `true` and
  `failure_kind` to `tool-probe-timeout`. The authorization field records
  the user's decision. It grants no execution permissions.
- Set `permission_change` to `none` and keep the existing `executor_permissions`.
  Use `reduce-host-contention` as the remedy once competing work has stopped.
  The timer inherits its environment and cannot apply a probe deadline override
  from the request. Describe the specific change in `environment` and its rationale
  in `reason`. Preserve the command, directory, toolchain, target and source.
- Supply the original `failure_evidence` files. Copy the complete version
  probe diagnostic from the approved log and execution evidence, including
  its positive deadline. For example, the locked Semgrep check can report
  `command timed out after 30 seconds: /path/to/semgrep --disable-version-check --version`.
  A plain `--version` probe must name a tool in the planned toolchain.
  Supply a standalone diagnostic or the single pytest failure from the
  Semgrep fixture CLI exit check with its captured diagnostic and summary.
  A test deadline, scanner timeout, unrelated assertion, mixed failures or
  unverified claim cannot open this path.

The failed unit must be accepted, all workers must be idle, and the current
workspace must still match the post-execution snapshot. Scheduling and
journal admission recheck the source and workspace. The before observation
and compiler also check that the retry starts with the reserved workspace.
Once the history and
child inputs are durable, the continuation manifest in the shared run-control
directory binds the failed attempt and its history across journal copies.
Use the returned `continuation_path`.
Reuse the identical request after an interrupted publication. If the live log
rotated, follow the reported path to inspect the existing continuation and
its preserved evidence. Changed inputs cannot authorize a new retry. Never
fork the old journal. Other successful validators stay accepted.
Follow the returned continuation. Only a passing replacement opens the early
gate. A second failure stays blocked and exhausts the shared recovery allowance.
Read `execution_recovery` on the validation row in `report-delivery` for both
statuses and evidence IDs.

### Continuing review after validation

Run `reconcile-handoffs` before expansion. Selected, exactly reused, or user-excluded
catalog entries resolve handoffs; only `new_routing_triggers` expand routing.
Final proof classification uses typed catalog mappings reparsed from accepted
evidence, never caller-provided resolved IDs.

After authorized repairs, apply the repository formatter where it is part of
the fix before final capture. Plan [early checks](repair-validation.md) in the
replacement template, then run `advance-after-mutation` with the immediately
preceding `previous_capture`, `new_capture`, and their exact `changed_paths`
content delta. Invalidation follows owners and downstream dependencies. Supply
accepted `sources` for verified unchanged-input audit reuse; validators,
independent reviews, syntheses, and unproven audits rerun. Follow returned
`lifecycle_input_path`, `dispatches_path`, `journal_path`, and `capture_path`;
old artifacts remain unchanged. `preserved_evidence` contains only proven reuse.
For grouped or mixed execution, use the repair receipt's
[`schedule_input_path` and fresh capacity](grouped-scheduling.md) for the next
`schedule-ready` call. Keep the lifecycle input unchanged for journal and compiler use.
For a verified reused audit, its original planned validation digest can bind to
the replacement validator when its obligation is unchanged apart from source
state, scheduling policy, or a proved relocation of external stdout logs.
Reconciliation reports this runtime-derived
`reuse_binding` without rewriting the audit or reusing old validation success.
Reuse also checks semantic Git dependencies across intervening staging. A later
content repair cannot revive an audit invalidated by that staging, even when its
owned files stayed unchanged. This check applies to whole audits, coverage units,
and replay of their immutable evidence. A fresh audit on the latest metadata
state can be reused when its complete input proof still holds.
Changed commands, directories, environment, toolchain, features, platform,
artifacts, or mutation contracts prevent whole-audit reuse. The narrow log
exception requires the original digest-bound execution sidecar, declared
`kind: log` artifacts outside the repository, and terminal stdout redirection
with optional `2>&1`. Paths used as command inputs, report artifacts, workspace
effects, undeclared outputs, and other shell changes retain exact identity.
The replacement validator always executes against the new source and its exact
command/output contract; original logs and failed executions remain immutable.
Compact reconciliation receipts expose the changed identity fields. Normally
semantic contract changes also
prevent coverage-partition reuse. The
transition schedules the affected audit with `validation-requirements-changed`
and names the conflicting or missing requirement before fanout. The worker
reassesses the current validation requirement; original evidence and execution
digests remain immutable. Eligible coverage-partition reuse still requires
the worker to reconcile every original validation need in its new payload.
Metadata reconciliation itself does not run validation; the replacement graph
retains its required gates.

A commandless requirement with a planning blocker may instead enter
`validation_reassessment` when its exact `canonical_recipe` becomes the sole
command in the explicit repository directory. Environment, platform, toolchain,
features, isolation and mutation contracts must remain identical; other changes
still require full source review. This is a new review obligation, not an
execution-equivalence claim. Only independently proved unchanged source units
are candidates for reuse; changed files and affected dependencies require fresh
inspection. The dispatch preserves both execution identities and their digests,
old blockers, findings, and routing handoffs.

The fresh specialist must submit `validation_reassessments` with both supplied
digests, a contract assessment, native limitations, and a handoff assessment.
`source-independent` retains the proved source judgments; `reinspect` requires
all owned paths to be inspected again; `uncertain` blocks acceptance. Missing or
stale reassessment is rejected at publication, compilation, and evidence replay.
The resulting sealed audit binds the new validation requirement without changing
old payloads. It does not reuse a validation pass or satisfy a native CI gate.

Repair comparisons retain their original immutable base. When enumerating the
captured paths would exceed the comparison identifier limit, the replacement
dispatch uses a bounded root diff (`git diff <immutable-base> -- .`). Its separately
bound `owned_paths` still contain the complete scope: inspect untracked paths
directly, since Git diff omits them.

For a baseline repair whose full comparison is against the captured HEAD, the
planner derives independent-review ownership from captured raw file identities
against that immutable commit. Changed files, untracked files, and deletions
remain mandatory; unchanged context belongs in `nearby_contract_owners`.
Baseline specialist audits keep their full scope. Other comparison forms retain
their declared boundary rather than guessing a smaller change set. Explicit
routing cannot omit any derived changed path, and stale captures still reject.

For an existing frozen run whose advance failed on this representation limit,
keep its frozen resources, accepted evidence, captures, and open repair request.
Run the updated `review_graph_runtime.py advance-after-mutation` with the retained
Python runner and that request, supplying `routing_catalog_path` from the original
frozen runtime. Use a new output artifact directory if the failed attempt left
partial files. The updated runtime retains the original plan's skill locations
and verifies its run control and evidence; it consumes the already requested repair
epoch once and does not restart the comprehensive review. Follow only the returned
continuation paths. Never patch the old frozen resources or signed plan.

Execution views bind the instruction text at materialization. Continuation verifies
the frozen runtime and checks the complete view against the saved input, including
its commands, scope, payload schema and instructions. Rematerialize dispatches
that lack this binding. Keep the original runtime and Python runner available
for compilation and source-preserving continuation.

Per-node `reuse_decisions` explain disposition and reason code, distinguishing
`coverage-limitations`, `unclassified-limitations`, `unresolved-uncertainty`,
and `validation-evidence-limits`. Typed execution facts and delegated validation
context remain visible without blocking otherwise proven reuse. Untyped caveats
prevent reuse, never inferred informational exemptions. See the
[audit context fields](audit-context.md).

For broad audits, optionally partition `owned_paths` into `coverage_units`.
Choose language/activity and affected-contract boundaries using the conditional
[partitioning guidance](coverage-partitioning.md), including its evaluation of
broad documentation dependencies and section-level proofs.
Each unit declares a local `unit_id`, `owned_paths`, concrete `dependency_paths`,
`dependency_uncertainty` (empty only when dependencies are understood), and
one-based `finding_indices`. Partition every owned path and finding exactly
once; account for every nearby dependency. Shared manifests belong in each
unit's dependencies when their contract affects its judgments. Do not infer
independence just because implementation bytes are unchanged.

`advance-after-mutation` reports `coverage_reuse_decisions` with reason codes for
each unit, including uncertain dependencies and failed input proofs. Proven
partition decisions also report `input_changes` for changed owned and dependency
paths, including type/mode changes and missing files. These explanations do not
change the compiler-bound proof or make empty change lists a reuse exemption. Ineligible
audits also report the applicable category; an audit without a partition reports
`no-coverage-partition` with an empty unit list.
Its plan-bound `coverage_reuse` dispatch is a verified execution view: unit paths,
dependencies, reused/recheck dispositions, original findings attributed to
`evidence_id`, typed audit/Git context, and validation/handoff obligations.
`proof_reference` names a read-only full proof artifact by absolute path and
SHA-256 digest. It retains both complete captures, original artifact references,
instruction identities, and metadata transitions outside ordinary worker context.
Read that artifact only when the full proof is needed. Inspect only units marked `recheck`;
`files_inspected` records those actual reads. The compiler combines this with
proved reused coverage, carries original finding provenance forward, and keeps
historical rechecked findings visible. Reconcile original validation needs and
handoffs in the new payload. Validators still run for the new source. Omitted
partitions, uncertain dependencies, changed instructions, or changed routing
require fresh inspection. Audits without declared partitions use whole-audit coverage. A completed delta audit may become a later origin only through
replay of its full compiler-bound inheritance chain. Its fresh reads stay distinct
from inherited paths; the runtime preserves proved units and conservatively groups
the rechecked surface, retaining findings and validation/handoff obligations.

Metadata at `expectation.coverage_reuse` and the normalized record retain the same
execution view and proof reference. Native Markdown binds that view by canonical
digest and reused/rechecked unit counts. Publication preflight, compilation, and
evidence verification reload the full proof without following file symlinks,
check its digest and exact execution projection, and replay source, dependency,
instruction, and finding provenance checks. Missing or altered proofs block
acceptance even after a report has been compiled. The full proof also remains
plan-bound; keep it with the other immutable artifacts. Original typed context
remains attributed to its evidence ID
in `inherited_audit_context`. Coverage reuse requires the external proof and compiler preflight.
The coverage proof also retains `original_git_context`, verified against the
original immutable artifact. Git dependencies and unclassified commands apply
to every reused unit because the payload has no unit-specific Git attribution.
Metadata decisions check reused reads and dependencies separately and attribute
their reasons to the original evidence ID. Fresh reads of a rechecked unit
cannot refresh a Git-sensitive judgment in a reused unit.
When staging invalidates inherited coverage, the continuation drops that reuse
context and dispatches the node's full owned surface for a fresh review. This
also applies to in-flight partial audits before their payload is available.
For invalidated whole-audit reuse, the continuation restores the original routed
requirements as executable audit work and reconnects synthesis dependencies.
Its decision records the replaced evidence IDs; the new audit receives a fresh
identity, and original artifacts remain available as history.

If an older runtime published a worker payload but failed compilation because
the generated coverage proof exceeded a native section limit, retry
`compile-node` using the updated runtime and the same saved lifecycle,
dispatches, journal, before/after captures, and payload bytes. Use a saved publication
contract only when it satisfies the current schema. Do not edit the dispatch, republish the payload,
or advance the repair epoch for this retry. Accepted original evidence stays
unchanged; an interrupted compilation can retry the same operation paths.

Synthesis bundles expose `plan_context.validation_environments` by validator
node ID. Copy its executor `platform` into validation reconciliation; use its
digest-bound `environment` and `features`, together with execution evidence and
limitations, to distinguish native runs, emulation, and unexecuted target cells.

## External Staging During Repair Publication

When a real saved repair capture S2 is followed by external staging S3 before
`advance-after-mutation`, pass all three captures in that operation:

- `previous_capture`: accepted S1, with any existing metadata continuation.
- `new_capture`: saved S2 immediately after the content repair, before staging.
- `post_repair_capture`: fresh S3 after external staging.

Keep `changed_paths` equal to the S1→S2 content delta. The runtime verifies
S1→S2 without index/HEAD/boundary changes, verifies S2→S3 as index-only, and
independently recaptures S3 before publishing. It retains S2 as the repair plan's
source identity, then composes the normal metadata continuation to S3. No capture
is synthesized and no Git state is changed. Without a saved S2, use the
[interleaved continuation](#interleaved-repairs-and-staging) below.

Follow the returned top-level continuation paths together. `capture` and
`capture_path` identify S3; `new_source_state` remains the S2 plan identity and
`current_source_state` identifies S3. The lifecycle retains the verified S2→S3
metadata transition. `repair_transition_path` retains the intermediate repair,
both S1/S2 captures, and supplied historical evidence references, including
failures. Original logs, journals, and sealed evidence remain unchanged.
Final `reuse_decisions`, `reused_evidence_ids`, and `node_decisions` account for
staging: source-only judgments can survive, while Git-sensitive judgments and
required validation are scheduled against S3. A content, mode, instruction,
HEAD, branch, boundary, or live-state mismatch rejects the composition.

## Interleaved Repairs And Staging

When the maintainer stages files throughout an authorized repair batch and no
final post-repair/pre-staging capture exists, use `advance-after-mutation` with
the actual `previous_capture` and current `new_capture`. Keep the original plan,
run control, repair epoch, authorization, journal, dispatches, and accepted
sources, including failed checks. Supply the exact content delta in
`changed_paths` and add:

```json
{
  "interleaved_staging": {
    "repair_attribution": "All changed_paths are agent edits within the already authorized repair batch.",
    "staging_attribution": "The maintainer confirmed staging files while reviewing these repairs."
  }
}
```

Use actual session evidence for those attributions. Unknown or unrelated source
edits cannot be labeled agent repairs. Omit `post_repair_capture`; never create
an intermediate capture by substituting index fields. This bounded adapter
requires unchanged HEAD, branch, base, capture mode, selected paths, file types,
modes, and runtime skills. Inspect `protected_inputs` from `begin-repair`
before editing. It lists each path, its consumers, and the interleaved policy.
For an authorized scoped Markdown instruction marked `verify-and-rebind`,
keep the original dispatches and journal and preserve the same instruction
bindings in the new template. The runtime checks the saved corpus against the
first capture and the new text against the second. `rebound_instructions`
lists the consumers that require fresh judgments. Static references, AGENTS.md,
and unverified bindings stop the transition.

Staged scopes and scope expansion require separate
reconciliation. On rejection, retain the evidence and report partial delivery
with the unsupported delta; do not restart comprehensive review for bookkeeping.

The runtime verifies the real content and index deltas separately, closes the
existing repair epoch once, and plans directly against the current capture.
Complete unchanged audit inputs may be reused; changed contracts, semantic Git
dependencies, uncertain inputs, independent review, and validation require
current evidence. It verifies live source before publication and preserves the
actual index. `repair_transition_path` retains both actual captures, the old
plan, execution history and original evidence references, including failures.
Earlier ordinary repairs compose through their saved endpoint proof; unchanged
audits do not restart solely because staging happened in a later repair epoch.

Follow the compact receipt's typed `next_action` (`continue-review`, operation
`next-ready`) with its argument-vector `command`. `proof_limitations` explicitly records
`missing-intermediate-capture`: endpoint proof cannot establish intermediate
source/index contents or the order of edits and staging. Final verification is
still required. The lifecycle retains the affected repair epochs, and both
`report-delivery` and `finalize-proof` emit this limitation after later
continuations. Routine delivery remains uncertified; include the limitation
in its explanation even when final checks pass.

## External Staging Without A Content Repair

For external branch creation or staging with unchanged reviewed content, use
`resume-after-external-metadata --input <request.json> --output <result.json>`.
Supply the existing `plan`, `source_state`, `dispatches_path`, `journal_path`,
immediately preceding `previous_capture`, fresh `new_capture`, and a new
external `artifact_store`. Include existing `external_metadata_transitions`
from the lifecycle input when resuming again. The runtime proves captured scope,
complete path identities (including types/modes), applicable instructions, HEAD,
and comparison base unchanged. Only branch name and index metadata may differ;
changes to staged scope or source require replanning. No Git command changes the index and no repair epoch is
consumed.

### Staging At The End Of A Timed Validation

Leave the validator in flight. Only a framework after capture with a receipt
and a non-staged scope retries an index race once. Staged-only and custom
captures have no automatic retry. Wait for a stable index and repeat only
the failed observation. Keep successful captures at their original paths.
Run the bound after workspace command even when staging changed the index.
It records the actual observed state and archives declared logs. A
`reconcile-transition` action tells the worker to finish publishing the exact
payload and hand both observations to the coordinator.
If both captures match the dispatch and the original index has since been
restored, use ordinary compilation with the sealed observations. Ordinary
compilation rechecks the live source against the full capture under the journal
lock before and after appending the result, even without a staging signal.
An index change can be reversed before the after observation. Require proof
of the paths each input-selection command consumed even if neither capture
indicates staging. Keep the archived logs and revalidate if the selection
is missing or differs from the captures. If the workspace signaled staging,
require revalidation for unknown or other Git dependencies, including index
reads declared by a repository contract. Restoring the index cannot prove
which staged bytes a command read.

For a staged-only review the index is itself the target. If it changes, keep
the execution evidence and follow `recapture-source`. Recapture the staged
scope and replan before validating again. Metadata recovery cannot carry a
result across that change.

Keep the companion `.sha256` file with each workspace snapshot. Recovery checks
the original bytes before accepting report or log identities. Log directories
retain full file contents even below build and cache directories. The ordinary
compiler binds the same archives so later staging can use them after rotation.
It checks the index around journal publication and rolls back on observed drift.

Older snapshots may bind only directory metadata for build trees inside logs
or normalize the spelling of a symlink target.
When that identity still matches, the archive retains the original digest
and records the current full tree as `observed_digest`. Treat
`original_content: unproven` as a requirement to revalidate. The archive
preserves what was available before the rerun and cannot prove earlier bytes.

Use `resume-after-external-metadata` with the original lifecycle and journal.
Supply the dispatched before capture as `previous_capture` and a fresh stable
capture as `new_capture`. The latter can differ from the worker's after
capture if staging continued. The runtime checks the original receipts, timed
launches, exact elapsed seconds, workspace snapshots and source identities.
Each validation capture has a dispatched destination and a durable receipt.
Its sealed workspace snapshot includes the digest of that same capture.
A completed DOI observation survives staging when its exact source inputs,
execution policy and report remain applicable. The compiler determines lookup
completeness from the report. When a recheck needs changed inputs or a fresh
destination, retain the entire prior run, including its journal and report.
A continuation cannot change the inputs or destination of a sealed requirement.
For an authorized replan, use the general `review_graph_bootstrap.py --input`
workflow with the current capture, the original `doi_check` requirement and
a fresh external `isolation_root` and artifact store. The planner binds the new
source bytes and allocates a new report. Respect the existing
[repair budget and restart rules](bounded-lifecycle.md).
For staged reviews, both Markdown and CFF must match the retained index.
An interrupted lookup leaves the report slot empty. Preserve its timing
receipt and use fresh dispatch paths for any authorized retry.
If the report was published but its terminal receipt could not be written,
preserve both files. A diagnostic on stderr cannot complete the receipt.
Use the authorized bootstrap replan above for a new report and receipt.
Never replay the occupied launch or edit the original evidence.

If the branch name changed between the two observations, retain the complete
timed attempt as history and revalidate on the new branch. The HEAD, base,
scope, source bytes and modes must still match. Keep special files such as
named pipes outside declared validation logs so the snapshots can be archived.

Read `validation_recovery` in the receipt. A `continue-review` action can
release a routine early gate as `historical-source-pass` when the declared
checks depend only on unchanged source or verified unchanged input selection.
Without a reviewed contract, formal reuse and current readiness remain
unproven. Audits can still request additional validation through
`reconcile-validation-requirements`. For formal proof of the original gate,
set `require_current_validation` to true in the parent metadata request.
Choose this before continuing routine work. If the scheduling-only result
was already published, keep it as history and replay the original request
with that option and a fresh external artifact store. Use the resulting
continuation alone. A `revalidate` action keeps the gate closed. Prepare
timing for the replacement dispatch before calling `next-ready`. Retain
`validation_log_archives` before reusing any log path.
Scheduling and worker admission recheck preserved early gates. If an output
changes, retain the original evidence and resume from the parent with a fresh
artifact store to obtain the replacement dispatch.
If launch was blocked before any command started, preserve the blocker and
follow `recover-validation-launch` with an explicit remedy. Keep the timer
receipt proving the shell failed to start. A missing receipt alone proves
nothing. If the executor denied the first launch before the timer ran, the
coordinator can supply `prelaunch_denials` on a staging request. Omit this
field for a Git-context change. For each
independently observed denial, include `node_id`, `command_started: false`,
the first launch's `receipt_path` and `launch.digest` as `launch_digest`, and
the exact executor `diagnostic` recorded in the worker's limitations. A denial
before the timer starts creates no receipt. Retain the attempt and keep
recovery blocked until the coordinator can supply the missing denial evidence.
If the timer ran, recover its original receipt before proceeding.
If earlier commands completed,
report that exact prefix as blocked and retain its receipts for revalidation.
No action reruns the command automatically. The original journal remains
unchanged. If publication of the continuation receipt was interrupted, repeat
the same request before advancing the child journal. Use the evidence paths
in the recovery receipt. An interrupted ordinary compile can leave its own
report and metadata in place, separate from the recovered pair.

### Continuing After Metadata Changes

Use the full returned lifecycle input, including `external_metadata_transitions`,
for `reconcile-validation-requirements`, `fallback-to-coordinator`,
`recover-validation-launch`, and `recover-validation-execution`. Supply the latest
observed capture through `--current-capture`; keep `source_state` at its original
logical identity. These operations verify and preserve the chain in their
continuations and recovery history. Validation and failure evidence must bind to
the latest observed state; execution recovery also requires before/after capture
and workspace snapshots from that state. This applies equally after an ordinary
metadata resume and a composed repair followed by staging.

Follow the returned continuation paths. The review's original `source_state`
remains its identity; actual before/after fingerprints and both snapshots are
retained in `external_metadata_transitions`. Declare semantic `git_dependencies`
in audit payloads with `kind`, `reason`, and the exact `commands_executed` string
in `command` when applicable:

- `source-discovery`: a plain local `git diff` used to locate source reads.
  Judgments must come from `files_inspected` and `nearby_contract_owners`,
  independent of what was staged. This requires a matching command; supported
  forms include `git --no-pager diff`, display flags, `--cached`/`--staged`,
  optional `HEAD`, and repository-relative paths after `--`. Shell compounds,
  other revisions/repositories, external diff tools, and unknown options cannot
  claim this exemption.
- `index`, `head`, `history`: judgments about staged content, commit metadata,
  or release history. These conservatively require current-state review.
  A dependency without a command still records a semantic judgment.

For example, a worker that uses a diff for orientation and then reads the source
can include:

```json
{
  "commands_executed": ["git --no-pager diff -- src/lib.rs", "cat src/lib.rs"],
  "git_dependencies": [{
    "kind": "source-discovery",
    "command": "git --no-pager diff -- src/lib.rs",
    "reason": "Located changes; judgments use the inspected worktree file."
  }]
}
```

The compiler binds these declarations to the immutable payload and rejects
missing ledger commands or unsupported discovery forms. Undeclared commands
retain conservative classification. Use `git_dependencies` for any judgment that depends on staging.

Accepted source-only audits survive when all recorded reads have unchanged
captured identities. Reads outside the captured repository require rechecking.
Captures bind `repository_symlink_paths`, including paths with symlinked parent
directories. A link identity proves its target text, not the bytes read through
it, so symlinked reads conservatively require rechecking. The v4 capture format
uses native Git blob IDs with modes for regular files and symlink targets and
derives a Git tree ID for the current source. Dirty/unavailable submodules retain
their separate content identities. Capturing neither writes Git objects nor
changes the index. Metadata envelopes retain their own checksums. Older captures
require recapture with the new runtime; frozen runs retain their original format.
The same restriction applies when reusing audit coverage across content repairs.
The runtime reconciles discovery against the combined HEAD-to-worktree content
identity, which is independent of the staged/unstaged split, retaining the
original commands and both captures. It neither reruns the old diff nor claims
its output is unchanged. In-flight audit dispatches survive provisionally; the
compiler checks their actual payload dependencies and reads before accepting
historical or transition-spanning captures. Unproven reads or semantic Git
dependencies require review entirely on the latest state.

`node_decisions` explains every preservation/recheck with exact dependency,
command, or path reasons and discovery reconciliation. The compact receipt
reports `node_counts` and `recheck_reason_counts`; its output artifact contains
the full decisions. Completed independent reviews and passed source-only
validators can retain their original evidence. Validation uses the standard
compiler-bound `ValidationPayload`, native ledger export and metadata, parsed
into immutable typed records before publication or consumption. Explicit
`git_dependencies: []` covers the entire invoked command; missing declarations,
changed artifacts or input selection, symlink traversal and semantic Git
dependencies require rechecking. Syntheses refresh their consumed bundles.
Restarting affected nodes does not invalidate
unrelated source audit leaves. Scheduling, workspace snapshots, and final proof
accept only the latest verified capture. Never rewrite fingerprints or undo staging.

## Authorized Commit And Native CI Handoff

Ordinary reviews need no commit step. When the user explicitly authorizes
committing the reviewed source, follow the
[managed lease sequence](managed-storage.md#before-an-authorized-commit)
before HEAD changes. To continue a managed run across the commit, keep the
lease, capture immediately before and after, then run
`resume-after-authorized-commit --input <request.json> --output <result.json>`.
Use a fresh `artifact_store` under `$REVIEW_PROOF` and pass the returned
`lifecycle_input_path` to the store with `--handoff` on the first pause or finish.
If HEAD moves beyond that verified child while a resumed lease is held,
[pause the run](managed-storage.md#pause-resume-and-close) without another
handoff after all users stop. Preserve the proof and start a fresh review
for the later commit.

A review/fix request does not authorize branch creation, commits, push, or PR
publication. Existing explicit authorization for the same operation and scope
remains valid across turns; record it without asking again. The runtime observes
Git and never changes it or publishes anything.

Supply the existing lifecycle `plan`, logical `source_state`, any
`external_metadata_transitions`, `dispatches_path`, `journal_path`, both real
captures (`previous_capture`, `new_capture`), and a new external `artifact_store`.
Execution must be quiescent. The post-commit repository must be clean, on a named
branch, and exactly one commit beyond the captured HEAD. Baseline, worktree, and
branch/PR captures are supported; staged comparisons, merges, and rebases require
replanning. The complete path map, file modes, repository boundary, instructions,
skills, and references must remain proved. The runtime independently recaptures
the repository and compares the committed tree against the captured bytes, so
clean status alone cannot hide an index flag or content-filter mismatch.
Submodule trees and changed path inventories require replanning. Symlink text
is bound, but reads through symlinks still require fresh inspection.

The request's `authorization` records `operation: branch-commit`,
`repository_root`, destination `branch`, the immediately preceding capture's
`source_state`, and the actual user's `user_authorization` text. This records
authorization; it does not create permission to execute Git mutations.

Reconciliation is explicit and defaults to rechecking uncertain evidence:

- Source-only audits retain their immutable evidence when their recorded reads
  and dependencies remain proved. Semantic `head`, `history`, or `index`
  dependencies and unclassified commands require current-state review.
  In branch scope, a plain `git diff <captured-merge-base-SHA> -- <paths>`
  declared as `head` can retain evidence when that immutable base, scope, and
  complete path identities remain unchanged. Moving refs remain uncertain.
- To retain an independent review, provide an `independent_reviews` entry keyed
  by node ID with its original `change_target`, immutable `comparison_commit`
  (the original merge base when supplied, otherwise the captured pre-commit
  HEAD), and `reason`. Supported comparison targets are
  plain local worktree diffs naming `HEAD` or its explicit SHA; branch scope
  requires the fixed merge base SHA with an unchanged captured path scope.
  Staged comparisons and unresolved moving refs require a fresh review. The
  original target remains attributed to its original evidence.
  Fresh independent reviews use the original merge base SHA for branch scope
  and baselines with a delivery comparison. Other baselines and worktree
  scopes use the captured pre-commit SHA. They must not compare
  against the new `HEAD` and silently inspect an empty diff. An unprovable
  comparison target requires replanning.
- Local validation reuse is derived from verified version 4 records and the
  captured repository-owned `review-validation-contracts.json`. Exact commands,
  directories, environment, selected input membership and output identities must
  match. Deterministic source failures remain failed; transient or incomplete
  outcomes follow bounded recovery. Workers may add dependencies but cannot
  weaken a contract. Unmatched commands remain conservative. The handwritten
  `local_validation` request declaration is retired.
- For an externally performed commit/rebase preserving the complete tree,
  scope and comparison boundary, `resume-after-external-metadata` accepts
  `git_context_authorization`. It records existing user authorization and never
  mutates Git. This graph transition cannot satisfy the managed store's
  commit handoff. A changed review scope/base requires replanning. The
  validation applicability API can still assess original evidence separately.

`native_ci` must map pending/blocked native validator node IDs to replacement
`commands` and required `checks` (`name`, `target`). Every replacement command
must name the new exact commit SHA. Keep the same platform, environment,
toolchain, workspace contract, and requirement ownership; a changed execution
environment needs its supported reconciliation or a fresh plan. The handoff
reconciles retained audits' original planned native-validation digest with this
specific replacement and explains the supersession. Old blocked evidence and
its journal remain available as history.

The native validator runs/queries the declared checks and records a `native_ci`
array in its payload. Each result supplies `name`, `target`, `head_sha`,
`conclusion`, and its HTTPS run `url`, alongside the normal command ledger.
Passing requires exactly the named targets, each with the new SHA and
`conclusion: success`; skipped, missing, duplicate, differently named targets
and old-commit results cannot satisfy it. Inspect the actual native execution;
do not infer native results from local success or substitute emulation.

Follow the returned lifecycle, dispatches, capture, and journal paths together.
The logical reviewed source identity remains unchanged; the full metadata chain
records both actual identities. Immutable history retains both raw captures,
the original plan, journal, dispatches, evidence, sealed payloads, and declarations.
Node decisions explain preservation/rechecking. Synthesis and final proof replay
the transition and exact-commit native evidence and reject changed history.
The index-only staging operation keeps its existing contract; use the immediately
preceding real capture and retain its chain when composing the two operations.
Never synthesize a bridging capture, edit sealed artifacts, or undo a commit to
make historical fingerprints appear current.

## Routine reports after staging

After a verified continuation, run `report-delivery` with the returned
lifecycle, journal, dispatches and capture. Its `source_history` retains each
distinct finding-bearing review and validation outcome with its original source
fingerprints, evidence paths and digest, and the recheck or reuse reasons.
An outstanding recheck appears as `awaiting-verification`. A new judgment is
linked as `rechecked`. A blocked attempt retains the last substantive finding
or validation outcome, including after a repair changes the node ID.
The report distinguishes changed content from a change
only to the index. Current accepted results and readiness still come from the
current journal. Reading the report runs no validation.

## Verification requested after handoff

Journals and dispatches bind to the digest of the complete serialized plan.
Restart the review from a fresh capture when a saved plan uses an older format.

When the maintainer requests verification of fixes already made after handoff,
run `verify-post-handoff --input request.json --output "$proof_dir/result.json"`,
where `proof_dir` is an absolute directory outside the checkout and run control store. Start
with the operation's schema and example. Supply the saved lifecycle and its
journal and dispatches, the last reviewed capture, the actual final capture,
and a new external artifact store. Record the fix history in
`post_handoff_changes` and the subsequent explicit request in
`verification_request`. Describe observed staging in `staging_attribution`
when the index changed. Optional `maintainer_reported_ci` retains the
maintainer's account of CI alongside validator-owned execution evidence.

Wait for a quiescent handoff journal. The operation compares both captures and
rechecks the live checkout immediately before atomically linking the receipt.
Editors and Git can still change the checkout after that observation.
Supply a fresh current capture for scheduling and delivery so later changes
are detected. The report lists the observed `changed_paths` for
each post-handoff verification. Limited verification requires stable Git identity,
scope, path membership, applicable instructions, and ordinary files with
unchanged modes. A rejected boundary identifies inputs that require replanning.
New work uses review-only dispatches. Proven unaffected audits retain their
original observations. Changed contracts and repository synthesis receive fresh
judgments. Follow the returned lifecycle, capture, dispatches and journal for
scheduling and routine reporting. Repair counters and earlier stage history
remain available. The new verification generation retains the prior repair counters and shares
run-wide cancellation with every earlier generation. Write the CLI result outside
the reviewed checkout and the run control store. Retrying the identical request
recovers the committed verification even if the checkout changed or the parent
journal has since recorded a blocked worker.
After an exhausted mutation, use the lifecycle and journal for the last
reviewed capture. When the stop received individual evidence sources without
a journal, verification checks that the supplied journal and plan reproduce
each retained record. When the stop received a journal, its head must match.
If a historical stop receipt predates the retained handoff
plan, use a comprehensive restart.

## External source edits

For a maintainer edit inside the existing captured scope, use
`resume-after-external-source --input request.json --output result.json`.
Start with the operation's schema/example. Supply the current plan, journal,
dispatches, actual `previous_capture` and `new_capture`, a fresh external artifact
store, `external_source_actor`, and `external_source_attribution` quoting or
referencing the maintainer's confirmation. Do not infer authorship from Git or
classify an agent repair as external. Wait for workers to become quiescent.

If the maintainer also staged work before the next real capture, add
`external_staging_attribution` to the same request:

```json
{
  "external_source_actor": "maintainer",
  "external_source_attribution": "The maintainer confirmed updating uv.lock during review.",
  "external_staging_attribution": "The maintainer also confirmed staging work as they reviewed."
}
```

Use the actual confirmation for both fields, including one shared statement when
it confirms both actions. The content attribution covers every changed source
path; the staging attribution covers the index change. Ambiguous authorship or
mixed agent/maintainer edits cannot use this adapter. With no index change, omit
the staging field and use the ordinary external-source continuation.

The composed continuation derives content changes from the complete path maps
and the index change from its separate fingerprint. It retains only the two
actual endpoint captures, their attributions, and the original evidence. There
is no inferred intermediate capture or claim about edit/staging order or the
index's intermediate contents. The observed index is never modified. Changed
dependencies and semantic Git judgments require current review; contracted
validation is preserved only when its source and Git inputs are independently
proved unchanged. Old validation keeps its original observed state.

The continuation preserves run control, repair count, repair budget and existing
authorization, including when all agent repair batches have been used. It binds
the actual changed path identities, checks the live source again before publication,
and preserves original evidence files. Follow its returned lifecycle, dispatches,
journal and capture. The existing serialized `external_metadata_transitions`
chain also carries this explicitly typed source transition.

For remaining authorized repairs, use the returned lifecycle, dispatches,
journal, and actual capture with `review-control action: begin-repair`, retaining
the existing `review-and-fix` authorization. Follow its returned repair epoch and
continue with `advance-after-mutation`. Reconciliation neither consumes a repair
batch nor requires another budget grant while an authorized batch remains.

Only unchanged audit reads/dependencies and contracted validation inputs can be
reused. README whitespace still invalidates its documentation owner and any
content-sensitive check; semantic code changes invalidate their owning contracts.
Unknown dependencies remain unproven. Independent review and synthesis recheck.
The operation grants no additional agent repairs. The composed staging case
requires unchanged HEAD, branch, base, scope, path inventory, file types/modes,
applicable instructions, and captured selection. Staged-only scopes, unproven
selection, new paths, and unsupported boundary changes require separate
reconciliation/replanning and are rejected before publication. Index changes
without explicit staging attribution remain rejected.

For routine delivery when reconciliation is unavailable, stop formal bookkeeping
and report the completed work, exact capture/commit of each accepted result,
external changes since that capture, and remaining affected or unverified checks.
Use `report-delivery` when its current-capture requirements hold; otherwise give
that partial report directly. Do not claim a complete final proof, manufacture
matching captures, restart comprehensive review, or request another repair batch
solely to describe work already done. A new agent repair still requires available
budget and the existing repair authorization procedure.
