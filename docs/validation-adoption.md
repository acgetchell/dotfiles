# Validation adoption evidence

This records the command graph, validator ownership and measured results for
[the v0.2.7 integration issue](https://github.com/acgetchell/dotfiles/issues/263)
and [PR #265](https://github.com/acgetchell/dotfiles/pull/265). The command owners
remain the [Justfile](../justfile), [CI workflow](../.github/workflows/ci.yml),
and [Linux launcher](../scripts/linux_review.py). These measurements used the
published `research-repo-tools==0.2.7`; no managed Cargo tools are declared here,
so shared Cargo compilation caching is not applicable.

The current [adoption](shared-tooling.md) includes `actions-check`
in `github-actions-check`. The current `just check` runs the early guards and
static checks; `just ci` adds the Semgrep and Python execution lanes. Current
`just python-sync` also installs the locked tooling group in a fresh environment
to populate the selected `UV_CACHE_DIR`, even with a satisfied development
environment. Linux setup prepares those wheels for disconnected validation.
With RRT 0.3.8, the macOS and timing jobs use the locked `rust-just`. The
macOS job installs the four pinned binaries with `just tools-sync-binaries`
and selects Cargo separately for fixture builds. Linux setup selects dprint
and rumdl. The graph and measurements below record the v0.2.7 configuration.
For current commands, see [validator owners](#validator-owners) and
[skill tests and opt-in harnesses](#skill-tests-and-opt-in-harnesses).

## Command and dependency graph

The v0.2.7 local graph is in execution order. Indentation denotes dependencies.
The two children of `_check-execution` run concurrently. Just coalesces the
`test-review-contracts` dependency, so it runs once before either execution lane.

```text
ci -> check
  python-sync -> _ensure-uv
  test-review-contracts -> _ensure-uv
  _check-policy (serial)
    shell-check
    git-config-check
    justfile-fmt-check -> _ensure-just
    toml-check -> _ensure-uv
    yaml-check
      yaml-fmt-check -> _ensure-dprint, _ensure-uv
      yaml-lint -> _ensure-uv
    markdown-check -> _ensure-rumdl, _ensure-uv
    github-actions-check
      action-lint -> _ensure-actionlint
      actions-check -> _ensure-uv
      workflow-allowlist-check -> _ensure-uv
      zizmor -> _ensure-uv
    check-skills -> _ensure-uv
    python-check -> _ensure-uv
  _check-execution (parallel)
    _check-semgrep (serial)
      semgrep -> _ensure-uv, _ensure-semgrep
      semgrep-test -> _ensure-uv, _ensure-semgrep
    test-python -> test-review-contracts
```

`python-sync` owns environment mutation before validation. `_ensure-*` checks
verify executable availability/version; `_ensure-semgrep` also checks the root
locked environment without syncing it. Scan and fixture operations share that
environment and remain serialized. Pytest owns isolated temporary outputs and
uses four workers by default. `just --jobs 1 ci` serializes the two recipe lanes;
`DOTFILES_TEST_WORKERS=0 just --jobs 1 ci` also serializes pytest. Neither fallback
changes the selected validator/test inventory.

The corresponding hosted jobs used these commands.

```text
verify (macOS)
  checkout/full history -> Python/Just/dprint/rumdl/uv -> python-sync
  Stow -> tools-sync -> security -> ci
security -> security-osv, security-secrets
Linux portable review (Ubuntu 24.04)
  checkout -> host prerequisites -> linux setup -> repeated linux setup
  resource report -> linux check -> linux smoke -> evidence upload
linux setup -> locked environment/tool checks -> yaml-fmt-check/plugin warmup
linux check -> environment/skill checks -> timed ci (uv offline; includes python-sync)
linux smoke -> environment/skill checks -> timed graph publication/final proof
Validation timing (Linux and Windows)
  checkout -> native shells/Python/Just/uv -> test-validation-timing
  Windows only -> root locked Semgrep engine smoke -> Python portability fixtures
GitHub Actions Security Analysis (separate zizmor workflow)
  checkout -> uv -> zizmor-check --require-online findings gate
  -> SARIF generation -> permitted SARIF upload
```

The Linux launcher sets `UV_OFFLINE=1` to disable uv network access and
`UV_NO_SYNC=1` to disable implicit environment synchronization by `uv run`.
Its preflight checks the locked environment, but the timed `just ci` still
invokes `python-sync`, which explicitly runs `uv sync --locked --group dev`.
That sync inherits uv's offline setting and can modify the environment; the
timed gate is not read-only or guaranteed to avoid synchronization.

The jobs retain their existing names and native coverage. No required validator
was removed or assigned to a different job. macOS and Linux run complete local
CI. Windows runs native timing, scanner, and Python portability checks. The
authenticated online audit requires its own evidence.

## Validator owners

In this table, CI means local `just ci`, hosted macOS `verify`, and Linux's
`ci` invocation with uv offline. Shared commands own generic mechanics; dotfiles owns
the selected source inventory, policy and consumer assertions.

| Validator | Final implementation owner | Execution owner |
| --- | --- | --- |
| Shell syntax | `shell-check`, Bash over the six declared launcher/bootstrap scripts | CI policy lane |
| Git configuration syntax | `git-config-check`, Git parsing `git/.gitconfig` | CI policy lane |
| Just formatting | `justfile-fmt-check`, pinned Just | CI policy lane |
| TOML parsing | `toml-check`, shared file inventory and `tomllib` | CI policy lane |
| YAML/CFF formatting and lint | `yaml-fmt-check` / dprint and `yaml-lint` / yamllint | CI policy lane; Linux setup also warms the formatter plugin |
| Markdown | `markdown-check`, shared inventory and rumdl | CI policy lane |
| Actions syntax | `action-lint`, shared inventory and actionlint | CI policy lane |
| External Actions allowlist | `workflow-allowlist-check`, shared Actions checker with committed policy | CI policy lane |
| Offline workflow security | `zizmor`, shared scanner with explicit offline mode | CI policy lane |
| Skill metadata and regression file placement | `check-skills`, `scripts/skill_validate.py` | CI policy lane |
| Python baseline, formatting, lint and types | `python-check`, shared pipeline with complete repository Ruff/Ty policy | CI policy lane |
| Prompt/routing contracts | `test-review-contracts`, dedicated pytest module | CI early serial gate |
| Source policy scan | `semgrep`, root locked engine and `semgrep.yaml` | CI scanner lane |
| Policy fixtures | `semgrep-test`, shared fixture harness and repository expectations | CI scanner lane, after source scan |
| Remaining Python, shell, Stow and review-graph regressions | `test-python`, complete remaining pytest inventory | CI pytest lane, after early contracts |
| Dependency advisories | `security-osv`, shared OSV checker over `uv.lock` | macOS `verify` and explicit local `security` |
| Secrets | `security-secrets`, shared Gitleaks history/current-files scan | macOS `verify` and explicit local `security` |
| Online workflow security and SARIF | `zizmor-check`, shared scanner | `GitHub Actions Security Analysis`; findings gate remains distinct from report production |
| Linux installation, repeatability and installed environment | `bin/linux-review.sh`, `scripts/linux_review.py` | `Linux portable review`, before CI |
| Native executor shells/timing | `test-validation-timing`, `tests/skills/review-validator/test_run_timed.py` | Linux and Windows timing jobs; also covered by the platform-applicable CI tests |
| Native Windows scanner | RRT `semgrep check-fixtures`, root dev lock | Windows timing job checks packaged and local findings and rejects scanner errors |
| Native Windows portability | `tests/skills/python-build-portability/test_windows_boundaries.py` | Windows timing job, after the scanner fixtures |
| Graph publication/final proof | `tests/skills/review-graph/review_graph_smoke.py` | Linux smoke after CI; `review-environment-smoke` is the local entry point |

`python-ci` runs Python checks and tests. `python-baseline-check`, `python-typecheck`,
`python-fixture-lint` and `skill-check` expose subsets already covered by CI.
`tools-check` verifies installed tools. Provisioning also verifies the installed
selections.

For release checks, `release-dependency-builds` prepares authenticated native
Python builds after `python-sync`, then `release-dependencies` verifies registry
provenance. `brew-check`, `stow-check` and `stow-verify` inspect the selected
workstation. CI exercises their fixtures without changing the user's home.
`typesafe-check`, `linux-probe` and CodeRabbit reviews require an explicit
request. Formatting, update and setup commands change files or the environment.

## Skill tests and opt-in harnesses

Keep each skill's tests, fixtures and evaluation drivers under
[`tests/skills/<skill-id>/`](../tests/skills/). The installer links the whole
skill directory. `just check-skills` selects tracked and non-ignored untracked
`agents/.agents/skills/*/SKILL.md` files. For each selected skill, the
[validator](../scripts/skill_validate.py) checks metadata and flags common test
and fixture names even in ignored paths. Check custom harness names manually.

`just test-python` runs the [review contracts](../tests/skills/review-graph/test_review_graph_contracts.py)
serially, then excludes that module from the remaining pytest suite.
[Pytest discovery](../pyproject.toml) selects `test_*.py` and
`*_test.py` under `tests/skills/` and `scripts/`. To focus the second step
on a skill with collected tests, run a command such as
`just test-python tests/skills/project-tooling-review`. A directory containing
only manual cases or opt-in fixtures collects no tests and pytest exits with
status 5. Use the specific command or guide below for those directories.

Run these opt-in evaluations separately from the repository root.

| Command | What it exercises | Requirements |
| --- | --- | --- |
| `uv run --locked pytest tests/skills/rust-style-hygiene/file_conventions_fixture.py` | [Rust header policy](shared-tooling.md#embedded-rust-in-dotfiles) with a missing and restored module header | Git and Cargo with Clippy |
| `just rust-review-fixture` | [Rust review instructions and warmup callback](../tests/skills/rust-review-orchestrator/fixture.md) | Rust toolchain selected by the checkout |
| `just review-routing-experiment` | [TypeSafe routing pilot](../agents/.agents/skills/review-graph/references/routing-experiment.md) on synthetic inputs | Offline by default. Live requests require explicit authorization. |
| `just python315-benchmark` | [Graph planning and replay](python315-adoption.md#language-and-tooling-changes) with the JIT off and on | JIT-capable Python 3.15 |

Linux CI runs two more checks outside pytest discovery. Use
`just review-environment-smoke` locally or `just linux-smoke` in the provisioned
Linux environment for graph publication and final proof. Use
[`just docker-rebuild`](rebuild-profiles.md#disposable-linux-rebuild) for the
connected and offline pytest cases that need a disposable container.

Manual review trials cover
[module ownership and DRY](../tests/skills/rust-review-orchestrator/fixture.md#module-ownership-and-dry),
[scientific context](../tests/skills/rust-scientific-correctness/context-selection-fixtures.md),
[property testing](../tests/skills/rust-test-quality/fail-closed-property-testing-fixture.md),
[issue planning](../tests/skills/issue-planning-to-release/behavioral-evaluation.md)
and [benchmarking](../tests/skills/scientific-benchmarking/validation-scenarios.md).

## Native CI measurements

Both runs below completed successfully, attempt 1, on 9 November 2026 Pacific
time. Run A is [42722884874](https://github.com/acgetchell/dotfiles/actions/runs/42722884874)
at `811946a9450393b647fff497c2e37d3ade940043`; run B is
[42735037741](https://github.com/acgetchell/dotfiles/actions/runs/42735037741)
at `aad62da8c64c1d2ff5b619f92ae33175640f264b`. Only seven Markdown files changed
between these revisions: workflow, recipe, lock, source and executable-test
inputs are identical. Documentation inputs differ, so these are representative
equivalent-coverage observations, not a controlled speedup experiment.

Seconds below come from GitHub job/step timestamps. Queue time is job creation
to runner start; execution is runner start to job completion, including setup
and cleanup. Runner usage sums those execution intervals, without billing
multipliers or minute rounding. It is not summed CPU time. Workflow elapsed is
run creation to the last CI job completion; parallel job times do not add to it.

| Native job | A queue / execution (s) | B queue / execution (s) |
| --- | --- | --- |
| macOS `verify` | 2 / 609 | 5 / 612 |
| Ubuntu `Linux portable review` | 2 / 365 | 2 / 373 |
| `Validation timing (Linux)` | 3 / 20 | 2 / 28 |
| `Validation timing (Windows)` | 2 / 60 | 1 / 53 |
| Sum of job queue / runner usage | 9 / 1,054 | 10 / 1,066 |
| Workflow elapsed, including scheduling | 612 | 618 |

The totals cover the four jobs in the CI workflow; the separate online zizmor
workflow is excluded. Both online workflow audits also passed. Stage detail:

| Stage | A (s) | B (s) |
| --- | --- | --- |
| macOS Python installation | 41 | 42 |
| macOS root dependency sync | 13 | 2 |
| macOS managed security scanner installation | 4 | 4 |
| macOS dependency/secret audit | 7 | 7 |
| macOS complete `just ci` | 522 | 532 |
| Linux fresh unprivileged setup | 19 | 20 |
| Linux repeated setup, same command and verification | 1 | 1 |
| Linux complete suite with uv offline, including explicit sync | 323 | 327 |
| Linux graph publication/final-proof smoke | <1 | <1 |
| Linux timing tests | 2 | 4 |
| Windows timing tests | 7 | 6 |
| Windows root Semgrep engine smoke | 25 | 23 |

Subsecond step timestamps round to the same second; `<1` indicates that API
precision, not zero execution. Each macOS run passed 24 early contract tests
plus 2,760 remaining tests, with two platform skips. Each Linux suite passed
24 early contracts plus 2,810 remaining tests, with one Windows-only skip.
Windows timing and scanner checks passed in both runs. Native workloads differ
by platform and are not substituted for one another.

## Cache conditions and local comparison

The macOS dependency cache was **cold in A**: setup-uv logged no cache for its
exact key. It was **warm in B**, which restored that same key:

```text
setup-uv-2-aarch64-apple-darwin-macos-16-3.15.2-pruned-78eff38915efc03fcb0a159a8225b6bd81c508790e502d7d90da2e7498628b47
```

Both runs created fresh virtual environments. Just, dprint and rumdl binary
caches hit in both; Python 3.15.2 was absent from the runner tool cache in both.
Thus cold/warm refers specifically to the uv dependency cache, not every cache
on the runner. Sync took 13/2 seconds, full CI 522/532 seconds, and the macOS
job 609/612 seconds. These observations do not demonstrate an overall speedup.

Linux uses fresh job-private installation/cache directories without Actions
cache restoration. Its first and repeated setup commands verify the same pinned
tool/environment contract and measured cold/warm setup at 19/1 and 20/1 seconds.
The later suite runs against that provisioned environment with uv offline,
including its explicit sync. Windows
timing jobs disable setup-uv caching; no warm-cache Windows full-suite result
is claimed. There is no managed Cargo cache to measure in dotfiles.

On one warm macOS worktree, the complete local serial-recipe and parallel-recipe
runs took 579.29 and 556.10 seconds. Both retained four pytest workers and the
same validator/test inventory. The fully serial pytest fallback is documented
but is not part of that timing pair. Native and local results agree that pytest
dominates elapsed time; a single observation per schedule on shared runners
does not establish a general performance improvement.

This report documents observed commits. Later code, policy or workflow changes
still require their applicable checks and current native merge gates; these
measurements do not pre-certify an uncommitted follow-up.
