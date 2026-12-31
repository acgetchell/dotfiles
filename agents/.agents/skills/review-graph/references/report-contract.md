# Review Graph Reporting Contract

The proof store is exhaustive; the ordinary user report is compact. Do not
duplicate the routing ledger, node artifacts, lifecycle journal, and final proof
in conversation merely to demonstrate that they exist.

## Persisted Proof Store

Persist these records outside the reviewed repository:

- request, authorization, capture command, scope, and all three fingerprints
- compact routing overrides and planner-expanded exhaustive ledger
- graph plan, selected requirements, node identities, and dependencies
- worker attempts, execution locations, elapsed bounds, and blockers
- raw compact payloads, payload digests, compiled artifacts, and evidence
  envelopes
- independent-review native artifacts
- validation requirements, coalesced units, executions, reuse, and artifacts
- synthesis bundles, synthesis results, and predecessor mappings when certification requires them
- findings, changes, invalidation events, and replacement evidence
- routine delivery report and resume metadata when unfinished; artifact manifest
  and final `RepositoryReviewProof` for explicit certification

The persisted journal is the audit surface. Keep exact records and raw artifacts
unchanged; do not replace them with conversation summaries.

## Before Dispatch

Send one compact note containing:

- capture mode, comparison base when applicable, requested path restrictions,
  and selected path count from the bootstrap `review_scope`
- implementation files outside the selection, using the reported counts by
  language under `src/`
- execution profile and authorization
- selected surface routers and focused skills
- number of review, validation, independent, and synthesis nodes
- artifact-store location

Do not print every `not-applicable` catalog entry or complete node dispatch.
For isolated-only failure before dispatch, report the capability blocker and
resume location, then stop.

## Default Final Report

Lead with findings and blockers. Include:

### Review Outcome

- routine delivery status from `report-delivery`, including `not-certified`, or
  `complete`/`incomplete` from the explicit certification gate
- execution profile
- concise counts for selected and accepted review nodes, validation units,
  findings, changes, and blockers

### Findings

List every canonical actionable finding with severity, tight location, owner,
evidence, remediation, and final disposition. Include fixed findings. Mention
duplicates or withdrawals only when they clarify reconciliation.

### Changes

For review-and-fix work, state each material change, its finding or incidental
change ID, exact files, rationale, and validation. For review-only work, state
that no files were changed.

### Validation

List each unique command or canonical recipe once with requirement IDs and
result. For every platform-sensitive result, name the actual executor platform
and runtime and distinguish a native target-platform run from focused emulation.
List unexecuted matrix cells explicitly; neither configured CI nor a successful
local aggregate command proves those cells. Distinguish execution from exact
reuse. Failed or blocked validation remains evidence, not an automatically
promoted finding.
Report `repository_validation_status` independently from
`graph_proof_status`; a command failure and an orchestration-proof gap are
different outcomes.

A current, verified failed validator remains mapped exactly once to its planned
node and required validation IDs. An otherwise complete graph can report
`graph_proof_status: complete`, `repository_validation_status: failed`, and a
synthesis-derived `repository_readiness: not-ready`. Required blocked, missing,
stale, or invalid evidence still prevents proof completion.

When native CI for the reviewed source state becomes available and contradicts
earlier local or emulated evidence, report the native failure and the resulting
portability gap until a corrected revision has current native evidence. Do not
describe the change as fully validated, weaken the regression, or omit the
supported platform merely to make the matrix green.

### Coverage And Limitations

In routine delivery, summarize the final `review_scope`. Give the capture mode,
comparison base when applicable, and selected path count. For each language in
`src_directory_files`, use `selected_by_state` at bootstrap and
`inspected_by_state` at delivery. Both split path counts into `present`,
`deleted` (absent on the selected side and present in a captured comparison)
and `other_absent`. A staged review uses the retained index. Resolve any
unmerged entries in the selection before capturing it. Count only
`present` as live files. Report removed paths and outside-scope files separately.
The totals `selected` and `inspected_by_language_specialist` include historical
paths. For example, a rename can select two Rust paths and one live file.
Report manifest inspection and language test results separately. If the
inventory is unavailable, describe that limit and leave the counts unknown.

Name selected skills, explicit exclusions, blocked or stale requirements,
unresolved handoffs, untested configurations, emulation boundaries, unexecuted
native matrix cells, and remaining risks. Omit routine
`not-applicable` candidates; their exhaustive records remain in the proof
store.
For independent review, distinguish structurally accepted evidence from
semantic agreement or recall, which requires separate adjudication.

### Proof And Repository State

State the final branch and HEAD, index/worktree mutation status, final
repository-state fingerprint, delivery/proof status and artifact-store location.
Include verifier and artifact-manifest identities for explicit certification.

## Incomplete Results

When incomplete, inline only the exceptional resume data required to continue:

- blocked or unaccepted node IDs and exact skills
- outstanding validation or synthesis dependencies
- unresolved handoffs or stale evidence
- captured fingerprints and resume-manifest location
- whether a fresh root task is required

Do not inline completed node reports or unaffected routing records.

## Expanded Proof View

Render exhaustive lifecycle, skills-run, routing-disposition, validation,
evidence, compatibility, and repository-state tables only when the user asks for
the full proof or when debugging a verifier rejection. Derive every row from the
persisted accepted bundle rather than regenerating it from memory.

## Reconciliation

Routine work uses `report-delivery` against persisted evidence, without repeating
commands or generating synthesis merely to report delivered fixes. Deferred
certification nodes remain visible but do not block otherwise complete semantic
verification. Unfinished reviews, missing or unresolved failed required
validation, findings and unresolved routing still block readiness. For
[scholarly DOI reconciliation](scholarly-doi-reconciliation.md#routine-delivery),
report the failed execution, accepted dispositions and unresolved occurrences
separately. Only a fully verified resolution clears that validator's blocker.

Before reporting a `complete` formal proof, run `review_graph_runtime.py finalize-proof` with
the current capture. It
derives and verifies these equalities from the plan and persisted artifacts:

```text
selected nodes = accepted current nodes
planned validators = accepted validator evidence
review requirements = accepted review evidence or exact reuse
validation requirements = accepted validation evidence or exact reuse
canonical findings = fixed + remaining + accepted-risk + blocked
material changed files = union of compiled change records
```

Also require closed routing, reconciled handoffs, current post-fix capture,
accepted synthesis, a verified artifact manifest, and an accepted
`RepositoryReviewProof`. Conversation output is never completion evidence.
