# Shared tooling adoption

Dotfiles selects the published [research-repo-tools](https://pypi.org/project/research-repo-tools/)
release in [dependency-sources.toml](../dependency-sources.toml). This repo owns policy, machine provisioning, fixtures,
and skill protocols. See the [upstream repository](https://github.com/acgetchell/research-repo-tools).

## Evolving the shared boundary

Inspect the pinned public API and relevant upstream issues before adding a
consumer helper. Reuse a supported capability when its contract fits; retain a
small local adapter when the required behavior is still being developed. Keep
generic parsing, process and publication mechanics upstream, and keep review
protocols, scientific acceptance and repository policy with their consumer.

The [research-repo-tools v0.3.1 release](https://github.com/acgetchell/research-repo-tools/releases/tag/v0.3.1)
adds automatic supplier adoption and Gitleaks exception review. Its
[`release visibility` command](https://github.com/acgetchell/research-repo-tools/blob/v0.3.1/docs/publishing-api.md)
can verify an immutable upstream release, its required assets, and the exact
PyPI version before adoption. Retain consumer integration and native-platform
checks when replacing an adapter.

The JIT benchmark uses `evidence.fingerprint_files` for its selected regular
files. The cloud startup launcher also fingerprints source while restoring a
missing project environment. It runs on the base interpreter, so the shared
Linux and cloud fingerprint implementation uses the standard library. It binds
the parent index's gitlinks and the contents of checked-out submodules. The
[RRT path API](https://github.com/acgetchell/research-repo-tools/blob/v0.3.8/docs/files-api.md#native-path-observations)
requires an installed package and leaves Git and submodule selection to the caller.
The review graph's native Git-object identities and
reuse policy remain its own protocol contract.

## Current adoption

| Capability | Dotfiles adoption |
| --- | --- |
| Python baseline | `inherit-python = true`; shared `python check` validates the mirrors as part of CI; `python-baseline-check` remains available separately |
| Rust compiler | `inherit-rust = true` syncs the channel in the root `rust-toolchain.toml`. macOS bootstrap and Linux provisioning read that file. |
| Python migration | `shared-python-plan` previews the compatible release. An explicit version runs the target through isolated uvx. |
| File selection | Shared inventory and bounded batches for Python, Markdown, YAML, actionlint, and Semgrep |
| Python lint/type policy | Complete configured Ruff and ty checks over tracked/nonignored `.py` and `.pyi`, including fixtures; fixers retain the narrower safe scope |
| Workflow auditing | One locked Python zizmor pin and explicit persona; SHA pinning, offline local gate, required-online hosted audit, guarded SARIF upload; shared Actions allowlist and offline pin consistency checks |
| Dependency/secret scanning | Managed OSV/Gitleaks scan the lock, history and current files in CI. `security-findings` summarizes reports and `security-check-exceptions` compares policies. |
| Managed tools | RRT selects dprint, rumdl, OSV-Scanner and Gitleaks from `toolchain.binaries`. Use [the managed tool recipes](#managed-tools-and-cleanup) for provisioning, checks, upgrades and cleanup. |
| Dependency/tool updates | Shared `deps update-python --all-projects --adopt-supplier tooling` for the root environment, Homebrew uv pin reconciliation and machine-owned Cargo tools |
| Semgrep | Shared scanner, rules, and fixture runner with local path and count expectations. The scanner verifies coverage and writes JSON and SARIF. |
| Notebooks | Published inspection/advice/lint/cleanup/execution in the Jupyter skill; its consumer template prohibits dependency installs inside cells |
| Reviews | RRT runs the opt-in CodeRabbit review against verified `origin/main` by default. Dotfiles [checks file coverage](#coderabbit-coverage) across runs. |
| Review-graph helpers | Public exact-byte hashing, subprocess, and index-preserving status/diff APIs; graph serialization and immutable publication retain their protocol contracts |
| Dependabot | Reusable workflow pinned to the commit for the selected RRT release. See [the rollout guide](../.github/DEPENDABOT.md). |

## Python authority and upgrades

`just check` synchronizes the root environment and runs the early guards and
static policy checks. `just ci` adds the serialized Semgrep lane alongside the
remaining Python tests. `DOTFILES_TEST_WORKERS=0 just --jobs 1 ci`
provides the complete serial fallback. There are no managed Cargo tools here, so
the shared managed Cargo build cache does not apply to this repository.

On 9 November 2026, both recipe schedules passed on the same macOS worktree:
`just --jobs 1 ci` took 579.29 seconds and `just ci` took 556.10 seconds.
Each run retained four pytest workers and passed 2,760 tests, with two native
platform skips. These are single observations with warm tool caches on a busy
host, not a measured speedup. The Python suite remains the dominant cost.
The [validation graph and native timing record](validation-adoption.md) maps
every validator to its owner and records the completed native jobs, queue and
runner time, and dependency-cache cold/warm observations for #263.

`just release-dependency-builds` authenticates the root's source-built native
Python dependencies. `just release-dependencies` verifies the shared tooling and
scanner environment against its single declared policy and registry lock.
The obsolete Python 3.14 scanner project has been removed; no cross-interpreter
provenance support or multiple-project source-build policy is needed here.

The installed release supplies its Python requirement and development minor.
`.python-version` and dependency-only `project.requires-python` are checked mirrors.
Ruff and ty have no duplicated Python target pins. CI reads the selector; the
host's unversioned Homebrew Python is independent of the uv project environment.

Run `just shared-python-workflows-check` to verify the current Dependabot
caller against PyPI and GitHub. RRT verifies the release, resolves the tag to
a commit, checks its package version and confirms the reusable workflow
declares `workflow_call`. The ordinary `just check` compares local pins offline.

On macOS, `just update` checks for a newer compatible RRT release. If the
approval workflow would change, RRT stops before publishing that update.
Preview the change and review the workflow diff and upstream commit before
using the printed plan ID.

| Selection | Preview | Apply after review |
| --- | --- | --- |
| Latest compatible release | `just shared-python-plan` | `just shared-python-update auto PLAN_ID` |
| Exact release | `just shared-python-plan VERSION` | `just shared-python-update VERSION PLAN_ID` |

Use a fresh preview if the inputs or proposed release change. An explicit
release can also use `just shared-python-update VERSION` when no workflow edit
is needed. Use this path if the locked updater cannot run the migration.
The exact-version bootstrap runs outside the current environment.

RRT owns workflow changes. After adoption, `scripts/rrt_release.py` updates
the standalone skill helper, the guide's locked Markdown parser, current
documentation links and the bootstrap Just version. It also records an explicit version in
[dependency-sources.toml](../dependency-sources.toml). Rerun `just update`
on macOS to finish any interrupted maintenance.

The v0.1.9 adoption sets Python 3.15 as the floor. `just python-check` uses
the published `python check` pipeline: one complete inventory, then format,
lint, and strict ty checks with the first failing batch stopping the command.
`python-typecheck` uses the same shared owner. RRT's `python fix` rewrites
every Python input, including negative Semgrep fixtures. `just python-fix`
therefore uses RRT's `files run` to apply Ruff fixes and formatting to
`scripts/`, `agents/.agents/skills/`, `tests/skills/` and the root `conftest.py`.
`just python-fixture-lint` checks Python files under `tests/semgrep/` with
fixes disabled.

Both the tooling and dev groups use RRT's `python-tools` extra. With
`inherit-python-tools = true`, RRT supplies the exact Ruff, ty and pytest
versions. The timing job can still install only the locked test group.
`just tools-python-check` verifies the declarations, lock and executables.
RRT also pins `rust-just`. The macOS and Linux host installers use the
`just_version` mirror to bootstrap Just before Python setup. Cargo updates to
the host's copy leave that mirror alone. CI gets Just from the lock through
the development environment or an isolated tooling group for timing tests.

The dev group adds the `semgrep` extra and uses the published overrides for
jsonschema, MCP, tomli and wcmatch. Semgrep requires a wheel for its native
engine. The wcmatch 13.0.2 pin includes the fix for
[GHSA-5fhc-4v76-7q52](https://github.com/facelessuser/wcmatch/security/advisories/GHSA-5fhc-4v76-7q52).

`just update-python-dependencies` provisions the currently declared tools before
supplier discovery, so the updater can start with the committed compiler on a
fresh machine. It selects Homebrew uv and invokes the published
`deps update-python --all-projects --adopt-supplier tooling` command from an
isolated environment built from the locked tooling group. It checks PyPI for a
newer stable, non-yanked research-repo-tools release compatible with the declared
Python range.
An eligible release updates the supplier policy, both exact requirements (including
the Semgrep extra), the root lock and the installed environment together.
With Rust inheritance enabled, the update also reconciles the channel in
`rust-toolchain.toml` with the selected RRT release, even when RRT and Python
are already current. Review the compiler change alongside the dependency diff.
Linux `just update` provisions the committed compiler after pulling these changes.
Dotfiles owns the Rust profile and any requested components or targets.

New managed review helpers use the locked versions in a fresh directory. Notebook skill
assets are consumer templates and are never synchronized as projects.
`just python-sync` restores the locked environment. Native scan recipes and shared
fixture checks select its absolute scanner entry point. Linux provisioning
uses `DOTFILES_REVIEW_PREFIX/venv`, selected through `UV_PROJECT_ENVIRONMENT`.
Windows CI runs `semgrep check-fixtures` with the locked dev environment.
The shared runner verifies the native scanner and checks the findings against
the packaged and local fixtures. The [earlier native measurements](validation-adoption.md#native-ci-measurements)
used the previous single-fixture smoke test.
`just update-dependencies` runs `just audit` on the resulting root lock.
If this OSV scan fails, the updated files remain available for repair and
the macOS update stops before upgrading the remaining tools.

The updater skips the generated `.uv-cache/` and
`.research-repo-tools/` directories during supplier adoption. Ordinary
updates can use `just update-python-dependencies` with those caches in place.

Skill validation uses PyYAML's C safe loader when installed, with the Python
safe loader as a supported fallback. Explicit Python 3.15 lazy imports defer
CLI-only dependencies; the YAML merge marker uses a named `sentinel`, and fixed
review labels use `frozendict`. Graph JSON encoding and byte identities retain
their existing contracts. See [the adoption evaluation](python315-adoption.md)
for measurements and the limits of optional C-extension and JIT results.

The uv requirement is separate from Python inheritance. Its sole pin lives in
`[tool.uv].required-version`. The small Just bootstrap expression reads the
conventional assignment without needing Python, and `just update-uv` reconciles
it through the shared owner-aware updater. No local machine packages are
installed by ordinary validation.

## Executable Python in dotfiles

The [Python production check](../agents/.agents/skills/python-production-review/references/embedded-python.md)
follows strings to execution sites. Run it from the checkout root, including
new files in the working tree.

```sh
just files run --include '*.py' --include '*.pyi' -- \
  python -I agents/.agents/skills/python-production-review/scripts/embedded_python.py --
```

Interpreter probes, frozen rendering, timed children, Just and bootstrap
checks now use named scripts or modules. POSIX tool doubles that must survive
a rename or a simulated download carry a checked-in script and JSON settings
in an executable ZIP. Other fixtures copy the script bytes, adding a shebang
when the operating system selects the interpreter. Review shell and recipe
launches separately and trace changed arguments into unchanged test doubles.

Keep source as data where the consumer needs those bytes. Command parsers,
routing examples and historical argv tests inspect command text. Notebook,
Semgrep, type-checker and review fixtures analyze sample code. Snapshot
integrity tests corrupt retained files to verify rejection before execution.
The scanner's own examples exercise parsing without running their payloads.
Revisit these exceptions if any consumer starts executing the samples.

## Embedded Rust in dotfiles

The [Rust production check](../agents/.agents/skills/rust-production-review/references/embedded-rust.md)
traces Rust literals through drivers to the compiler. Include Python fixtures
in the scan because they can write modules or patch an existing crate.

```sh
just files run --include '*.rs' --include '*.py' -- \
  python -I agents/.agents/skills/rust-production-review/scripts/embedded_rust.py --
```

The [header test](../tests/skills/rust-style-hygiene/file_conventions_fixture.py)
omits the first line of a [module](../tests/skills/rust-style-hygiene/fixtures/new_module.rs)
in a temporary copy, then restores the complete module.
The [warmup driver](../tests/skills/rust-review-orchestrator/review_fixture.py)
compiles the original counterexample and a copy with a separate corrected
module. See [opt-in harnesses](validation-adoption.md#skill-tests-and-opt-in-harnesses)
for both commands and their prerequisites. Review graph
diffs, parser inputs, scanner regression samples and the smoke fixture's
source digest use Rust text as data. Trace any new compiler consumer before
retaining those exceptions.

## CodeRabbit coverage

The [RRT 0.3.8 review API](https://github.com/acgetchell/research-repo-tools/blob/v0.3.8/docs/review-api.md)
checks for changes during a run, reports skipped files and stops for consent.
Its completed result gives paths, a finding count and reuse and skip flags.
It carries no per-file digests from the earlier review.

The [coverage adapter](../agents/.agents/skills/local-validation/scripts/review_coverage.py)
calls RRT once per `just review` or `just review-uncommitted`. It uses RRT's Git
diff and native path APIs to fingerprint each selected name, mode and content,
including deletions, symlink targets, partial staging and non-ignored new files.
Only a completed, non-skipped, non-reused review adds coverage. An incremental
review can carry forward matches for unchanged files. Missing paths produce
an incomplete result and a nonzero exit.

CodeRabbit can report just the destination of a move. For a fresh destination
review, the adapter checks Git's rename pairs from the merge base to the index.
It binds both paths, modes and blob IDs to the reviewed contents, including
moves with edits. For edited moves, the adapter asks Git whether either side
has another match at the same reported similarity or higher. Changing either
side invalidates the pair. The checker reports paired sources separately.
Standalone deletions, competing matches, duplicate source or destination blobs,
symlinks and moves with unstaged edits still need explicit coverage of each path.

RRT publishes digest and finding-count evidence under
`${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles/review-coverage/` outside the worktree.
The evidence binds the checkout, branch, base tip, merge base and review
instructions. Staging and committing identical files preserves coverage.
The check also compares the merge base directly with HEAD. If local edits
hide a committed change, a fresh review can cover the pending correction.
Reuse and the offline check stay blocked for that path until the reviewed
content is committed. Run `just review-coverage` again before pushing.
Keep the review output to resolve findings. A matching digest alone cannot
show that a finding was addressed.

`just review-coverage` checks the local `origin/main` reference offline.
Pass the same base argument used for a different target. The check neither
contacts CodeRabbit nor verifies the remote tip. Follow the
[included-review recovery steps](../agents/.agents/skills/local-validation/SKILL.md#verify-retained-coverage)
when prior evidence is absent, damaged or stale.

## Scope decisions

`just github-actions-check` combines actionlint, `actions-check`,
`workflow-allowlist-check`, and zizmor. The installed `research-repo-tools actions allowlist` command reads `.github/settings/actions-selected.json`
for both action steps and reusable-workflow jobs. It supports the current exact
`owner/repo[/path]@*` entries and rejects unsupported policy forms rather than
silently widening access. Local and container actions remain outside this
external-repository allowlist; actionlint owns the complete workflow schema.
Zizmor owns SHA pinning. Its regular persona does not enforce the repository's
blanket `persist-credentials: false` policy, which remains in Semgrep. The shared
allowlist command covers reusable-workflow calls independently of zizmor's
`forbidden-uses` audit.

`just actions-check` invokes the installed checker with no environment sync,
Python download, or network access. `.github/action-updates.toml` requires
matching full SHAs and version comments for repeated uses of `actions/checkout`,
`actions/setup-python` and `astral-sh/setup-uv`.
Both shared Actions checks scan `actions_inputs = .github/workflows`, matching
Dependabot's workflow-only update inventory. There are no local composites.
Dependabot owns the coupled workflow bumps; the policy's empty `[actions]` table
deliberately selects no competing updater or explicit version tag. Add any future
composite metadata paths to the checker scope and approval policy together.

The macOS update includes the supplier check. Linux profile updates restore the
checked-in lock. The approval job records the full Git commit resolved from the
selected RRT release tag. Review any upstream workflow changes when that pin moves.

The published checker replaces `scripts/check_workflow_allowlist.py` as part of
[dotfiles #105](https://github.com/acgetchell/dotfiles/issues/105). Generic YAML
parsing and malformed-policy regressions live in the
[upstream Actions tests](https://github.com/acgetchell/research-repo-tools/blob/v0.2.3/tests/dependencies/test_actions.py).
Dotfiles retains installed-package consumer tests for its actual workflows,
unapproved action and reusable-call mutations with file/line diagnostics,
committed policy authority, and recipe/CI wiring. The shared Dependabot workflow uses the same release as the Python package.

RRT supplies the external version-comment and GitHub Script interpolation
rules and their fixtures. RRT 0.3.8 misses quoted action references, so
dotfiles checks quoted `actions/github-script` references separately and
keeps the checkout credential rule local. Local rules also cover bootstrap,
portability, skill YAML loading, Python runtime settings and review graphs.
One locked-command rule now covers both `uv run` and
`uv sync`, replacing the duplicate workflow-only sync rule. Ruff and ty own
general Python syntax, lint, and type checks; zizmor owns SHA pinning and
dangerous workflow triggers. The retired
`CODERABBIT_REVIEW_TOKEN` is forbidden in every workflow, including the approval
caller. The shared approval job uses `GITHUB_TOKEN`. Add mutation pairs for new
YAML forms and count assertions when a rule's path scope changes. Python 3.15
fixtures cover unsafe C/Python loader selection and global lazy-import settings;
the production-path matrix also checks imported aliases and test exclusions.

OSV scans the root Python lockfile. The embedded zero-dependency Rust warmup
fixture is deliberate review input, not a shipped Cargo product. Root Cargo
dependency upgrades, cargo-deny, Rust documentation snippet scans, scientific
validators, coverage summaries, benchmark-publication tooling, changelog
generation, and release metadata commands have no corresponding consumer
workflow here. Skill review benchmarks retain their domain-specific runners.

The `semgrep` recipe selects the production paths covered by the local and
shared rules. Keep those globs aligned with rule changes. RRT checks every
selected input, honors reviewed inline suppressions and publishes paired
reports in `target/security/semgrep`. The optional `just semgrep-validate`
downloads lint rules from semgrep.dev to check the combined rules. Use
`just semgrep-check-reports` to verify the report bytes from a completed
scan. `just semgrep-test` also runs the packaged
fixtures. Pytest verifies the production path filters with the shared count
checker. For slow scanner startup, RRT accepts `RRT_SEMGREP_PROBE_TIMEOUT_SECONDS`
from 1 through 300 (default 30), independently of the scan timeout.

## Managed tools and cleanup

Run `just python-sync` before the tool recipes. Dotfiles handles host setup,
including the shell and bootstrap Just. RRT manages repository binaries in
`~/.cache/research-repo-tools` or the absolute `RESEARCH_REPO_TOOLS_HOME` you
select. The [Linux launcher](linux-review-environment.md) defaults to a store
inside its installation prefix.

| Task | Recipe |
| --- | --- |
| Install the declared toolchain and check its versions | `just tools-sync`, then `just tools-check` |
| Verify or repair only the four release binaries | `just tools-sync-binaries` |
| Install or inspect just the formatters | `just tools-sync --tool dprint --tool rumdl` or `just tools-check --tool dprint --tool rumdl --json` |
| Run with a verified executable | `just tools-run --tool rumdl -- rumdl --version` |
| Export a verified toolchain to GitHub Actions | `just tools-export --tool cargo` (use `--file PATH` locally) |
| Preview or apply managed upgrades | `just update-managed-tools --dry-run`, then `just update-managed-tools` |

The YAML and Markdown recipes use the managed executables even when another
version is on PATH. On macOS CI, only `tools-sync-binaries` receives the GitHub
token for release metadata. Python synchronization and Rust provisioning run
in separate steps.

**Cleanup defaults differ.** Bare `research-repo-tools clean` deletes files.
Dotfiles keeps `just clean` and `just clean --dry-run` as previews. Stop all
writers and repeat each `--keep-root PATH` for other consumers whose tool pins
must survive. For example, after reviewing the preview, use the same roots
when applying cleanup.

```sh
just clean --dry-run --keep-root ../other-project
just clean --apply --keep-root ../other-project
```

The aggregate removes obsolete managed installations, retained coverage and
stale finished reviews registered in RRT's store. It then runs `uv cache prune`
on the selected cache, which defaults to `.uv-cache` here. Pruning can affect
every project using that cache, including its cached environments. Only uv
can select those entries at execution time. The launcher uses `--no-cache`
to avoid holding the prune lock. Earlier deletions survive a later failure.
Use `just clean-tools` and `just clean-tools --apply` for installations alone.

## Security scans

The Gitleaks policy keeps all default detectors. Two rule-specific exceptions
match only the exact `Validation/Test` routing label in the two review-routing
references and the historical `ABCDEF123456` README placeholder. Neither skips
a file or commit; other credentials in those locations still fail the scan.

After `just security-secrets`, read the redacted history and working-tree
locations with `just security-findings`. Use `just security-secrets --output DIRECTORY`
to save reports elsewhere and `just security-findings --reports DIRECTORY` to
read that pair. To review an exception, copy `.gitleaks.toml` to a separate TOML file
and edit that copy. Run `just security-check-exceptions PATH/TO/candidate.toml`
to compare both policies on the same files and refs. Inspect every suppressed
or introduced location before adopting a change, then rerun `just security-secrets`.

`just ci` is the local validation tier. `just security` is the explicit
network/scanner tier, also required inside the hosted `verify` job.
Use `just security-osv` and
`just security-secrets` for individual scans. The dedicated
zizmor workflow tests authenticated online audits and upload permissions; a local
offline pass does not establish those hosted results.

## v0.2.5 Git inspection adoption

The publication gate is the [upstream verification record for #170](https://github.com/acgetchell/research-repo-tools/issues/170#issuecomment-6607734141).
It records exact release revision `a66f34ceb62258ec3ad02658be00b4940429674d`,
successful native Linux/macOS/Windows and isolated distribution checks, both
PyPI distributions, and a clean normal-resolution consumer installation.
`just shared-python-plan 0.2.5` and `just shared-python-update 0.2.5` resolved the
published package and updated the root pin/lock; Python remains 3.15.
The initial full gate exposed the new shared-fixture scanner requirement;
requesting its published dev extra and applying the shared migration resolved it.
Consumer allowlist assertions follow the [published 0.2.5 diagnostics](https://github.com/acgetchell/research-repo-tools/blob/v0.2.5/src/research_repo_tools/workflow_allowlist.py):
the exact denied reference and missing approved identity, with source locations,
policy authority, failure status, and input preservation still checked. The
native scanner smoke selects an available `/etc/ssl/cert.pem` CA bundle when the
caller has not supplied one; its engine initializes TLS even for offline scans.

The wheel SHA-256 in `uv.lock` is
`5f2c000cba366f7c4c123e12e3b5eb9ebb24b4f8404392982e8b2cf271ba10fb`;
the sdist SHA-256 is
`554c59e188ac42eb86b9871ced2c6b0b69c1bd9fe390c75ea4a995e408f7b758`.
Both match the upstream publication record. No editable, Git/path, sibling, or
site-packages override supplies this adoption.

Scope capture uses the supported `research_repo_tools.git_inspect` status and
changed-path functions with 30-second deadlines. The shared helper owns
optional-lock/index-refresh suppression, literal paths, diff-driver overrides,
NUL bytes, content-based selection, and error/timeout transport. Its status
reports renames as deletion/addition. Ordinary metadata/object queries retain
their bounded literal byte runner; its defaults are not an inspection policy.
Dotfiles retains all four capture modes, path normalization, raw source
identities, provenance, frozen-helper isolation, and repair/staging ownership.
Commit verification uses the same shared status observation. Reconciliation
classifies shared Git failures as stale captures while retaining diagnostics.

Capture now avoids unused per-file index queries for regular files and symlinks.
Line bounds read tree/index inventories once per source side and exact immutable
blobs in batches of at most 64 objects and 16 MiB of aggregate payload. A larger
blob is read individually, preserving the previous single-blob behavior.
Metadata size queries are bounded separately. The two scope content observations remain
independent; source bytes, modes, symlink targets, selection, and index state are
read anew on every invocation. No stat-based or cross-capture cache is introduced.
See [capture phase profiling](../agents/.agents/skills/review-graph/references/dispatch-overhead.md#source-capture-phases-253)
for measurements and diagnostic commands.

Local and hosted validation for the adoption revision are separate: existing
native CI remains required, including Linux portable review and its graph
publication/final-proof smoke. Record the exact commit/run/attempt in the PR;
local macOS results do not establish hosted Linux or Windows validation.

## Historical v0.2.3 adoption evidence

The dependency is the published PyPI wheel recorded by URL and SHA-256 in
`uv.lock`; no local wheel, editable sibling or source override is used.
The scanner lock independently records Semgrep 1.182.1 and its dependencies.
The upstream publication prerequisite is [research-repo-tools #124](https://github.com/acgetchell/research-repo-tools/issues/124).

The locally exercised wheel identities are:

| Package | Wheel | SHA-256 |
| --- | --- | --- |
| research-repo-tools 0.2.3 | `research_repo_tools-0.2.3-py3-none-any.whl` | `da5f0259027662e7706b7f2b8a38d8e1f1d8a5dce314e2c996177b2947514fc6` |
| Semgrep 1.182.1 | macOS arm64, Python 3.10–3.14 | `89fe0afe240455800f806145f5679707892ea9bbd442a56eab1ea0b25a95f4c6` |

Local adoption exercised `just update-python-dependencies` through the published
all-projects updater, followed by locked scanner resolution at 1.182.1. The root
uses Python 3.15.1 and the scanner Python 3.14.7. Semgrep scans and rule fixtures,
Python lint/type checks, and both OSV lockfile scans plus Gitleaks passed on macOS.

Dotfiles has no Python or Rust registry release pipeline. Validated release
artifact promotion and registry-release instructions are therefore not applicable;
this adoption does not add a release pipeline. Review evidence remains local for
the review's duration. Required hosted checks remain the native repository CI
matrix, Linux setup/check/smoke, timing/Windows entry point and security gates.
A local pass does not establish those hosted results; record their exact commit,
run and attempt in the adoption PR once it exists.
