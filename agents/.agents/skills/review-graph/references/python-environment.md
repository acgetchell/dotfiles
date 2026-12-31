# Review Graph Python Environment

Run the graph coordinator on macOS or Linux with Python 3.15 or newer and the published
[research-repo-tools](https://pypi.org/project/research-repo-tools/) package.
It uses POSIX file locks and directory synchronization to protect review artifacts.
On Windows, the [standalone validation timing helper](../../review-validator/references/execution-timing.md)
accepts Windows paths and runs the specified command in its working directory.

## Select the review interpreter

For an installed skill, use the persistent helper prepared by
`just skills-helper-setup` in dotfiles or by the `linux-cloud` profile.
`bin/linux-review.sh setup` alone prepares the tooling environment and
skill links. It still needs the separate helper setup.

Start in the physical root of the reviewed checkout, even if it has no Python
project files. Keep the installation's directory overrides. For a custom helper
set `REVIEW_PYTHON` to its absolute `bin/python` path, preserving the virtual
environment symlink. The standard library pin query uses that interpreter,
then the profile's private Python if no helper was specified, then uv discovery.

```sh
SKILLS_ROOT="${SKILLS_ROOT:-${DOTFILES_REVIEW_SKILLS_DIR:-$HOME/.agents/skills}}"
GRAPH_SCRIPTS="$SKILLS_ROOT/review-graph/scripts"
REVIEW_PREFIX="${DOTFILES_REVIEW_PREFIX:-$HOME/.local/share/dotfiles-review}"
if [ -x "${REVIEW_PYTHON:-}" ]; then
  PIN_PYTHON="$REVIEW_PYTHON"
elif [ -x "$REVIEW_PREFIX/venv/bin/python" ]; then
  PIN_PYTHON="$REVIEW_PREFIX/venv/bin/python"
else
  PIN_PYTHON="$(uv python find --system --no-project --no-config --no-python-downloads 3.15)" || exit 1
fi
RRT_VERSION="$("$PIN_PYTHON" -I -S "$GRAPH_SCRIPTS/review_graph_environment.py" --print-helper-version)" || exit 1
PARSER_PIN='markdown-it-py==4.4.0'
PARSER_VERSION="${PARSER_PIN#*==}"
REVIEW_PYTHON="${REVIEW_PYTHON:-$REVIEW_PREFIX/helper-$RRT_VERSION-markdown-it-$PARSER_VERSION/bin/python}"
if ! "$REVIEW_PYTHON" -E -s "$GRAPH_SCRIPTS/review_graph_environment.py" \
  --repository "$PWD" --helper-version "$RRT_VERSION" --markdown-version "$PARSER_VERSION"; then
  unset REVIEW_PYTHON
  printf '%s\n' 'Stop here. Prepare the helper and repeat this probe.' >&2
fi
```

The probe clears `REVIEW_PYTHON` on failure and keeps `PIN_PYTHON` and
`RRT_VERSION` available in the same shell. Resolve the missing or incompatible helper before
[starting the managed run](managed-storage.md). With setup authorization,
prepare it from dotfiles or use the [external environment setup](#preplan-a-runner-for-consumer-manifest-repairs)
below and repeat the probe. Do not modify the reviewed project to run the graph.
Keep this interpreter, the selected pins, skills path and RRT home for the
entire run, including storage and resume. Use the receipt's exact commands
after bootstrap. The examples assume this isolated helper. For the default
`bootstrap.json`, its retained runtime is
`RUNTIME="$REVIEW_PROOF/bootstrap.runtime/skills/review-graph/scripts/review_graph_runtime.py"`.
Use the actual output stem for other bundles.

## Consumer-owned Python environments

When repository policy instead requires a locked consumer runner, use the
approved wrapper for the examples, omit the isolated helper version argument
and supply the runner policy below at bootstrap. Keep using that wrapper
for store operations. Only add tooling dependencies for an explicitly
authorized project setup. Follow its migration recipes and check the Python
selector and requirement first. Markdown scope capture uses `markdown-it-py`
to recognize CommonMark fences.

```sh
uv add --group dev "research-repo-tools==$RRT_VERSION" 'markdown-it-py==4.4.0'
uv run --locked python "$SKILLS_ROOT/review-graph/scripts/capture_scope.py" --help
```

## Runtime requirements

The graph checks the installed RRT interfaces for archive paths and limits,
managed storage, evidence, Git inspection, processes and release tags.
The origin probe verifies package identity and checks the interfaces for
the requested version. It requires the Markdown parser from RRT 0.3.0
and the cleanup interface from 0.3.8. New captures and bootstrap always
require the current APIs.
Use the dispatched `artifact_read_command` with `archive-list <captured-path>`
for a TAR or ZIP inventory. The reader verifies the captured blob and never
extracts members. RRT's `ArchiveLimits` allow 256 MiB stored, 1 GiB expanded,
and 100,000 members. TAR expansion includes headers and padding. ZIP checks
the directory, local headers, member sizes, streams and checksums. It accepts
single-disk stored or deflated regular files and directories with unambiguous
names. Links, encrypted members, data descriptors, ZIP64 and conflicting
paths fail inspection. Unsupported, malformed and over-limit inputs remain
ineligible for reuse.

For a removed regular Git blob, the reader verifies the full object ID and
displays up to 64 KiB of the original bytes. Larger objects produce a base64
prefix with `truncated: true` and `total_bytes`. While truncated, append
`removed-blob --offset <next_offset> -- <path>` to the same bound command.
Decode each base64 chunk and join the bytes in offset order before decoding
UTF-8. Log each command. Each proof binds the offset and byte count to the
same captured comparison and mode. The reader and compiler verify the whole
blob on every request. Record any remaining gaps.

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
selector, use the installed isolated helper above. If provisioning a separate
helper, set `PROOF_STORE` to an approved persistent directory outside the
checkout with an unused `helper` path. It must survive run cleanup.

```sh
(
  set -eu
  unset VIRTUAL_ENV CONDA_PREFIX UV_PROJECT_ENVIRONMENT UV_PYTHON UV_PROJECT \
    UV_WORKING_DIR UV_CONFIG_FILE UV_SYSTEM_PYTHON UV_TARGET UV_PREFIX UV_OVERRIDE \
    PYTHONHOME PYTHONPATH
  export UV_CACHE_DIR="$PROOF_STORE/helper-cache"
  uv venv --no-project --no-config --python 3.15 "$PROOF_STORE/helper"
  uv pip install --no-config --python "$PROOF_STORE/helper/bin/python" \
    --link-mode copy "research-repo-tools==$RRT_VERSION" 'markdown-it-py==4.4.0'
) || exit 1
REVIEW_PYTHON="$PROOF_STORE/helper/bin/python"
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
RRT_VERSION="$("$PIN_PYTHON" -I -S "$DOTFILES_ROOT/scripts/rrt_release.py" version)" || exit 1
UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT="$PROOF_STORE/helper" uv sync --locked \
  --project "$DOTFILES_ROOT" --only-group tooling --no-default-groups --link-mode copy
```

Before creating a snapshot, bootstrap verifies the package import against its
installed distribution's SHA-256 RECORD and rejects editable or shadowed imports.
`--helper-version` additionally requires the exact version, a virtual environment
outside the consumer, and Python `-E -s`. It retains the invocation path,
environment prefix, package location, version, and RECORD digest in the hashed
`python-origin.json` resource. Origin failures leave no new frozen runtime or
dispatch command. After setup repeat the [probe](#select-the-review-interpreter)
with the selected `REVIEW_PYTHON`, then follow the
[branch starter](bootstrap-starter.md) or [baseline starter](baseline-release.md).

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
