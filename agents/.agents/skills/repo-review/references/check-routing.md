# Check Routing

Use this reference after reading the requested scope and before selecting focused orchestrators.

`review-graph` uses this matrix as repository-layer semantic evidence and the
classifier in `review_graph_plan.py` as a conservative floor. Return one
disposition for every repository-layer `review-graph` entry in the
machine-readable routing catalog. Silence is not a skip. Resolve any
disagreement with classifier signals explicitly, preserve every shared owner,
select independent review for a concrete change target, and always select
repository synthesis.

## Scope Discovery

Default to the current branch. A bare review request covers the branch changes
since the merge base, including staged, unstaged and non-ignored untracked files.

Choose scope from what the user wants reviewed. “Review this repo”, “the entire
repo”, “look over the whole codebase” and “baseline checkpoint” all request a
repository-wide baseline, including unchanged files. “Review this PR in this
repo” and “review everything I changed” target the changes. Honor any explicit
base, path restriction or exclusion. Both scopes default to routine delivery.

Use read-only discovery commands:

- Identify the branch: `git --no-pager branch --show-current`.
- Use an explicit user-provided or PR-provided base when available.
- Otherwise infer the default-branch base from `origin/HEAD`, `origin/main`, `origin/master`, `main`, or `master`, in that order when present.
- Do not use the branch's same-name tracking upstream as the review base; that narrows a pushed feature branch to only unpushed local changes.
- Find the merge base: `git --no-pager merge-base HEAD <base>`.
- Inspect committed branch changes: `git --no-pager diff --name-status <merge-base>...HEAD` and `git --no-pager diff <merge-base>...HEAD`.
- Compare the index with the merge base using `git --no-pager diff --cached --name-status <merge-base>` and `git --no-pager diff --cached <merge-base>`.
- Inspect staged edits since HEAD with `git --no-pager diff --cached --name-status HEAD` and `git --no-pager diff --cached HEAD`. This shows a staged reversal even when the index matches the merge base.
- Compare the worktree with the merge base using `git --no-pager -c diff.autoRefreshIndex=false diff --numstat <merge-base>` and `git --no-pager -c diff.autoRefreshIndex=false diff <merge-base>`. The line counts exclude files whose timestamps alone changed. Use `git --no-pager -c diff.autoRefreshIndex=false diff` for unstaged edits relative to the index.
- Include untracked files with `git --no-pager --no-optional-locks status --short` and `git ls-files --others --exclude-standard`. The worktree diff and status commands disable optional index refreshes.

Use staged-only, changed-worktree-only, or whole-repo baseline scope only when the user explicitly asks for that scope. If the branch base cannot be inferred, report the ambiguity and fall back to the current changed files only after making that limitation visible.

Release readiness preserves the selected scope for code and tooling and covers
all active documentation. In branch mode, assign changed documents to the
branch review. Cover unchanged active documents using a path-restricted
baseline documentation capture on the same source, or verified baseline
evidence for those exact files. Keep release readiness pending until both
inventories have coverage. In whole-repository mode, use the full baseline
inventory across all surfaces. Honor explicit path restrictions and exclusions in
every capture. If required active documents fall outside the authorized scope,
use existing verified evidence for them or report the release-readiness check
as blocked and identify the missing coverage. Apply designated archive and generated-document
exclusions, including `docs/archive/**`, unless requested.

## Whole-Repo Baseline Inventory

For baseline checkpoints, inventory the current checkout, including pending deletions:

- Combine `git ls-files --cached --others --exclude-standard` with `git ls-tree -r --name-only HEAD` to retain staged deletions. Use `-z` for machine-readable paths and deduplicate the inventory.
- Apply requested exclusions and repository conventions for generated, dependency, cache, and build-output paths.
- For every captured path excluded from a leaf's `review_surface`, record a reasoned `captured_path_dispositions` entry if no other leaf owns it. Check the bootstrap inventory for unassessed paths before dispatch.
- Count paths by applicable language, tooling, documentation and artifact type.
- Select orchestrators from repository surfaces that are present, not from changed files.
- Hand each selected orchestrator its subset of the complete inventory and state that this is whole-repo baseline mode.
- If the repository is clean, say so, but do not treat a clean worktree as "nothing to review."
- If the worktree is not clean and the user asked for a clean-repo checkpoint, report the dirty state and ask whether to review the current working tree or wait for a clean checkout.

## Surface Matrix

Assess these specialists directly through `review-graph`. They feed repository
synthesis without another router. Use the actual contracts to narrow each
review surface. Preserve shared ownership across languages and apply
[DRY](../../review-graph/references/dry.md) across their boundaries.

| Contract | Catalog decisions |
| --- | --- |
| C# input, service and regression behavior | `csharp.parse` for domain construction, `csharp.service` for service boundaries, `csharp.tests` for test evidence |
| JavaScript and TypeScript | `javascript.parse` for runtime input, `javascript.tests` for regression coverage, `typescript.async-ui` for async UI and identity changes |
| Scientific benchmark design | `scientific.benchmarking` for workloads, measurement ownership and evidence, including changes confined to recipes or CI |

Include semantic additions even when filenames give no hint. A benchmark
audit alone grants no permission to collect measurements.

Select `cpp-review-orchestrator` for:

- `*.cc`, `*.cpp`, `*.cxx`, C++ source trees, and implementation files
- `*.c` only when build metadata proves the file is compiled as C++; otherwise use a C-capable reviewer
- `*.hh`, `*.hpp`, `*.hxx`, `*.ixx`, `*.cppm`, public headers, modules, and C++ API examples
- `*.h` when its owning target or surrounding source establishes C++ rather than C semantics
- C++ unit, integration, property, fuzz, sanitizer, benchmark, or example code and fixtures
- `CMakeLists.txt`, `cmake/**`, `CMakePresets.json`, C++ toolchain files, `vcpkg.json`, `vcpkg-configuration.json`, overlay ports/triplets, `.clang-tidy`, `.clang-format`, and Semgrep configuration/fixtures when they affect C++ targets or a scope that also contains C++ source
- workflows or recipes that change C++ compiler matrices, standard levels, build flags, tests, sanitizers, static analysis, releases, or coverage

Select `rust-review-orchestrator` for:

- `src/**/*.rs`, `tests/**/*.rs`, `benches/**/*.rs`, `examples/**/*.rs`
- Rust doctests, examples, public API docs, `README` Rust examples, or crate docs
- `Cargo.toml`, `Cargo.lock`, `.cargo/**`, `rust-toolchain*`, `clippy.toml`, `rustfmt.toml`
- workflows or recipes that change Rust validation, feature flags, benchmarks, releases, or coverage

Select `python-review-orchestrator` for:

- `*.py`, `*.pyi`, `scripts/**/*.py`, `tests/**/*.py`, Python packages, type stubs, Python fixtures, and generated Python utilities
- `.ipynb`, notebook runners, notebook dependency groups, and rendered notebook workflows
- `pyproject.toml`, `uv.lock`, and pytest/Ruff/ty/coverage configuration
- workflows or recipes that change Python validation, release helpers, notebooks, or coverage

Select `project-tooling-review` for:

- `justfile`, `Makefile`, shell command wrappers, and local validator tiers
- `.github/workflows/**`, action versions, CI permissions, caches, matrices, and status-check wiring
- `Brewfile`, tool installer docs, `uv tool`, `cargo install`, `rustup`, language toolchain pins, and update workflows
- `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `docs/**`, or changelog text that describes command surfaces, CI, tools, or maintainer workflow
- semgrep, actionlint, zizmor, markdown, YAML, TOML, and release configuration

Select `docs-review-orchestrator` for:

- substantive active repository documentation such as `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, runbooks, architecture guides, ADRs, and `docs/**`
- navigation, cross-document consistency, generated-document ownership, source-backed tables, and release or migration guidance
- Rust API or module docs when documentation is a material review surface, especially in a docs-only request
- scientific Rust crate metadata, version synchronization, algorithm or invariant descriptions, benchmark/coverage documentation, and research-artifact guidance when those surfaces exist
- C++ API or example documentation, CMake-facing user guidance, and scientific C++ algorithm or invariant descriptions when those surfaces exist
- references, DOI or source links, algorithm provenance, scientific claims, or citation metadata
- whole-repo baseline mode when the inventory contains an active documentation suite

In whole-repo baseline mode, select an orchestrator when any of its surfaces are present in the inventory. Record absent surfaces as skipped in the `Review Evidence` table.

## Shared Files

Route shared files to all affected owners:

- `Cargo.toml` with dependency, feature, lint, or MSRV changes: Rust plus project tooling.
- `CMakeLists.txt`, `cmake/**`, C++ dependency manifests, toolchain files, or compiler/static-analysis configuration: C++ plus project tooling when C++ build or diagnostic semantics change.
- `pyproject.toml` with dependency groups, entry points, lint config, or project scripts: Python plus project tooling.
- `uv.lock` or `Cargo.lock`: language review for dependency impact and tooling review for version/update discipline.
- `justfile`: project tooling first; add C++, Rust, or Python when recipe semantics change which language checks run.
- `.github/workflows/**`: project tooling first; add C++, Rust, or Python when matrices, toolchains, sanitizer settings, or validation coverage change.
- Docs with commands and examples: project tooling for command truth, language orchestrators for API or behavior truth.
- Active repository docs: docs review owns suite-level consistency and generated-document boundaries; retain tooling and language owners for the commands and behavior those docs describe. Add scientific, citation, C++ or Rust API, or academic overlays only when their actual surfaces are present.

## Ordering

Use the smallest order that preserves validation integrity:

1. Project tooling first when tool versions, recipes, workflows, or command docs may affect validators.
2. C++ next when C++-owned behavior, headers, modules, tests, or build metadata changed.
3. Rust next when Rust-owned behavior or crate metadata changed.
4. Python and applicable direct specialists for their assigned contracts.
5. Documentation after source-owning passes establish the behavior and claims the docs must reflect.
6. Project tooling again only when language or documentation passes changed commands, workflow files, lockfiles, or command docs.
7. Final synthesis after all selected validators pass or known blockers are documented.

In branch mode, pass the combined file list and the committed, staged, and
worktree diffs to every selected orchestrator. Mark judgments based on staged
content as index-dependent. For release readiness, give the docs orchestrator each
active-document inventory together with its owning capture. Record branch
and baseline results in the release handoff. Each leaf's `review_surface`
must be a subset of its own capture.
In baseline mode, pass each orchestrator its part of the full inventory and
identify the review as whole-repo baseline mode.

## Validation Choice

Let each selected orchestrator choose focused validators from its own routing guidance. At the meta level, check whether the combined change needs stronger validation:

- In baseline mode, prefer non-mutating structural and test validators that characterize the current repository health. Do not run expensive benchmark, release, publish, or ecosystem-update validators unless the user explicitly asks.
- If only one surface changed, keep that surface's focused validator.
- If language code and command wiring changed together, run the focused language validator and the focused tooling validator.
- If workflows changed, prefer local structural validation such as YAML parsing, `actionlint`, `zizmor`, or repository recipes when available.
- If lockfiles, toolchain pins, or latest-version claims changed, verify with live authoritative sources or local package-manager metadata before declaring them current.
- Escalate to full CI only when cross-surface changes make focused validators insufficient or repository instructions require it.

Inspect each candidate command's underlying checks before execution and reuse
valid source/build/environment evidence where policy permits. Avoid successive
nested tiers solely for reassurance. Focused red/green tests may precede a
required final aggregate gate, including unavoidable overlap. Run that gate on
the final source state, record the reason, and do not count repetitions as
independent evidence or turn overlap into an approval blocker.

If a validator needs network access, installation, or approval, run the strongest local read-only substitute and report the gap.
