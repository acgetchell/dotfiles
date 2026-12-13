# Publication Bindings

Read for optional coverage partitions or publication binding diagnostics.
Compact dispatches contain the applicable shapes/examples; full schemas remain
available lazily.

## Publication Receipts

`publish-worker-payload` and `persist-worker-payload` emit compact receipts by
default: status, node, payload path/digest/byte count, approval identity, and
`artifact_write_review_reference`. Read that digest-bound immutable artifact for
complete path roles, compiler preflight sizes, and contract bindings, or pass
`--full-output` to include the full review inline. Actionable write failures keep
the same identities and evidence reference for an unchanged-byte approval retry.
If the review artifact cannot be saved, its reference is null and publication
is blocked. The read-only review command still returns full details without
writing, and Python publication receipts include full details plus the reference.

For redirected publication, start with `publish-worker-payload`. Record the
generated command and its literal
`< /external/attempt-1.json` in that submission's command history. Keep the
file unchanged after rejection. The runtime retains a node-local receipt with
the failing input digest, contract and diagnostic. For a permitted correction,
preserve findings, validation requirements, failed checks, reads and the
exact ledger. Repair missing or invalid fields while keeping every valid
value in order. Append the new
publication command and submit the corrected bytes from a new file.
The first command binds to the rejection receipt. If using the read-only
`review-worker-payload-write` preflight on the correction, record it too
and pass the same corrected file to both commands. A standalone read-only
preflight cannot issue a rejection receipt or authenticate a different
historical input. The first receipt requires every redirected input in
that submission to match the submitted bytes, including whitespace.
Keep both files for compilation and reuse. A second rejection exhausts the
correction. Approval retries still require identical bytes.

Fresh-context cross-node reads fail `publish-worker-payload` before success. The
rejection retains the exact attempted bytes and returns a node-local recovery
receipt. Keep the truthful ledger; one clean replacement worker may use that
node's unchanged dispatch. Repeating identical rejected bytes is an idempotent
receipt replay. The clean worker starts its own ledger and correction budget.
The prior worker's receipts remain intact. A second distinct isolation failure
blocks that node. Accepted
nodes, source/Git identities, validators, and the review's repair budget are not
replayed or reset by this recovery.

For this pre-publication rejection, retain the returned `rejected_payload` and
receipt, stop the contaminated worker, and use `replacement_allowed` to decide
whether to launch the one clean replacement. Forward the same node's exact
`worker_execution_path` to a fresh worker without inherited turns or rejected
conclusions. It performs its own reads and publishes through the same contract.
Do not edit the rejected ledger, call `replace-invalidated-audit` for an
unpublished attempt, or create a new graph to reset the replacement budget.

Standalone `rg --files` and nonrecursive `ls` inventories may locate a dispatch
without reading other nodes' conclusions. Keep these commands in
`commands_executed`; filenames do not establish evidence or belong in
`files_inspected`/`nearby_contract_owners` unless their content was actually read.
Unknown flags, shell substitutions, compound commands, pipelines and actual
content readers retain the conservative isolation check. Prefer the exact
`self_dispatch_recovery` paths in the execution view; if missing, have the
coordinator resend this node's entry instead of guessing schedule paths.

## Audit Coverage

`payload_schema.optional_shapes.coverage_units` includes all required unit fields.
Units partition every owned path and finding exactly once, using one-based
`finding_indices`. Their `dependency_paths` account for all inspected context.
`dependency_uncertainty` is required even when its value is `""` (no uncertainty);
a nonempty value conservatively prevents reuse. Omit `coverage_units` when no
complete partition can be declared.

## Validation Artifacts

`executions[].artifact_paths` references exact declared artifact roots, including
external log roots. Generated children belong in evidence text, not typed
references. Publication rejects unknown roots/children and absent outputs before
writing, naming permitted roots. Use `[]` when no artifact was produced. Correct
only references; retain command results, timing, and snapshots. Runtime owns
identities/digests, and compilation still verifies before/after snapshots.

## Synthesis Evidence

Use `dispatch.synthesis_examples` for reference placement. Cover each predecessor
once; reconcile each accepted validator once, including all its coalesced
requirement IDs. Several reviewers may consume that single validator.
Fresh accepted evidence uses `accepted`; consuming another worker's result does
not establish `reused`, which requires runtime proof. Merge inherited needs by
unique `requirement_id`, retaining all originating evidence IDs, owners, reasons,
and requested evidence in the merged row. Keep distinct requirement IDs separate.
Platforms without their own accepted evidence belong in limitations/risks.
Required unexecuted validators still block readiness; separate hosted evidence
gets its own ID and bound platform.

Publication reloads the immutable dispatch, verifies predecessor compiler
artifacts using a shared hashed plan sidecar, and reports synthesis binding
errors together before writing. The plan/source references are runtime inputs,
not additional worker reading. When routing reuses audits from the same source
state, the coordinator supplies their compiler `artifact_path`/`metadata_path`
pairs in `materialize-dispatches.sources`. Materialization verifies those
artifacts and binds the needed references in the sidecar; continuations retain
them. Cross-state audit reuse continues to use planner-bound transitions.
Native compilation and final proof still recheck
acceptance and current captures. Preserve every failed diagnostic: schema
failures allow one schema retry; semantic binding failures separately allow one
consolidated metadata correction. A second failure of either kind blocks the
node, and neither counter resets the other. Corrections preserve source,
commands, timings, snapshots, and review conclusions.
