# Review Graph Python Environment

Run the graph coordinator on macOS or Linux with Python 3.15 or newer and the published
[research-repo-tools](https://pypi.org/project/research-repo-tools/) package.
It uses POSIX file locks and directory synchronization to protect review artifacts.
On Windows, the [standalone validation timing helper](../../review-validator/references/execution-timing.md)
accepts Windows paths and runs the specified command in its working directory.

In dotfiles, `just skills-helper-setup` reads the tooling pins from `uv.lock`
and prepares a versioned helper directory. For standalone use, set `SKILLS_ROOT`
to the installed skills directory. In the same shell as the examples, use a
trusted Python 3.15 or newer to read the RRT pin shipped with that skill copy.
The query uses only the Python standard library.

```sh
RRT_VERSION="$(python3 -I -S "$SKILLS_ROOT/review-graph/scripts/review_graph_environment.py" --print-helper-version)"
```

Markdown scope capture uses `markdown-it-py` to recognize CommonMark fences. Consuming repositories
can declare both tooling dependencies in an environment supporting Python
3.15. Use the consumer's migration recipes when upgrading an existing pin;
reconcile its Python selector and requirement before adding the dependency:

```sh
uv add --group dev "research-repo-tools==$RRT_VERSION" 'markdown-it-py==4.3.0'
uv run --locked python "$SKILLS_ROOT/review-graph/scripts/capture_scope.py" --help
```

For a repository without those dependencies, supply them for the invocation:

```sh
uv run --python 3.15 --with "research-repo-tools==$RRT_VERSION" --with 'markdown-it-py==4.3.0' \
  python "$SKILLS_ROOT/review-graph/scripts/review_graph_runtime.py" --help
```

The graph uses the `archives`, `evidence`, `git_inspect`, `process`, and `release_tags`
modules from `research_repo_tools`.
The artifact reader uses RRT's `ArchiveLimits` for captured TAR listings and
Cargo archives. The defaults allow 256 MiB stored, 1 GiB expanded, and 100,000
members. Expanded bytes include TAR headers and padding. An over-limit read
returns a diagnostic and remains ineligible for reuse.

For a removed regular Git blob, the reader verifies the full object ID and
displays up to 64 KiB of the original bytes. Larger objects produce a base64
prefix with `truncated: true` and `total_bytes`. Record the display limit when
it prevents a complete inspection. Compiler replay verifies the full object
against its comparison commit and mode without rendering the prefix.

Capture, bootstrap, and the helper probe check these APIs before setup or fanout;
an incompatible helper reports the documented replacement pin. Create a new
helper before a new run; never upgrade an existing frozen run in place.
Graph-specific JSON encoding,
algorithm-prefixed identities, streaming scope fingerprints, journals, and
immutable publication remain graph-owned contracts. Shared JSON serialization
has a different byte format and cannot replace existing signed identities.

By default, generated capture and publication commands retain the executing
Python path without resolving its symlinks. For a repository that requires a
wrapper, supply `--python-runner <operator-runner.json>` to bootstrap. Its exact
shape is:

```json
{
  "argv": ["/absolute/path/to/uv", "run", "--no-sync", "--locked", "python"],
  "working_directory": "/absolute/repository",
  "environment": {"UV_CACHE_DIR": "/absolute/external/writable/cache"},
  "identity_files": ["/absolute/repository/pyproject.toml", "/absolute/repository/uv.lock"]
}
```

Choose the runner and approve its resources before startup. An `uv` runner needs
`run --no-sync --locked`, both project/lock identities, and an existing writable
external cache. Put `--no-sync` before the command or any option values so it is
an effective runner option. Bootstrap probes that exact runner for its interpreter identity and
freezes the invocation policy, executable identities, and lock identities.
Subsequent helpers reject changed prerequisites. Wrapper environments require
the host's `env` executable; raw interpreter mode remains available separately.
Environment names use the portable `[A-Za-z_][A-Za-z0-9_]*` grammar and values
must be NUL-free strings, so probe mappings and generated `env` arguments agree.

Every compact worker view retains `execution_context`, including the working
directory. Run its generated commands in that directory. Capture, publication,
scheduler, and timing-helper commands carry the chosen wrapper and cache without
workers reconstructing them. Keep the selected environment available throughout
the run. Unavailable resources require the normal execution-tool approval or a
blocker; never silently install dependencies or substitute another runner.

## Preplan a runner for consumer manifest repairs

When authorized work may repair `pyproject.toml`, `uv.lock`, or the Python
selector, bootstrap from a helper environment separate from the consumer. Use
an approved external proof store with a new helper directory:

```sh
(
  set -eu
  unset VIRTUAL_ENV CONDA_PREFIX UV_PROJECT_ENVIRONMENT UV_PYTHON UV_PROJECT \
    UV_WORKING_DIR UV_CONFIG_FILE UV_SYSTEM_PYTHON UV_TARGET UV_PREFIX UV_OVERRIDE \
    PYTHONHOME PYTHONPATH
  export UV_CACHE_DIR="$PROOF_STORE/helper-cache"
  uv venv --no-project --no-config --python 3.15 "$PROOF_STORE/helper"
  uv pip install --no-config --python "$PROOF_STORE/helper/bin/python" \
    --link-mode copy "research-repo-tools==$RRT_VERSION" 'markdown-it-py==4.3.0'
  "$PROOF_STORE/helper/bin/python" -E -s \
    "$SKILLS_ROOT/review-graph/scripts/capture_scope.py" \
    --repo "$PWD" --mode baseline --output "$PROOF_STORE/initial.capture.json"
  "$PROOF_STORE/helper/bin/python" -E -s \
    "$SKILLS_ROOT/review-graph/scripts/review_graph_bootstrap.py" \
    --helper-version "$RRT_VERSION" \
    --capture "$PROOF_STORE/initial.capture.json" --input "$PROOF_STORE/planning.json" \
    --output "$PROOF_STORE/bootstrap.json"
)
```

`--no-project` alone can reuse an active or discovered `.venv`, including a
same-version editable install. `uv run --isolated --no-project --with ...`
instead uses a temporary interpreter and a layered package environment; its
interpreter can disappear when the command exits. A named `uv venv` plus an
explicit `uv pip install --python` target provides the persistent environment
needed by retained commands. `--no-config` excludes consumer configuration, and
the cleared selectors prevent ambient environment and install-target choices.
Python `-E -s` excludes `PYTHONPATH`, `PYTHONHOME`, and user site packages.
See the [uv commands](https://docs.astral.sh/uv/reference/cli/) and
[environment selectors](https://docs.astral.sh/uv/reference/environment/).

For offline regression checks from a prepared dotfiles checkout, replace the
`uv pip install` step with the following command, setting `DOTFILES_ROOT` to
that checkout. This installs only its locked, published tooling dependencies
into the new helper. Set `UV_CACHE_DIR` to the cache containing those locked artifacts;
offline `uv pip install` also needs registry index metadata that locked setup
does not populate. In the same shell, read the supplier version from that
dotfiles checkout for the helper probe and bootstrap commands.

```sh
RRT_VERSION="$(python3 -I -S "$DOTFILES_ROOT/scripts/rrt_release.py" version)"
UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT="$PROOF_STORE/helper" uv sync --locked \
  --project "$DOTFILES_ROOT" --only-group tooling --no-default-groups --link-mode copy
```

Before creating a snapshot, bootstrap verifies the package import against its
installed distribution's SHA-256 RECORD and rejects editable or shadowed imports.
`--helper-version` additionally requires the exact version, a virtual environment
outside the consumer, and Python `-E -s`. It retains the invocation path,
environment prefix, package location, version, and RECORD digest in the hashed
`python-origin.json` resource. Origin failures leave no new frozen runtime or
dispatch command. After setup, a read-only probe is:

```sh
"$PROOF_STORE/helper/bin/python" -E -s \
  "$SKILLS_ROOT/review-graph/scripts/review_graph_environment.py" \
  --repository "$PWD" --helper-version "$RRT_VERSION"
```

Omit `--python-runner` to retain that helper interpreter directly. Keep its
environment available until the review finishes. The frozen runtime retains
its own package/resources and verifies the interpreter executable, version,
invocation path, and environment prefix; generated helper commands retain `-E -s`.
Two virtual environments sharing one base Python binary are not interchangeable.
For retries, use the retained interpreter and commands; do not recreate or
resynchronize the helper. Consumer manifests are source inputs, not helper runner prerequisites. A
tool-only manifest repair can use the generated capture command and normal
`advance-after-mutation` within the already authorized repair batch.

For dependency or Python changes, synchronize and verify the consumer environment
through its owning commands, update the validation template's toolchain/environment
identity, and revalidate affected obligations. The helper interpreter does not
certify the consumer environment. Preserve original captures and validation.

Choose this before bootstrap. An existing frozen uv wrapper still rejects changed
prerequisites; do not edit its manifest, replace its runner, or restart the review
to bypass that binding. For an unplanned repair blocked by that prerequisite,
retain the evidence and use the partial-delivery path in
[state transitions](state-transitions.md#external-source-edits).

If an already-started run used an editable or consumer-bound helper, preserve its
captures, snapshot, dispatches, journal, and validation results. Do not add an
isolation claim, change runners, rewrite manifests, or delete evidence. Existing
snapshots retain their original contract; this check does not retroactively
certify their origin. Report the setup/provenance limitation and affected checks
through the partial-delivery path. If an independent helper is needed to continue,
obtain authorization for a separate run and proof store, explicitly link the old
run, and revalidate affected obligations. The origin problem alone establishes
neither an incorrect semantic finding nor package corruption.
