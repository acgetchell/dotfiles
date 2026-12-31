# Branch Bootstrap Starter

For whole-repository release readiness, use the
[baseline-release preset](baseline-release.md), including instruction discovery,
separate artifact declarations, compact launch manifests, and repair continuation.

Use `review_graph_bootstrap.py --starter-config` for a branch review whose
repository gate is `just ci` on a POSIX executor. It expands the
[operator choices](bootstrap-starter-v1.json) into the complete public
[planning input](schemas/planning-input.schema.json), plans the graph, and
runs read-only validation preflight in one invocation. Use general `--input`
for other commands, scopes, execution isolation, or multiple validation units.

## Run It

From the reviewed repository, [select the interpreter](python-environment.md#select-the-review-interpreter)
and [start a managed run](managed-storage.md) once. In the same shell,
capture the requested branch base (here `origin/main`) before routing.

```sh
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/capture_scope.py" \
  --repo "$PWD" --mode branch --base origin/main --output "$REVIEW_PROOF/capture.json" || exit 1
cp "$SKILLS_ROOT/review-graph/references/bootstrap-starter-v1.json" \
  "$REVIEW_PROOF/operator.json"
```

In `operator.json`, set `consulted_routers` from the captured surfaces and
applicable routing guides. Save `routing.json` under the proof directory with
those `consulted_routers`. From the saved capture copy `capture_mode`,
`requested_paths` and `captured_python_example_paths` (default `[]`).
Copy `captured_scope_paths` as `captured_paths`.
Inspect the projection before completing the operator choices.

```sh
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/review_graph_runtime.py" routing-projection \
  --input "$REVIEW_PROOF/routing.json" --output "$REVIEW_PROOF/projection.json"
```

Complete `operator.json` before bootstrap.

- Set `artifact_root` to the absolute path of the existing `validation` directory.
  JSON paths are literal; `$HOME`, shell variables, and `~` are not expanded.
- Record the authorized review mode, consulted routers, applicable instruction
  paths, execution profile, environment, toolchain, platform, features, and budget.
  Supply semantic `routing_overrides` for every matched specialist (including justified
  `not-applicable`) and for applicable contracts beyond path matches. Missing
  assessments fail planning with the unresolved catalog IDs.
- List concrete repository-relative `ignored_outputs` with their artifact kinds.
  The example's Python directories are illustrative; inspect the recipe's actual
  outputs, including nested caches and source-adjacent intermediates. Planning
  verifies each against tracked repository ignore rules.
- For coverage directories that retain failed runs, declare each current file
  as a `coverage-product`, for example
  `{"path": "coverage/cobertura.xml", "kind": "coverage-product"}` and
  `{"path": "coverage/.coverage", "kind": "coverage-product"}`. Use a
  dedicated output directory and omit the enclosing directory from the
  allowed outputs. The validator streams each product's SHA-256 and checks
  retained entries recursively by name and filesystem metadata. Repository
  ignore rules can cover individual products in a directory containing
  tracked or untracked siblings. Validation can create missing directories
  needed for declared products and must preserve existing siblings. Historical
  payload bytes are never opened. An unexpected creation, removal, or
  metadata change in that inventory fails the workspace audit.
- Inspect `just ci`, its nested recipes, and test fixtures against the task's
  restrictions. Set `command_policy.disposition` to `allowed` only when that
  exact gate is authorized, and record why. This preset permits declared outputs
  but no source or Git mutation. A fixture that mutates Git can still violate
  a task-wide restriction even if it uses a temporary repository.
- Adapt host `executables`, optional `uv_projects`, and `native_available` to
  the observed executor. For a Cargo-only gate, remove the sample Python
  outputs, uv project and unused executables. Declare the gate's actual tools
  and [build outputs](managed-storage.md). The example starts blocked and
  native availability is unconfirmed. See [preflight](validation-preflight.md)
  for uv environment paths.
- Prefer the repository's existing test launcher. For custom Python commands
  use general planning and [declare child commands and caches](validation-preflight.md#child-processes).
  A successful diagnostic rerun leaves the original validation result intact.
- Select `execution_prerequisites.sandbox_permissions`: `use_default` (also the
  omission default) or `require_escalated`. It must match the requirement's
  `executor-permissions=require_escalated` feature when present. This selects
  the executor mode; the execution tool still owns the approval decision.

Bootstrap uses the same capture and helper. It leaves Git unchanged and
does not run `just ci`, install tools or start workers.

```sh
"$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/review_graph_bootstrap.py" \
  --helper-version "$RRT_VERSION" \
  --capture "$REVIEW_PROOF/capture.json" \
  --starter-config "$REVIEW_PROOF/operator.json" \
  --output "$REVIEW_PROOF/bootstrap.json"
```

The starter derives scope and validation fingerprints, captured paths, the
recapture command, repository working directory, and concrete change target
from the capture. The planner still owns routing, independent review, and node
identities. It supplies `baseline: true` and `requested_scope: branch`; baseline
identifies the repository gate without broadening review scope.

The branch comparison uses the captured merge base and original path
restrictions. When changes span multiple Git sides, the command shows committed,
staged, and unstaged diffs separately so a later edit can undo an earlier one
without hiding it. When the literal path list would push either generated command
over 4,096 characters, recapture and diff read `requested_paths` from the
original capture and verify its SHA-256 digest. Keep that capture at its
recorded path through repair and handoff. If it moves or the selectors
change, restore the original file before retrying.

The independent dispatch lists every planned file, including
untracked files that need direct inspection. If installed user guidance also
applies, add `--user-instruction "$HOME/.agents/AGENTS.md"` at bootstrap.
See [required instruction corpora](instruction-corpora.md).

The generated command sets `UV_CACHE_DIR` to `artifact_root/uv-cache` and
`XDG_CACHE_HOME` to `artifact_root/xdg-cache`. Both are declared private caches.
Nested tools such as online zizmor can use the XDG cache independently of uv.
For custom recipes and verification follow-ups, see
[cache planning and recovery](validation-preflight.md#private-caches).
The starter redirects
stdout/stderr to `artifact_root/ci.log`, with shell-quoted paths and the original
`just ci` exit status. Confirm nested recipes honor the cache override. The gate
executes later under the existing validator protocol.

## Artifact Root Versus Execution Isolation

| Choice | Meaning |
| --- | --- |
| `isolation_root: <external directory>` | Bounds permitted external artifacts, including cache and log paths. |
| `requires_isolation: false` | Validation keeps the captured repository as its working directory; declared repository effects must be ignored. |
| `requires_isolation: true` | Validation working directories must also be absolute and under the external isolation root. Arrange the isolated source separately using general `--input`. |

The starter uses the first two rows together. Use the existing
`$REVIEW_PROOF/validation` child as the artifact root. Keep the capture,
journal and runtime outside the validator's grant. The root must remain
outside the checkout, including through symlinks. Execution stays in the
checkout even when outputs are external.

## Preflight And Handoff

Bootstrap validates the generated planning input, constructs the plan, binds
preflight policy to its exact command and node ID, and runs the existing
`preflight-validation` checks before returning `next_command`. The bundle contains
`planning_input`, `preflight_input`, `preflight_report`, and the normal immutable
materialization/lifecycle inputs. No hand-authored plan or capture placeholders
are needed.

An invalid schema, artifact contract, or missing semantic candidate decision
fails before saving a bundle. A modeled routing or execution blocker saves the
bundle for inspection, returns exit code 2,
sets receipt `dispatch_allowed: false`, and leaves `next_command` null. Resolve
planning choices and bootstrap to a new output path. For preflight-only changes
to `command_policy` or `execution_prerequisites`, edit the operator file and run
the receipt's `preflight_retry_command` (`--resume-from <saved bundle>`).
This checks the original capture, preserves the plan and materialization inputs,
and reruns only preflight into a new immutable bundle. Changing environment,
features, routing, authorization, or artifact policy requires a new bootstrap.
Check `validation_reuse_prerequisite` on each receipt. A retry reports the
current preflight observation and keeps the original plan and artifact store.

For a new plan before workers start, choose a distinct output stem. Both
`--input` and `--starter-config` use the bootstrap stem for immutable dispatch
files. For example, `revised.json` uses `revised.artifacts/` alongside the
original `bootstrap.artifacts/`. Changing only the extension reuses the stem.
Use `.json` for the bundle. Bootstrap reserves `.artifacts`, `.control` and
`.runtime` for directories, including on case-insensitive filesystems.
Changing the filename leaves validation logs and caches at the paths you
declared. Use fresh private paths for those outputs or start in a new proof
directory with its own validation root. If a store conflicts, preserve the
earlier evidence and bootstrap again with a fresh stem or directory.

Existing bundles cannot be overwritten with different contents. Full output retains the planner's own
`plan.dispatch_allowed`; executor readiness is recorded separately in
`preflight_report`. For deliberate partial progress with blocked validation,
follow the existing [preflight hold workflow](validation-preflight.md).

On success, follow the receipt's `next_command` to materialize the unchanged
dispatch contracts. Preflight is a prerequisite observation, not validation
evidence or proof of sandbox write access. Rerun it if the executor changes:

```sh
RUNTIME="$REVIEW_PROOF/bootstrap.runtime/skills/review-graph/scripts/review_graph_runtime.py"
"$REVIEW_PYTHON" -E -s "$RUNTIME" \
  preflight-validation --input "$REVIEW_PROOF/bootstrap.json" \
  --output "$REVIEW_PROOF/preflight-recheck.json"
```

Continuation operations retain their existing immutable dispatch/journal
bindings and [continuation inputs](state-transitions.md).

For grouped plans, the materialization receipt also supplies the first scheduler
command using the original bootstrap bundle. Supply only the requested fresh
capacity observation; the plan stays on disk. Follow the returned
`schedule_input_path` for later scheduling and refresh capacity with
`--worker-capacity`. Validator receipts expose their timing preparation command
and explicit shell-policy choice before worker creation. A repository-specific
Python wrapper/cache can be frozen with `--python-runner` as described in
[Python environment](python-environment.md).

## Deterministic Fixture And Accounting

From dotfiles, run the focused fixture with metrics visible:

```sh
UV_CACHE_DIR=.uv-cache uv run --locked pytest \
  agents/.agents/skills/review-graph/scripts/test_review_graph_starter.py \
  -k test_starter_bootstrap_fixture -q -s
```

The fixture reads an existing committed source fixture and tracked ignore policy
using the repository's full history. It performs no Git mutation or real CI run.
It exercises bootstrap, public schemas, preflight replay, and immutable retries;
the companion command test uses a temporary stand-in to verify quoting and a
failing exit status. Routing and proof checks remain enabled.

Each starter receipt measures actual capture/operator file bytes and compact,
sorted JSON bytes for the generated planning/preflight inputs. Its operation
count covers bootstrap and embedded preflight in one CLI invocation. Including
capture and routing projection gives three graph CLI invocations and four
protocol operations through bootstrap. Count helper setup, storage, retries,
explicit preflight rechecks and materialization separately.
Sizes depend on paths, capture size, and routing; generated bytes are not model
tokens. `model_tokens` and `provider_cost` remain null when unavailable. These
measurements establish protocol construction only, not review quality or
wall-clock savings.

A local POSIX CLI replay of this fixture measured 1,038 operator-input bytes,
56,526 capture-input bytes, 4,223 generated planning-input bytes, and 27,223
generated preflight-input bytes. Bootstrap and embedded preflight completed in
one CLI invocation; a separate invocation materialized five dispatches without
starting workers. These are observed serialized sizes for that fixture and path
layout, not a comparison of model cost or review performance.
