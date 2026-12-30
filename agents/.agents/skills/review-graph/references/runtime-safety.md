# Review Graph Runtime Safety

Read this reference when materializing or retrying a graph, compiling a node,
coordinating a large ready set, diagnosing isolation, or expanding late
validation.

## Retry-Safe Materialization

The exact symbolic triple `["scope", "worktree", "repository"]` in the public
operation example means “use the plan-bound captured triple.” Materialization
resolves it only when planned validation units agree on one triple. It stages
the complete immutable file set outside the requested store, preflights every
conflict, and publishes only after all dispatches and contracts validate. A
CLI operation-result path must be outside the store. The runtime publishes that
result and the store with rollback on either failure, so a failed attempt leaves
both destinations retryable.

## Transactional Compilation

`compile-node --output` names the operation-result JSON, not the dispatch-owned
compiled artifact. All destinations must be distinct. The runtime preflights
them, publishes compiled evidence and the operation result, then appends the
journal event as the final acceptance commit.

## Durable Audit Captures

Framework audit dispatches provide `audit_observations` with before/after
commands, capture paths, and receipt paths. Run the before command before source
inspection and the after command afterward. Each command saves complete
immutable JSON atomically and prints only its path, digest, and all three
observed fingerprints. Pass those exact capture paths to `compile-node`; it
requires matching durable receipts. Never reconstruct a missing before capture
from expected or later fingerprints, or substitute truncated stdout.

Legacy custom capture commands retain their original interface. Save their
complete output externally before inspection; prefer the framework-generated
capture commands when creating new plans.

## Artifact Write Review And Approval Retry

Before publishing a worker payload, pass its exact bytes over standard input to
the dispatch-bound review command. The runtime validates the schema and semantics
without an artifact write. For audits, `scope_limitations` must equal the omitted
`owned_paths`; `nearby_contract_owners` is inspected context provenance, not
omitted scope, and narrative `limitations` never expand the write set. For payload
publication, the reviewed payload target is the published payload path; atomic
publication uses a runtime-owned temporary sibling. Publication also persists
the complete write-review evidence as an immutable digest-addressed sibling in
the proof store. The stdin contract contains no candidate path.
Source captures and other workflow proof artifacts remain authorized under the
external temporary store; the payload restriction does not prohibit those writes.
Use the dispatch's standard-input contract. Its compiler preflight checks
generated native output against the section limits before publication. Actual
compilation verifies the independently observed source captures.

Completed audits and independent reviews must declare the actually read
`required_read_paths` in `nearby_contract_owners` (or `files_inspected` when
owned). Missing declarations fail before sealing and name each missing path.
Publication retains rejected bytes and permits one corrected submission; never
rewrite a sealed payload. Declaring a path proves neither that a command ran nor
that the reviewer understood its contents. Keep the actual command ledger.

The compiler binds frozen skills/references and own protocol inputs to immutable
digests separately from repository paths. Verified framework capture/publication
commands retain their exact ledger entries without becoming semantic Git
dependencies. Bounded `rg` context options and numeric `sed -n 'N,Mp'` reads are
classified only when all file operands have unchanged captured or bound
identities. Unknown commands, substitutions, arbitrary external files and
symlink traversal remain unproven.

Validator dispatches include `validation_observations.before` and `.after`.
Run each generated `capture_command`, then its `workspace_command`, before and
after the timed launches. These commands bind the node through its own immutable
publication contract; workers need not reconstruct lifecycle or dispatch-set
paths. The coordinator form archives the same logs when both after paths
match the dispatch. If the after workspace returns `reconcile-transition`
or `recapture-source`, or compilation detects later staging, retain the timed attempt and follow
[staging recovery](state-transitions.md#staging-at-the-end-of-a-timed-validation).
Otherwise pass the returned capture and workspace paths to `compile-node`.

The read-only review command returns `native_size_preflight`: generated result
and section byte counts, their limits, and `scope_rendering` (`inline` or
`reference`). Use it before publication to diagnose remaining size failures.
When an audit or synthesis would exceed 64 KiB in Scope Inspected, the
compiler keeps its complete payload at `expectation.canonical_worker_payload`
in the metadata artifact and renders counts plus digest-backed references.
For audits the same artifact retains the complete input identity and coverage
reuse proof. Keep all dependency paths and coverage partitions. For synthesis,
preserve bundle references, findings and validator outcomes. Other sections
keep their individual limits. If one exceeds its limit, shorten repeated wording
in the named section while preserving every claim.
Verification binds every reference and count, rederives normalized evidence,
and compares the canonical payload with sealed worker bytes when present.
Missing or changed bound metadata or sealed bytes fail verification.
Small payloads remain inline.

Publication and persistence receipts default to compact status/identity fields
and `artifact_write_review_reference` (path, exact byte digest, and byte count).
The immutable reference contains the complete `artifact_write_review`: exact
payload byte digest/count, bound paths, path-role summary, and a canonical digest
of the entire validated persistence contract, including mode, owned paths, and
schema version. `--full-output` includes that review inline; Python publication
receipts retain it inline. The read-only `review-worker-payload-write` command
continues returning the complete review without writing artifacts.

Publication-failure diagnostics retain the error, actionable message, node,
payload identity, approval identity, and saved review reference without repeating
path inventories. If evidence storage itself fails, the reference is null and
the payload is not published. `--full-output` also includes the complete review
in rejection diagnostics. Changed or symlinked evidence sidecars cannot be
overwritten, and identical retries reuse the same saved evidence.
The `approval_identity` binds the bytes,
target, input mode, and contract digest. Both the stdin CLI and Python publication
API require this identity; it identifies the reviewed write and does not grant
environment permission. If the environment requires
explicit approval, keep the reviewed bytes unchanged and retry with
`--approval-identity <approved identity>`. The runtime rejects changed bytes or
paths or contract fields instead of treating a different write as approved.

## Live Worker Publication Smoke Test

After publication-contract changes, complement deterministic tests with one
fresh worker (`fork_turns: "none"`) and an external temporary proof store. Give
it only a materialized audit dispatch, its skill/instructions, a small owned
source fixture, and a nearby context fixture. Ask it to inspect both and publish
its own payload through the generated prompt. Let the worker classify inspected
context in `nearby_contract_owners`, omissions in `scope_limitations`, and known
execution context in `execution_facts`. Preserve actual unresolved or
unclassified caveats in their blocking fields.

Observe the actual tool/approval outcome, compare returned and persisted bytes,
and compile the payload through `compile-node` to journal acceptance. Record the
contract identity, any approval request, compiler result, and journal status in
the external test evidence. A subprocess or mocked filesystem test does not
establish the live approval outcome. This is a bounded publication test, not a
complete repository review.

## Isolation And Compact Readiness

For `fresh_context: true`, publication and compilation reject content reads of
another node's worker input, payload, compiled report, or evidence sidecar.
Standalone filename inventories (`rg --files`, nonrecursive `ls`) may discover
paths but cannot establish source inspection or evidence. See
[publication recovery](publication-bindings.md) for the retained rejection and
one clean-worker retry; forward exact ready-dispatch execution paths.

Default CLI receipts include node IDs, result contracts, execution locations,
and digest-bound `worker_input` references without embedding full dispatches.
Read `output.path` for complete saved results, or use `--full-output` for diagnostic
stdout. `next-ready --compact` also compacts the saved ready-list artifact;
complete immutable worker inputs and proof records remain available.

## Late Validation Quality

Before expansion, the runtime checks Cargo benchmark target
`required-features`, requires a repository canonical `just` benchmark recipe
when one exists, checks non-isolated working directories against the captured
current state, and rejects post-remediation-only evidence in a review-only
source epoch.

## Compact Transport

`output_fields` lists the saved result's top-level keys. Compact
`next_operation_inputs` projects those path fields; it is not a field in every
saved result. Mutation results contain `new_plan`; use their returned
`lifecycle_input_path` for subsequent commands.

Ready receipts include `node_id`, `skill_id`, `mode`, and a short selection reason.
Verify that identity before applying a checklist. Validator ready receipts also
include a `compile_command` with both bound capture and workspace snapshot paths.
Execute it after publication; preserve the snapshots and do not rerun successful
validation to repair an omitted compiler argument. Compile finished in-flight
nodes before lowering worker occupancy or admitting a repair batch.

Compact execution views include illustrative provenance fragments for owned reads,
nearby reads, and every required skill/instruction/reference read. Merge only
performed reads and commands. `git_dependencies[].command` is singular and must
match an exact executed command. Plain local diffs with optional `HEAD` may use
`source-discovery`; captured-base branch comparisons use `head`. Substitute the
captured base for the illustrative `origin/main`.

Publication warns when an audit validation requirement's owner exactly names a
different installed specialist. Shared labels and `review-validator` are allowed;
this warning cannot establish which semantic checklist was applied. Recover a
mistaken accepted judgment with
[audit replacement](state-transitions.md#replace-an-invalidated-audit).

Bootstrap binds capture identities with JSON-path diagnostics and saves complete
stage inputs. Its default stdout receipt includes `output.path` and `output.digest`,
blockers, node count, and a directly executable `next_command` argument array.
Pass the saved bootstrap bundle directly to `materialize-dispatches`; no nested
JSON extraction is needed. `next_command` is null when the plan is blocked.
`review_graph_plan.py --input` remains a full-plan diagnostic.

Bootstrap and artifact-producing runtime operations print compact receipts by
default. Read the named artifacts only when their contents are needed; the
receipt does not replace any proof artifact. `--full-output` prints the complete
operation result for diagnosis. Publication and journal commands retain their
already compact transaction/event receipts. `materialize-dispatches` and
`schedule-ready` return counts, status/blockers, continuation paths, applicable
next commands/prerequisites, and one `launch_manifest_reference`. Read that
digest-bound immutable artifact for launch identities, execution-view references,
executor/timing/model requirements, and scheduled validator compile commands.
Their default stdout omits inline `dispatches`, `ready_dispatches`, and
`launch_manifest.nodes`; full inventories remain in saved results and
`--full-output`. `next-ready` retains its inline per-node handoffs.

Planned-validation identities live once in read-only, content-addressed JSON
sidecars. Workers receive `execution_identity_reference` (path and digest), a
small `execution_summary`, requirement/unit IDs, and `planned_validation_digest`.
Use those IDs/digests in review requests. Read the full identity only when needed;
the compiler always resolves it, checks the full digest and summary, and retains
all captured paths and execution invariants. Missing, changed, or symlinked
sidecars fail verification. Embedded full-identity dispatches are no longer accepted.

## Independent Review Format

Independent workers default to `compact-independent-review`: JSON matching the
materialized schema and [blocked starter template](independent-payload-template.json).
Supply observed fingerprints, command/mutation attestations, findings/handoffs,
and substantive evidence with inspected paths for each dispatched stable check ID:
`fallback`, `platform`, `parser-errors`, `unexpected-exceptions`, `test-boundaries`.
Required checks vary with scope. Never fill an unperformed check to satisfy the
schema; return blocked with truthful limitations. Nonblank evidence is a
structural requirement, not a machine proof that the judgment is correct.

Keep `files_inspected` exactly dispatch-owned. Record necessary dependency/context
reads in optional `nearby_contract_owners`; adversarial `inspected_paths` remain
owned-only. `git_dependencies` uses the same
exact-command and conservative classification rules as audits. The canonical
payload retains this provenance. Independent inputs remain conclusion-blind.

Before publication, the bound compiler preflight rejects missing/duplicate/unknown
checks, empty evidence, scope errors, mismatched captures, and prohibited commands.
The compiler renders the six native sections and labels, binds the canonical
payload, then applies the existing target/path, line-bound, fingerprint, finding,
handoff, and native-evidence verification. `compile-node` seals the exact published
bytes, checks actual captures, and journals only verified evidence.

Independent-review publication and compilation accept structured JSON only.
The runtime generates native proof reports; reviewer-authored native inputs and
embedded full validation identities are rejected. Rematerialize older dispatches.

## Journal And Fallback

`journal-append` serializes `in-flight`, `accepted`, `blocked`, `invalidated`,
and terminal `awaiting-replan` states; acceptance requires compiled evidence.
Its CLI field contract is:

| Status | Artifact + metadata | Kind | Reason |
| --- | --- | --- | --- |
| `in-flight` | forbidden | forbidden | forbidden |
| `accepted` | required | optional with evidence | forbidden |
| `blocked` | optional as a pair | optional with evidence | required |
| `invalidated` | forbidden | forbidden | required |
| `awaiting-replan` | forbidden | forbidden | required |

Reserve ready dispatches; append `in-flight` only after creation succeeds.
Final results may not release capacity immediately. On capacity-only failure,
retain the reservation, wait at most 30 seconds for progress, and retry once
when capacity is uncertain or a creation race occurred.
Then record attempts and apply profile fallback/resume. Never probe with
throwaway workers, replay accepted work, or claim execution without a worker.

For grouped audits and independent reviews, `schedule-ready` accepts an optional `creation_failure` with
the exact unstarted worker `node_id`, `failure_kind` (`capacity` or `unexpected`),
`attempts` (1 or 2), observed `reason`, and `worker_created: false`. It preserves
the diagnostic in its immutable continuation. A first capacity failure with
uncertain or available slots returns `bounded-retry` and `retry_after_seconds: 30`;
wait for progress up to that bound before the unchanged dispatch's sole retry.
Known exhaustion, a second capacity failure, or an unexpected error selects
`coordinator-fallback` for eligible audits. Independent reviews and other
worker-only nodes return `fresh-worker-blocked` and retain the failure for
[explicit recovery](grouped-scheduling.md). Execute only returned selected
dispatches. When the coordinator lane is occupied, retain the failure for the
next request. Other node failures use the existing profile fallback/resume path.

For eligible unstarted adaptive nodes, `fallback-to-coordinator` takes lifecycle input plus
`node_id`, `worker_created: false`, `reason`, `artifact_store`, and flags
`--dispatches`, `--journal`, `--current-capture`. Follow returned paths; other
dispatches/artifacts remain unchanged. Never rematerialize for one executor.

## Capture output correction

Recognized frozen `capture_scope.py` commands are normalized to one node-bound
`--output` path per phase, replacing an older output option. Both audits and
validators save full captures and compact receipts; workspace snapshots read
the capture file, never receipt stdout. Custom commands must emit full capture
JSON on stdout and may not contain `--output` or shell operators. An incompatible
command fails materialization before publication or worker launch. Correct
`state_verification_command` in the continuation request and retry materialization
at the same destination; keep the plan, journal and completed checks intact.

## Coverage correction preflight

Coverage schema and independently checkable partition defects are reported
together, including missing `dependency_uncertainty` and incomplete dependencies.
Copy every inspected nearby path using its recorded spelling into the owning
unit's `dependency_paths`, including absolute repository instructions and frozen
skill/reference paths. A relative alias does not satisfy an absolute declaration.
Unknown external paths remain unproven for reuse. Use the existing read-only
`review-worker-payload-write` command once on the corrected bytes before the sole
corrected publication; it does not consume a publication attempt or require
reinspection. Preserve the same bounded publication policy.
