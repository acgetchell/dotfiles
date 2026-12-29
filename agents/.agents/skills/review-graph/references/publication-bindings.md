# Publication Bindings

Consult this guide before publication for coverage partitions or binding rules.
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

Use noninteractive stdin. An interactive terminal can truncate long JSON lines,
losing findings or command history. Run the execution view's read-only
`review_command` first. Send the same complete bytes to `publish_command`
only after preflight succeeds. Audit and independent reviewers may instead
use a registered external file for both commands.
If `retry_allowed` is false, stop and report the rejection with its receipt.
Resending a complete document cannot restore missing evidence.

For file-backed submissions, record each file in `publication_inputs` in
operation order. Use an absolute external path. Leave this array empty or
omit it for direct stdin. When invoking a dispatched command with direct stdin,
record exactly `shlex.join(argv)` in `commands_executed`. Keep all inspection commands there too.
For each file-backed operation, record the exact dispatched argument vector joined
with `shlex.join(argv)`, then ` < ` and `shlex.quote(path)`. A single literal
pathname in ordinary quotes also works. Expansions and additional shell operations
remain ineligible. For example, a submission saved as `/proof/submission.json`
could include the following fields. Use your own dispatched commands and run
the last two entries in order.

```json
{
  "publication_inputs": [
    {"operation": "review", "path": "/proof/submission.json"},
    {"operation": "publish", "path": "/proof/submission.json"}
  ],
  "commands_executed": [
    "cat src/example.rs",
    "/env/bin/python /graph/review_graph_runtime.py review-worker-payload-write --input /proof/a.worker-payload-contract.json < /proof/submission.json",
    "/env/bin/python /graph/review_graph_runtime.py publish-worker-payload --input /proof/a.worker-payload-contract.json < /proof/submission.json"
  ]
}
```

## Independent findings and corrections

Before the first publication, consult the [typed recovery guide](typed-results.md)
if needed. Use the copy named in the execution instructions. Record its read
command and include its path in `nearby_contract_owners`. Complete all source
and reference reads before publishing. The correction permits no new reads.

Each independent finding requires `severity`, `location`, `summary`, `evidence`,
`impact`, `owner` and `remediation`. Use `owner` for the responsible reviewer
or area, such as `python.parse`. Put the proposed fix in `remediation`. Check
both before submitting. Any valid owner text is bound, even if it describes a
fix. A missing `$.findings[0].remediation` can be supplied while preserving
`$.findings[0].owner`. Stop if that would misrepresent the evidence.

Use the read-only preflight before the first publication and before a
correction. Independent execution instructions include the exact command
from `worker_payload_persistence.review_command`. Send the proposed payload
on stdin, including the preflight and intended publication in order. Publish
those bytes only after the preflight succeeds. For a correction, preserve
every original command. Independent reviewers using direct stdin append
each exact preflight command in order, including failed previews, and one
publication. For file input, run the preflight and publication on the
same file for each attempt.
Record the file operations in the same order.
A direct Python preflight adds a file operation without a shell command.

```json
{
  "publication_inputs": [
    {"operation": "review", "path": "/proof/attempt-1.json"},
    {"operation": "publish", "path": "/proof/attempt-1.json"},
    {"operation": "review", "path": "/proof/attempt-2.json"},
    {"operation": "publish", "path": "/proof/attempt-2.json"}
  ],
  "commands_executed": [
    "cat src/example.rs",
    "/env/bin/python /graph/review_graph_runtime.py review-worker-payload-write --input /proof/a.worker-payload-contract.json < /proof/attempt-1.json",
    "/env/bin/python /graph/review_graph_runtime.py publish-worker-payload --input /proof/a.worker-payload-contract.json < /proof/attempt-1.json",
    "/env/bin/python /graph/review_graph_runtime.py review-worker-payload-write --input /proof/a.worker-payload-contract.json < /proof/attempt-2.json",
    "/env/bin/python /graph/review_graph_runtime.py publish-worker-payload --input /proof/a.worker-payload-contract.json < /proof/attempt-2.json"
  ]
}
```

The example shows a correction. The first attempt contains the first
two file records. Preserve the first file and all inspection history. Append
the corrected file's review and one final `publish` or `persist`
operation. Use the same file for that review and publication. Every file
for one attempt must contain its exact bytes, including whitespace.

For audit and independent-review workers, the runtime retains rejected bytes,
contract, diagnostic and source bindings for direct stdin and file submissions. An invalid file binding
ends the attempt. A missing instruction declaration, schema error and
semantic rejection share the same single correction. Keep every valid
fact in order, including findings, Git declarations, failed checks and
valid entries in malformed lists. A scalar command can become an array
without changing its text. Keep repeated invocations. A read-only preflight
does not consume an attempt. Repeating identical first-attempt bytes preserves
the first receipt and its budget. A second distinct rejection sets
`retry_allowed` to false in the receipt and diagnostics. Retain both receipts
and stop. A terminal first rejection also blocks further corrections.
Approval retries require identical bytes.

When the planned validation identity is unavailable, pause publication.
The coordinator can restore the original file matching the dispatch digest.
Resubmit the same judgment and correct only any flagged finding locations.
The original read history, source bindings and attempt limit still apply.

A rejected attestation still records what the reviewer said. A missing
value can be supplied and a single wrapped value can be unwrapped.
An explicit policy violation or a report of source or Git mutation ends
the attempt, even on direct stdin or with a separate approval identity.
Neither a type conversion nor a schema correction can reverse it.

When `retry_allowed` is true, correct the reported fields together. For
finding locations, preserve every unflagged field. Keep the audit status,
uncertainties, limitations, handoffs and execution facts unchanged. Append
only the file operations for the corrected submission.
A rejection binds the ordered DOI source snapshots, including paths, bibliography
and CFF digests, and occurrences. These survive a malformed requirement list
or missing ID. Valid submitted fields remain bound. The planner derives each
destination from the node, requirement ID and inputs. A source that cannot be
bound rules out a retry. Changed inputs require review of the changed source.

After [checking disclosure permissions](../../scientific-citation-audit/references/doi-validation.md#before-external-lookups),
propose [DOI checks](../../scientific-citation-audit/references/doi-validation.md#review-graph-requests)
with `doi_check`. The planner reserves a fresh report for each check. Before
approval, the publisher compares the Markdown and optional CFF with the
dispatched source capture. For an authorized fix, it uses the verified
post-edit capture. A mismatch leaves the worker slot available.
Other commands must leave those reports and every evidence file untouched.
Only a structured DOI plan can supply DOI evidence. If a request conflicts
with evidence, retain the rejection and report the blocker. List ordinary artifact
destinations as absolute `output_paths`. Expansion must include them in
the planned artifacts. Only the planned artifacts and workspace effects
grant write access. Audits use the destinations sealed into the worker
input. Launch preparation checks them again against the live filesystem.
Command arguments confer no write permissions.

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
acceptance and current captures. Synthesis uses separate counters. Preserve
every failed diagnostic. A schema failure allows one retry, and a semantic
binding failure allows one
consolidated metadata correction. A second failure of either kind blocks the
node, and neither counter resets the other. Corrections preserve source,
commands, timings, snapshots, and review conclusions.
