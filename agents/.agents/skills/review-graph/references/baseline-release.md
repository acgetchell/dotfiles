# Whole-Repository Release Bootstrap

Use `baseline-release` for a whole-repository release-readiness review with a
POSIX `just ci` gate. It discovers repository instructions and routing candidates,
prepares schema-valid operator choices, and uses the normal bootstrap, preflight,
immutable dispatches, and bounded repair lifecycle. Use general bootstrap
`--input` for other commands or multiple validation units. Run either bootstrap
on macOS or Linux. When a release requires native Windows validation, record the
Windows CI job and the commit it tested. See [Platform coverage and native CI](platform-ci-review.md#graph-dispatch-and-delivery).

## Prepare And Bootstrap

From the reviewed checkout, [select the interpreter](python-environment.md#select-the-review-interpreter)
and [start a managed run](managed-storage.md) once. In the same shell, capture
the repository and prepare the operator choices.

```sh
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/capture_scope.py" \
  --repo "$PWD" --mode baseline --output "$REVIEW_PROOF/capture.json" || exit 1
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/review_graph_starter.py" \
  baseline-release --capture "$REVIEW_PROOF/capture.json" \
  --artifact-root "$REVIEW_PROOF/validation" --output "$REVIEW_PROOF/operator.json"
```

The starter checks both `operator.json` and `operator.discovery.json` before
publishing either file. An identical retry preserves existing files. If a write
fails or is interrupted, the starter rolls back only files it just created. To
keep edited choices, use a new output stem when generating another pair.

An editor can still save through an open handle after rollback. The starter
keeps detached files under their original names in private `.rollback-*`
directories and reports the paths on failure. Look under `--artifact-root`
or, if that move was unavailable, beside `--output`. After a forced stop,
run `find "$REVIEW_PROOF" -path '*/.rollback-*/*' -print` for the layout above.
Close editors before comparing these files with the current outputs.
Save any edits under fresh names. Remove retained files manually only once
you have verified that no edits are needed.

Read the returned discovery artifact. It lists root and applicable nested
`AGENTS.md` paths, classifier-selected routers, and the catalog projection, including
`unmatched_captured_paths` outside every consulted leaf's candidate patterns.
Root instructions become global; materialization discovers nested instructions
for each leaf's owned and declared dependency paths. Inspect these instructions
for transitive required files. Declare shared guides in global `instruction_paths`
and add specialist guides in the leaf override. Each leaf keeps the global
guides, with duplicate paths removed. Discovery does not infer references from
prose. Restricted `--path` captures are rejected.
Discovery does not select semantic specialist dispositions or infer permission.

Edit `operator.json` with the authorized mode, actual environment/toolchain and
budget, applicable output policy, and executor prerequisites. The generated file
starts `review-only`, with blocked command policy and unconfirmed native tools.
Set `review-and-fix` when fixes are authorized. Supply semantic
`routing_overrides` for matched candidates and applicable contracts beyond path
matches, following the [runtime contract](runtime-contract.md#bootstrap-and-route).
Include [direct specialists](../../repo-review/references/check-routing.md#surface-matrix)
under `review-graph` even when discovery lists no separate language router.
All applicable leaves remain required. Inspect `just ci` and nested recipes
before allowing the exact command.

```sh
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/review_graph_bootstrap.py" \
  --helper-version "$RRT_VERSION" \
  --capture "$REVIEW_PROOF/capture.json" --starter-config "$REVIEW_PROOF/operator.json" \
  --output "$REVIEW_PROOF/bootstrap.json"
```

Bootstrap derives release readiness, baseline scope, exact source and validation
identities, repository working directory, and recapture command. It runs read-only
preflight before returning a materialization command. Follow that command and its
scheduler continuation. Neither preparation nor bootstrap runs the gate or starts
workers. Preflight blockers remain saved; use the returned preflight retry command
for executor-only corrections. For planning changes, follow the
[new plan recovery steps](bootstrap-starter.md#preflight-and-handoff).

## Assess Captured Paths

Whole-repository baseline planning separately compares captured files with selected
or exactly reused leaf audit surfaces. Routers, validators, independent review,
synthesis, instruction reads and other context do not establish owned coverage.
The compact bootstrap receipt exposes `captured_path_inventory_reference`, its
digest and captured/unassigned/unassessed counts, even when dispatch is blocked.
Read that sidecar before fanout. It contains the complete
`unassigned_captured_paths`, `unassessed_captured_paths`, and recorded dispositions.
Candidate matches are discovery hints; the inventory uses actual semantic routing
decisions. Zero unresolved specialist candidates can still leave unassessed files.

For each unassessed path, either extend an applicable leaf's `review_surface` with
the material contract, or add a reasoned `captured_path_dispositions` entry to the
operator choices (or general planning input):

```json
[
  {
    "paths": ["config/release-policy.txt"],
    "disposition": "dependency",
    "reason": "Context for the selected tooling audit's release command contract",
    "catalog_ids": ["repo.tooling"]
  },
  {
    "paths": ["archive/retired-platform.txt"],
    "disposition": "archive",
    "reason": "Inspected as retained history; no current support promise or active references",
    "catalog_ids": []
  }
]
```

`dependency` requires selected or exactly reused audit catalog IDs; dispatch makes
these required context reads without claiming them as owned. Record actual reads and their unit
dependencies in the normal evidence. Verified inherited dependencies need not be
read again solely because of this declaration when only unrelated units need recheck.
Newly declared context without prior read evidence requires a fresh leaf review.
`historical` and `archive` require explicit classification; directory names alone
do not justify either. `user-excluded` requires an actual user scope exclusion,
retained as a report limitation. These three dispositions use empty `catalog_ids`.
Do not classify an active material contract as context or history to clear the gate.

Every path must be captured, unique across dispositions, and outside audit ownership.
Remove a disposition when adding that path to owned scope. Bootstrap blocks until
`unassessed_captured_paths` is empty; non-owned assessed paths remain visible in
`unassigned_captured_paths`. This checks accounting, not the truth of semantic
judgments or the completeness of instruction/dependency inspection. New source
states and changed routing require reassessment and a new immutable plan.

## Repository Effects And External Artifacts

| Operator field | Valid shape | Meaning |
| --- | --- | --- |
| `ignored_outputs` | `[{"path": ".pytest_cache", "kind": "cache"}]` | Repository-relative effects; planning verifies tracked ignore rules. |
| `external_artifacts` | `[{"path": "/absolute/managed/run/proof/validation/python-cache", "kind": "cache"}]` | Absolute outputs within the existing `artifact_root`. |
| `artifact_root` | `"/absolute/managed/run/proof/validation"` | Use the managed validation directory. Execution stays in the checkout. |

The starter maps only `ignored_outputs` into repository-relative
`expected_workspace_effects`. Both groups become `allowed_artifacts` with their
appropriate repository status. Absolute paths in `ignored_outputs` fail with
the exact field and replacement shape. JSON paths are literal; shell variables
are not expanded. Roots cannot overlap the repository, including through symlinks.

The generated gate declares `UV_CACHE_DIR` at `artifact_root/uv-cache`,
`XDG_CACHE_HOME` at `artifact_root/xdg-cache` for nested tools such as zizmor,
and its log at `artifact_root/ci.log`. See
[cache planning and recovery](validation-preflight.md#private-caches). Examples for
other Python outputs depend on the inspected recipe:

- Repository `.venv` is a build output; `.pytest_cache` and concrete
  `package/__pycache__` directories are repository caches when actually created
  and ignored by tracked rules.
- If the recipe already uses `PYTHONPYCACHEPREFIX` or a pytest `cache_dir` outside
  the repository, declare those concrete paths in `external_artifacts`.
- Declarations do not redirect command outputs. Use general bootstrap `--input`
  when configuring additional command/environment overrides. Preserve existing
  pytest arguments and the exact command identity.

## Launch And Model Requirements

Materialization and scheduling receipts return `launch_manifest_reference` for a
digest-bound immutable JSON artifact; default stdout omits inline launch inventories.
Its `nodes` contain node ID, exact leaf skill and path, mode/result contract,
execution-view path/digest, and execution location, plus applicable executor,
timing, model, and validator compile requirements. Continuation paths are alongside
them. Read this manifest to launch scheduled nodes. Materialized nodes still need dependency-ready scheduling
before launch. Complete schemas and handoff catalogs stay behind the execution views.

For an explicitly requested model, pass `schedule-ready --worker-requirements`
with a JSON array using current node IDs, for example:

```json
[{"node_id": "audit-008", "model": "gpt-6-astra", "reason": "Maintainer requested Astra for this scientific judgment."}]
```

Set requirements before the first coordinator reservation. The scheduler retains
them in subsequent scheduling inputs and launch manifests, excludes those nodes
from the coordinator lane, and blocks exhausted creation fallback. The launcher
must honor the explicit model; scheduling does not attest to which model ran.
Repair graphs have new node IDs: supply their requirements before scheduling.

## Repair Continuation

During the initial broad audits, use [contract coverage units](coverage-partitioning.md)
where inspected dependencies establish independence. Whole-audit judgments and
uncertain dependencies remain conservative. A shared packet or historical report
does not authorize inherited coverage. Bounded source excerpts retain their existing
completeness flags; section indexing does not establish a semantic contract boundary.

`review-control begin-repair` exposes `validation_reconciliation` before editing.
Use `reconcile-validation-requirements` to expand late citations, package, security,
or experiment obligations on the current source state before repair replanning.
Carry the resulting obligations into the repair template. Source-only rebinding
does not rerun source judgments; changed execution contracts retain their existing
reassessment/recheck rules. Read the repair receipt's `coverage_continuation`, then
each replacement execution view before launching. Only bound `coverage_reuse`
permits affected-path inspection with inherited findings, validation and handoffs.

Completed rechecks can be origins for later affected verification: the compiler
replays their complete inheritance chain, keeps fresh reads distinct from inherited
paths, and conservatively groups the freshly reviewed surface. Original artifacts
and external runtime dependencies remain bound. Missing, changed or uncertain inputs
still require inspection; no sealed dependency partition is narrowed retroactively.

For a confirmed defect found during affected verification in an already repaired
file, use the [single verification follow-up](repair-validation.md#one-verification-follow-up)
inside the same batch. Expanded work or another follow-up uses the ordinary budget.

## Fixture And Accounting

Run the regression from the dotfiles checkout.

```sh
just test-python tests/skills/review-graph/test_review_graph_baseline_release.py -q -s
```

The fixture prepares a real unrestricted baseline capture, performs bootstrap and
preflight, materializes the selected leaves, and completes their scripted initial
audit evidence. It batches scientific/tooling repairs, exercises external skill
and dispatch dependencies, tests instruction changes, and checks the first repair
and its bounded verification follow-up. Judgments are scripted protocol fixtures;
they do not establish review quality or mathematical validity.

Receipts measure preparation operations and serialized outputs, bootstrap operations
and capture/operator/generated-input bytes, plus launch-manifest and full dispatch
bytes. The documented path through materialization uses four CLI invocations:
capture, prepare, bootstrap (including preflight), and materialize. Count scheduling,
retries, actual review/model work, and command execution separately. Provider tokens
and cost remain unknown; serialized sizes and retained counts do not prove savings.
