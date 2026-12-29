# Frozen Runs And Delivery Profiles

## Freeze Before Planning

The bootstrap CLI automatically snapshots its skill root outside the reviewed
repository, beside the bootstrap output (`<output-stem>.runtime`). It retains
runtime scripts, schemas, routing, skill/reference contents, and the installed
`research-repo-tools` support package. It pins the Python executable digest and
version. Snapshot creation rejects symlinks and concurrent resource edits,
publishes atomically, and verifies the retained resources before use.

Use `$SKILLS_ROOT/<skill>/references/<file>` or a path relative to the approved
skill root in template `static_references`. Absolute static references are
rejected before creating a snapshot, with the exact supported spelling in the
diagnostic. Outside-root and symlink references remain invalid. Correct the
template and retry the same bootstrap output; no frozen run needs replacing.

Bootstrap re-executes under that snapshot before issuing the plan or dispatches.
All emitted commands, skill paths, and schema references use the retained root.
Use those commands throughout the run; live dotfiles changes apply to the next
run. Repository instructions and source remain capture-bound inputs: changing
them still requires affected verification. Validation toolchains, environments,
platform cells, and exact-commit CI retain their own execution identities.

An identical bootstrap retry uses the original snapshot. To recover after a
live runtime update, use the supported launcher and its saved reference:

```sh
uv run --locked python "$SKILLS_ROOT/review-graph/scripts/review_graph_session.py" \
  --reference <output-stem>.runtime/runtime-reference.json \
  --script review_graph_runtime.py -- \
  finalize-proof --input <lifecycle.json> --dispatches <dispatches.json> \
  --journal <execution.jsonl> --current-capture <capture.json> \
  --output <proof.json>
```

Recovery verifies the original manifest, resource bytes, and interpreter before
loading the saved plan. Never edit signed artifacts or relabel payloads to a
new runtime. If retained resources or the original interpreter are unavailable,
report the recovery blocker; do not silently rerun validation. Low-level Python
planning APIs remain available for fixtures; production runs start with bootstrap
to obtain the freeze guarantee.

## Routine Delivery (Default)

For a whole-repository routine review, capture with `--mode baseline` and
use `"preset": "baseline"` in the starter config with `--delivery-profile routine`.
For a change or PR, use branch mode and its comparison base. The bootstrap
receipt reports the selected paths and source files outside that scope.

To audit the whole repository and independently review a delivery branch, check
out that branch, capture with `--mode baseline --base origin/main` (substitute
the PR's base), and set `"preset": "baseline"` and
`"delivery_branch": "feature/example"` in the starter config. The branch name
must match the capture. The baseline includes the repository and paths removed
since the merge base. The independent worker receives the committed, staged,
working-tree and untracked changes. Repair recaptures use the merge-base commit
in the emitted capture command. Check `independent_review.disposition`,
`change_target` and `path_count` in the bootstrap receipt before dispatch.

Bootstrap records `--delivery-profile routine` by default. Keep exhaustive
applicable specialist/scientific coverage and the existing bounded repair
budget. In review-and-fix work, complete initial specialists, batch authorized
required and requested optional fixes, then verify changed contracts and retain
proved unchanged judgments. Run one fresh conclusion-blind independent review
of the finished change. Repeat it when subsequent source or dependency changes
affect its judgment. If staging restarts a source audit under the scheduling
barrier, recheck the independent review after that audit finishes. Replacing an
invalidated audit or continuing a partial audit also assigns a fresh independent
review under that barrier. If the plan reused an earlier independent review,
schedule a new worker for the original change target after the audits finish.
Preserve an otherwise valid independent review when
staging leaves all audits intact.
Do not launch it on intermediate source just to satisfy
bookkeeping. Routine review-and-fix bootstrap plans hold independent scheduling
until source audits finish, using a scheduling barrier without semantic
predecessor edges. At that boundary, perform authorized repair batches before
requesting more work; the replacement plan retains the barrier. Read-only
reviews run independence against the captured final target.

Workers receive compact `*.execution.json` views through receipts. These retain
owned scope, commands, task context, publication commands, and lazy schema and
canonical-input references. Full dispatches and compiler provenance remain
immutable on disk. Publication, compilation and persistence receipts are
deterministic; workers author semantic judgments only. Shared read-only packets
reduce repeated source reads while every specialist retains its own judgment;
the independent reviewer receives raw source without specialist conclusions.

Report promptly with `report-delivery`, using the same lifecycle, dispatches,
journal, current capture and output arguments as `finalize-proof`. This verifies
available evidence and reports completed repair batches, remaining findings,
pending nodes, validation dispositions and readiness. It always records
`graph_proof_status: not-certified`; a routine result never claims a complete
`RepositoryReviewProof`. A partial report does not waive unfinished semantic,
scientific or validation obligations. Continue authorized affected verification
when feasible and disclose anything that remains blocked.

After a repair, `source_history` links an earlier synthesis without requirement
IDs to the unique planned synthesis for the same specialist. A missing, blocked
or ambiguous replacement leaves its findings awaiting verification. A
`rechecked` entry identifies the current evidence. It does not establish that
the findings were fixed. `remaining_findings` lists the current reviews.
Each rechecked group also has one `finding_dispositions` entry per earlier
finding, in the same order. A missing judgment blocks readiness and leaves
the finding marked `needs-reconciliation`.

After the fresh reviews finish, the coordinator compares each prior finding
with the current evidence, including changes to callers and dependencies.
Keep this step outside the worker handoff. Pass `--finding-reconciliations`
to `report-delivery` or `finalize-proof` with a JSON object keyed by the
reported disposition IDs. Each value requires a `disposition` of `resolved`,
`dismissed` or `still-open` and a nonblank, single-line `reason` explaining
the evidence. A still-open finding blocks readiness. IDs bind the prior
finding, current reviewer artifacts and current source state. Regenerate
the report and reassess after any of those change.

For a completed DOI check with disputed dates, split family names, or missing
standards metadata, follow [scholarly DOI reconciliation](scholarly-doi-reconciliation.md#routine-delivery).
Supply retained reviewer evidence with `report-delivery --scholarly-doi-resolutions <file>`.
The report separates verified dispositions from unresolved occurrences and
preserves the original failed validation.

## Explicit Certification

Select `--delivery-profile certification` when the user explicitly asks for a
formal repository proof/certification. Complete syntheses and every applicable
review and validation requirement, then run `finalize-proof` against the signed
dispatches and journal. Only a verified `complete` result establishes formal
proof completion. An explicit later `finalize-proof` request may certify a
routine run's retained evidence without resetting its repair budget.

Keep four conclusions distinct in either profile:

| Conclusion | Required evidence |
| --- | --- |
| Fixes delivered | Authorized captured source changes, with deferred findings disclosed |
| Local validation | Accepted current-source local command results |
| Hosted/native CI readiness | Required platform cells and exact-commit CI outcomes, with failed cells assigned to their owning contract |
| Formal certification | Verified complete `RepositoryReviewProof`, separately from CI inspection |

Pending/unavailable hosted checks block readiness; they alone do not invalidate
unchanged source audits. Actual failed requirements retain an owning recheck
disposition. Source/dependency/uncertainty assessments take place before such
failure dispositions. Metadata-only branch creation and staging preserve
eligible source and completed independent judgments. Passed source-only validators
retain their standard persisted metadata and original executions when captured Git
objects/modes, selection, execution identity and required artifacts match. Legacy
or Git-sensitive validation and syntheses refresh their bindings. HEAD, immutable comparison
base, captured scope, file bytes and modes must remain unchanged; staged scope
changes still require replanning. Neither metadata transitions, missing CI nor
proof bookkeeping restart a comprehensive review or reset the repair budget.

Without `review-validation-contracts.json`, a passed gate with explicit empty
Git dependencies, or verified `input-selection` dependencies with unchanged
tracked/nonignored membership, may continue to admit source audits and the
independent review after staging when complete captured source is identical.
See the validator's [dependency contract](../../review-validator/references/git-dependencies.md).
The runtime retains its
original execution as `historical-source-pass`, with `formal_reuse: unproven`;
it does not schedule another CI run. Formal certification and current-metadata
readiness remain blocked by the missing reviewed contract. A source/instruction
change, other Git dependency, changed execution contract or failed check still
reopens the affected gate. Preflight exposes this registry prerequisite before
expensive execution.

## Matched Protocol Measurement

[Retained measurements](measurements/frozen-runs-2026-10-12.json) compare the
runtime at `f8db9cba94356bb035d7c7c58acf61f4b7579f16` with this change over five
alternating trials of the same scale-20 fixture, planner, dependencies and
semantic observations. Nine audits and one independent payload are published
and compiled; validation and synthesis commands are not executed.

| Measured quantity | Before | After |
| --- | ---: | ---: |
| Worker-facing input bytes | 360,166 | 223,945 |
| Execution instruction bytes | 49,893 | 15,940 |
| Canonical worker input bytes retained on disk | 360,166 | 363,028 |
| Scripted source reads / repeated reads | 265 / 0 | 265 / 0 |
| Scripted coordinator API operations | 21 | 21 |
| Independent publications / formatting retries | 1 / 0 | 1 / 0 |
| Median materialization seconds | 0.215 | 0.213 |
| Median protocol seconds | 0.410 | 0.432 |

Worker-facing bytes fall about 38% and instruction bytes about 68%; canonical
provenance remains on disk. Protocol time increases about 5% in this sample,
so these results establish a size reduction, not an overall speedup. Four seeded
findings are preserved; that is not a measurement of reviewer recall. Provider
tokens/cost, model review time, model-assisted publication and recovery steps
remain unavailable. The replay excludes startup freezing, Git capture and model
work; it does not measure savings from avoided post-fix validation or routine
certification. Source/metadata handoff and routine delivery are exercised
separately by the integration fixtures.
