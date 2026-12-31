# Validation Preflight

Before fanout, run `preflight-validation --input <preflight.json> --output <report.json>`.
Supply `plan`, an existing absolute `repository_root`, `cache_paths`, and
`command_policy` entries: exact `command`, `disposition` (`allowed`/`blocked`),
and `reason`. Inspect nested recipes and fixtures against user restrictions;
omitted commands are unreviewed.

For a continuation with completed DOI checks, include a `continuation` object
with its `dispatches_path` and `journal_path`. Preflight verifies the accepted
evidence against the plan and saved report bytes. Every new DOI check still
requires a fresh destination.

At planning, `working_directories` such as `.` or `tests` resolve against the
explicit absolute repository root before coalescing or hashing. They never
depend on the caller's current directory. Commands and directories remain
positional pairs, including absolute paths containing spaces. Preflight and
timing preparation both require the resulting absolute directories to exist;
neither executes the checks. Legacy relative dispatches are blocked with their
absolute replacement path instead of being reported ready. Normalize in the
planning input before materializing a new plan; do not edit an existing dispatch
or its identity in place.

For each executable unit, supply `execution_prerequisites` with `node_id`,
explicit host `executables` including nested tools, `native_available`, and a concrete
`reason`. The runtime checks executable discovery and working directories;
the native-environment observation comes from the coordinator. An omitted
prerequisite remains uninspected and blocks execution readiness. These checks
describe the current executor; they cannot certify a different sandbox's
permissions or toolchain. See the `preflight-validation` definition in
[operation schemas](schemas/runtime-operation-inputs.schema.json).

Declare a required permission mode in the validation requirement's `features`
as `executor-permissions=require_escalated` or `executor-permissions=use_default`.
This reserved feature is parsed, coalesced, and digest-bound with the environment;
omitting it preserves legacy default-executor identities. The runtime projects
it to `executor_requirements.sandbox_permissions` in dispatches, launch manifests,
inline `next-ready` handoffs, and preflight results. Set each prerequisite's `sandbox_permissions` to the
selected execution-tool mode; a mismatch blocks readiness. Missing selections
default to `use_default`. A preflight observation does not grant escalation:
the worker must apply the tool setting and honor its approval result.

For inspected `uv run --locked` commands, including nested Just recipes, use
the validated prerequisite template in
[operation examples](runtime-operation-examples-v1.json#/preflight-validation).
Keep host wrappers and native tools in `executables`; declare environment tools
by name in `uv_projects`, so Python need not exist on ambient PATH:

```json
{
  "node_id": "<validation node>",
  "executables": ["just", "uv"],
  "uv_projects": [{
    "project_directory": ".",
    "environment_path": ".venv",
    "executables": ["python", "pytest"]
  }],
  "native_available": true,
  "reason": "Inspected nested locked uv recipes use this existing project environment."
}
```

Adapt tool names to the inspected recipes, including native host tools such as
`cargo` where required. `project_directory` is the uv workspace root, relative
to `repository_root` or absolute. `environment_path` is the inspected effective
project environment, relative to that workspace root or absolute; copy an
explicit `UV_PROJECT_ENVIRONMENT` override here. uv defaults to `.venv` and
resolves relative overrides from the workspace root, as documented in
[uv project configuration](https://docs.astral.sh/uv/concepts/projects/config/#project-environment-path).
The runtime does not infer overrides from its own process or parse recipes.
Do not use the template for `uvx`, isolated/script environments, `--active`, or
other wrappers unless their resolution has been independently inspected and
represented through explicit executable paths.

Preflight checks TOML syntax in `pyproject.toml` and `uv.lock`, requires an integer
`version` and string `requires-python` in the lockfile, and reads `pyvenv.cfg`.
It permits workspace roots without a `[project]` table and does not validate
the full uv metadata schema. It then checks the environment's Python and declared
tools in `bin` (`Scripts` on Windows), checking each repeated tool name only once.
It always requires the environment interpreter, including for console tools;
it never substitutes ambient Python or an ambient tool for a missing environment
executable. If recipes set `UV_PYTHON` or `--python` to a path, supply that path
as optional `configured_python` (relative to `project_directory` or absolute).
It must be executable and resolve to the existing environment interpreter;
missing paths or differing interpreters block readiness. Resolve version/name
selectors separately before using this path-only template.

The report's per-unit `executor_observations` separates host discovery from
uv project paths, resolved executables, and interpreter selection. Missing or
malformed metadata, missing environments, and broken/non-executable Python or
tools produce execution blockers. These observations establish discovery only;
they do not certify lock freshness, interpreter versions, installed dependency
consistency, or a later sync's success. Do not run uv, sync, download, or launch
validation to obtain this prerequisite evidence. Native availability, command
policy, cache observations, and hosted obligations remain separate checks.

## Child Processes

Keep the repository launcher, including `uv run --locked --no-sync` where
the test recipe uses it. An absolute virtualenv Python can import packages
while its children cannot find console scripts. An intentional standalone
launch remains available. Preflight warns about the difference and leaves
the command and previous validation results unchanged.

For a literal launch add `"child_executables": ["python", "project-cli", "semgrep"]`
and, when required, `"cache_variables": ["UV_CACHE_DIR", "XDG_CACHE_HOME"]`
to the unit's `execution_prerequisites` entry. Declare only actual requirements.
Each command must satisfy them. The read-only check accounts for literal
`env` settings, the working directory, inherited search paths and the matching
declared uv project. Project scripts cannot verify children of `uv tool run`,
`uvx`, isolated runs (including `UV_ISOLATED=1`), or implicit scripts such as
`uv run check.py` that can select inline dependencies. Preflight still checks
literal output paths for these launches. Declare nested recipe tools in
`uv_projects` when the launcher is inside a recipe. Inspect opaque wrappers
separately.

Missing children and inaccessible or unset required caches block launch.
The compact receipt lists their names. The saved report records per-command
`executor_observations.launches` without exporting the search path. Cache
access describes host permissions. The executor's sandbox and output grants
still apply.

## Output And Cache Access

The read-only report checks obligations, caches, and effect paths without
executing commands or certifying sandbox write access. Missing permitted outputs
are recorded as absent without creating them. `allowed_artifacts` grants output
permission; required outputs belong in `expected_evidence`. An explicit artifact
digest additionally requires that identity. With a trusted repository root,
planning rejects non-ignored workspace effects outside isolated execution before
materialization. Effect paths may contain spaces; prose must not replace paths.

## Private Caches

General bootstrap (`--input`) and the compact `preflight-validation` receipt
show `validation_warnings` by node. The full preflight report lists each
unit's `warnings` alongside its blockers. Check these even when status is
`ready`. A cache accessible to the coordinator can still be outside the
validator's directory grants. Neither `cache_paths` nor the `environment`
description grants access or configures the process.

The check recognizes literal assignments, direct uv cache options and the
combined redirect below. It cannot establish what a wrapper writes. Inspect
nested recipes, overrides and program-managed logs separately. For example,
online zizmor can need `$XDG_CACHE_HOME/zizmor/tmp` independently of uv.
For a new plan, use fresh private outputs. Never grant the user's cache or home directory.
Use separate private cache directories for sequential validators when feasible.
Planning and preflight flag cache grants that overlap another unit's writable
directory, including nested roots. Even with `UV_LINK_MODE=copy`, uv can create
hard links inside its own cache.

### General Planning Example

For a branch whose baseline is a single early `just check` running
`uv lock --check`, merge these fields into the general routing template.
Replace `/tmp/review` everywhere with an existing, private, absolute directory
outside the checkout. Use shell quoting for each complete assignment and log
path if needed, as in the [bootstrap starter](bootstrap-starter.md).
Declare additional ignored outputs only if the inspected recipe needs them.

```json
{
  "pre_review_validation_requirement_ids": ["repository-check"],
  "validation_requirements": [{
    "requirement_id": "repository-check",
    "baseline": true,
    "requested_scope": "branch",
    "request": "Check the captured branch against the locked project",
    "authority": "operator-selected repository baseline",
    "selection_reason": "Run the required lock check before review",
    "canonical_recipe": "just check",
    "commands": ["env UV_CACHE_DIR=/tmp/review/uv-cache XDG_CACHE_HOME=/tmp/review/xdg-cache just check > /tmp/review/ci.log 2>&1"],
    "working_directories": ["."],
    "environment": "native host, UV_CACHE_DIR=/tmp/review/uv-cache, XDG_CACHE_HOME=/tmp/review/xdg-cache",
    "toolchain": "just and uv",
    "platform": "POSIX",
    "features": [],
    "artifact_owner": "repository-check",
    "mutation_lock": "serial repository check",
    "mutation_classification": "private caches and log only",
    "expected_evidence": "just check exit status, elapsed time and combined output in /tmp/review/ci.log",
    "elapsed_time_budget": "300s",
    "dependency_policy": "stop-on-failure",
    "execution_strategy": "sequential",
    "independence_basis": "one repository gate",
    "meaningful_skips": [],
    "isolation_root": "/tmp/review",
    "requires_isolation": false,
    "allowed_artifacts": [
      {"path": "/tmp/review/uv-cache", "kind": "cache", "repository_status": "outside-repository"},
      {"path": "/tmp/review/xdg-cache", "kind": "cache", "repository_status": "outside-repository"},
      {"path": "/tmp/review/ci.log", "kind": "log", "repository_status": "outside-repository"}
    ]
  }]
}
```

Run preflight with the saved plan, the resulting node ID, both absolute
cache directories in `cache_paths` and the exact redirected command in
`command_policy`. The [policy example](runtime-operation-examples-v1.json#/preflight-validation)
starts blocked. Mark it `allowed` only after checking the recipe and authorization.
List `env`, `just` and `uv` as host executables. Omit `uv_projects` for a lock
check that uses no project environment. The redirect preserves the recipe
exit status. Include the exact declared log path in the execution's
`artifact_paths` so the runtime can bind the content hash to that command.
Keep the verbatim diagnostic in the execution evidence. Under stop-on-failure,
report any unstarted commands.

For an executed permission denial, preserve the original log, captures,
workspace snapshots, timing receipt, compiled evidence and journal. A receipt
or copied error cannot replace a missing bound log. Keep the early gate held.
[Execution recovery](state-transitions.md) requires a single failed command
and an authorized change in executor permission mode. Changing only the
cache path or environment description cannot qualify. Never retrofit evidence
or retry a started check through launch recovery.

### Semgrep Report Directories

Inspect the effective recipe with `just --show semgrep` and follow nested calls
from aggregate recipes. For a literal Just invocation, `validation_guidance`
reminds the planner to inspect these calls. Keep aggregate checks separate from
independent commands so a failure has a single command and a bound log.

For example, a recipe may run
`uv run --locked --group dev research-repo-tools semgrep scan --include '*.py'`.
Check the consumer root, working directory and any `--output` override.
RRT defaults to `target/security/semgrep` under the consumer root, independently
of `CARGO_TARGET_DIR`. It also writes `target/security/semgrep.attempt.json`,
temporary marker files and staging directories **beside** the report directory.
An exact marker grant plus a grant for the final report directory misses those
temporary siblings. Preflight warns about uncovered parents for recognized
direct scans. It never adds grants.

If `target/security` is ignored, exclusive to this scan and free of retained
evidence, add this directory to the unit's `allowed_artifacts` alongside the
private caches and separate log from the example above.

```json
{"path": "target/security", "kind": "build", "repository_status": "ignored"}
```

Keep the grant narrower than `target`. If that parent contains other evidence,
plan an authorized scan with `--output /tmp/review/security/semgrep` and grant
only its dedicated external parent under the approved isolation root.

```json
{"path": "/tmp/review/security", "kind": "build", "repository_status": "outside-repository"}
```

Keep the recipe's full input selection and check reports against the same
destination. Preserve any prior failure and log. Changing a destination
requires a new plan.

### Existing Outputs

For local commands, preflight checks the planned output paths with the same
read-only inspection used at launch. A hard-linked file in an existing build
tree blocks that grant. Choose a fresh output directory, such as a dedicated
`CARGO_TARGET_DIR` for Cargo, and declare the matching directory in the plan.
Keep the original cache intact. The launcher checks again before execution.

Before reserving the next validator, `next-ready` rechecks directory grants
overlapping accepted validators' outputs. An unsafe tree appears in
`waiting` with a `preflight_blocker` and the affected path. `schedule-ready`
persists the hold in `preflight_blocked_nodes` without starting a timed attempt.
Keep the first validator's accepted evidence. Removing the hold while the
directory is unsafe triggers the same check again.

For sequential validators and verification follow-ups the original gate binds
its command, environment and cache paths. Only eligible terminal log redirects
can change destination. Preserve earlier logs, reports, receipts and snapshots
outside active write grants. Never clear or move user or shared caches.

To recover a disposable cache, keep the original directory at the same
approved path. The [managed store](managed-storage.md) checks its device and
inode even when the path is unchanged.

1. Hold the run's lease and stop all cache users. Confirm the directory is
   private, unaliased, owned by this run and free of retained evidence.
2. Create a fresh private archive directory on the same filesystem outside
   the checkout, managed store and all live write grants. Rename each
   top-level entry into it, including hidden entries. Move links intact
   without following them. Never replace the cache directory or overwrite
   an archived entry.
3. Verify the original directory is empty and its identity unchanged, then
   rerun preflight with the unchanged gate. If a move fails or ownership or
   preservation is uncertain, retain both locations and keep the gate blocked.

## Cargo Output Relocation

If the maintainer disallows a planned external Cargo build directory before
timing preparation, stop dispatch and wait for all workers. Verify that the
source is unchanged, the checkout has a tracked ignore rule for `target/`,
and both output locations are safe, disposable and exclusive. Inspect nested
recipes for overrides, undeclared writes and isolation requirements.

Use [validation reconciliation](state-transitions.md) with the current
`plan`, `source_state`, any `external_metadata_transitions`, a fresh private
`artifact_store` and `build_directory_change`. Supply its fields as follows.

- Set `node_id` to the required validator, `from` to its absolute external
  build grant and `to` to `target`. Record the specific `maintainer_decision`.
  Confirm `exclusive: true` and `quiescent: true` only after checking both.
- Supply `command_policy` with the exact blocked command and its reason,
  then the allowed replacement and reason. Change only the leading literal
  `CARGO_TARGET_DIR` assignment to the absolute checkout `target` path.
  Keep the command, flags, log redirect, environment and toolchain intact.
- Include the inspected `execution_prerequisites` and `cache_paths` used for
  preflight. Add `reinspect_node_ids` for audits whose conclusions depend
  indirectly on the old location. Direct mentions of the path or variable
  already trigger reinspection.

This transition accepts one command at the checkout root with an exclusive
mutation lock, no required isolation and no earlier attempt, observation or
timing preparation. Keep other changes separate. On `relocated` follow the
new dispatch, journal and lifecycle. The history preserves the original
plan, capture, dispatches, journal and both preflight results. Retained audit
requirements identify the old and new validation digests. Only the replacement
execution can supply the required result. Rerun affected audits and any
independent review ordered after them before synthesis. Earlier findings
remain in delivery history and require reconciliation even when a fresh
review reports no findings.

Relocation verifies retained evidence, migrates the journal and stages the
replacement before reserving the original timing and scheduling paths.
If preparation fails before either reservation, correct the cause and retry
with a fresh artifact store. If publication is interrupted after reservation,
retry the identical
request with the same capture, journal, dispatches and artifact store.
Keep the reservation files in place and wait for the complete continuation
before launching the replacement.

## Other Blockers

Configuration errors and execution blockers remain separate from repository
findings. Resolve blockers or preserve blocked evidence and continue independent
authorized audits. The preflight report is not validation evidence and cannot
make a failed or blocked attempt pass. Keep its report beside the immutable
attempt and follow the runtime's continuation configuration after recovery.

A native macOS Taplo `system-configuration` NULL-object panic can occur after
successful managed-toolchain preflight. Follow the
[diagnostic and approved retry procedure](../../review-validator/references/macos-taplo-sandbox.md):
preserve the failed execution and classify infrastructure separately from TOML
syntax. Preflight success grants no permission to retry outside the sandbox.

For an unstarted grouped/mixed validator blocked by preflight, add
`preflight_blocked_nodes: [{"node_id": "<validator node>", "reason": "<concrete preflight blocker>"}]`
to `schedule-ready`. This holds execution without reserving a worker or taking
the serial lane, so authorized audits can continue unless a planned
[early validation barrier](repair-validation.md) holds them. Do not put a held validator
in `reserved_node_ids`, append `in-flight`, or claim validation evidence.
The compact receipt and `schedule_input_path` preserve the hold and reason.
After resolving the blocker and rerunning preflight, explicitly remove that
entry from a new scheduling request. The validator then becomes eligible;
dependent synthesis and final proof still require its accepted evidence.
Already-started or compiled blocked attempts use the recovery workflow in
[state transitions](state-transitions.md).
