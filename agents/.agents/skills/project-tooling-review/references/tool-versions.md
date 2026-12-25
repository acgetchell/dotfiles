# Tool Version Review

Use this reference for tool-version drift across local installers, lockfiles, GitHub Actions, and docs.

## Ground Rules

- Do not claim a tool is latest from memory. Verify currentness through live authoritative sources or local package-manager metadata.
- Review currentness without changing installed tools or pins. Upgrade only when the user requests updates or maintenance, through the existing manager and within the authorized scope.
- Keep "currentness" separate from "consistency." A repo can be internally consistent while not latest, and that is often acceptable.
- Prefer the repository's existing tool manager. Do not introduce a new manager just to solve one pin.

## Surfaces To Inspect

- `Brewfile`, `.Brewfile`, install scripts, and stow/bootstrap docs.
- `pyproject.toml`, `uv.lock`, `requirements*.txt`, `.python-version`, `tox.ini`, `noxfile.py`, and Python tool config.
- `uv tool` managed CLI tools, their install specs, docs, and workflow invocations.
- `Cargo.toml`, `Cargo.lock`, `rust-toolchain.toml`, `.cargo/**`, cargo install recipes, and Rust tool docs.
- `cargo install` managed binaries, `cargo install-update` output, bootstrap pins, and workflow install specs.
- `.github/workflows/**` action versions and setup steps.
- `justfile` recipes that install, update, check, or invoke tools.
- `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `docs/dev/**`, and release docs that mention tool versions or commands.

## Local Tool Inventory

Before comparing a tool to repo pins or remote latest metadata, inspect the local tool that maintainers actually run:

- Resolve the executable with `command -v <tool>` or the repository's documented absolute path.
- Capture the installed version with `<tool> --version` or the tool's documented version command.
- Identify the owning manager when possible: Homebrew, `uv tool`, `cargo install`, `rustup`, system package manager, or standalone installer.
- Compare the installed version against docs, lockfiles, workflows, installer manifests, and update recipes.
- If a tool was just installed or upgraded locally, treat that local version as a currentness signal to reconcile rather than ignoring it because the changed files did not mention the tool.

For `uv` itself, always check `command -v uv` and `uv --version` first. If it is Homebrew-managed, also use Homebrew metadata such as `brew list --versions uv`, `brew info uv`, or Homebrew JSON metadata when available. Use `uv tool list` for tools installed by `uv`, not as the source of truth for the `uv` executable's own version.

For tools managed by `uv tool`, run `uv tool list` before updating. When version updates are in scope, run `uv tool upgrade <name>` for the requested tools; use `--all` only for an authorized all-tools update, then run `uv tool list` again and record before/after versions. If a `uv tool` command needs network or cache access, request approval rather than substituting a global Python install.

For tools managed by `cargo install`, run `cargo install --list` and `cargo install-update -l` before updating. When version updates are in scope, run `cargo install-update <package>` for requested tools; use `--all` only for an authorized all-tools update, preserving repository-required flags such as `--locked` when applicable. Run `cargo install --list` or `<tool> --version` after updating and record before/after versions.

## Version Source Of Truth

For managed CLI tool updates, reconcile versions in this order:

1. Owning manager state after update: installed version and manager metadata from `uv tool list`, `cargo install --list`, `<tool> --version`, Homebrew metadata, or the relevant manager.
2. Local command source of truth: `justfile` variables or install specs, bootstrap constants in `bin/**`, and repository installer scripts.
3. CI pins: `.github/workflows/**` environment variables, action inputs, inline install commands, and cache-install `tool: name@version` values.
4. Documentation: `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `docs/**`, and release notes that mention the tool version or update command.

Avoid creating duplicate independent pins. If one tracked file can read or call the repository's source of truth, prefer that over repeating literal versions. Keep project dependency lockfiles separate from managed CLI pins unless the user explicitly asks for dependency updates.

If the `justfile` is the pin source, resolve a variable with
`just --evaluate <variable>` after `just` is available. Do not infer its effective
value with `grep`, `cut`, or a second workflow `env` literal. The `just` version is a
bootstrapping exception: installation code needs a deliberately narrow, validated
resolver for that one value before the command exists, then should use
`just --evaluate` for the remaining pins. Prefer a single reusable bootstrap helper
over copied parsers when more than one workflow needs `just`.

## Managed Tool Update Flow

Use this flow for `uv tool` and `cargo install` managed CLIs:

1. Inventory installed tools, versions, owning manager, and command paths.
2. Compare against authoritative latest metadata from the manager, package index, or registry.
3. Update stale tools with the owning manager when version updates are in scope.
4. Capture the new installed versions and note tools that were already current.
5. Search tracked files for each updated tool name and old version, including `justfile`, `.github/workflows/**`, `bin/**`, `README.md`, `AGENTS.md`, `docs/**`, `pyproject.toml`, and lockfiles.
6. Update repository pins that install or assert the tool version: `*_VERSION` environment variables, `cargo install --version`, `uv tool install <tool>@<version>`, action inputs, cache-install `tool: name@version` values, bootstrap constants, and docs.
7. If `justfile` installs, upgrades, checks, or asserts the updated tool, update the recipe version, recipe variable, or install spec in the same change. The command memory layer should install the same updated version the manager now reports.
8. If a GitHub Actions workflow uses the updated tool, update the workflow's pinned tool version in the same change. Do not confuse the workflow action version or SHA with the managed tool version; update action pins only when the action itself is stale.
9. Run focused validators for the touched tooling surface.

## Consistency Checks

For managed Cargo installs, check that `--profile release` selects the intended
profile independently of `install.profile` and `CARGO_INSTALL_PROFILE`. For
builds and tests, trace explicit flags, `build.profile`, `CARGO_BUILD_PROFILE`
and profile overrides through wrappers and CI exports. A receipt or benchmark
fingerprint must distinguish builds whose profile inputs differ.

For workspace builds and tests, check whether `resolver.lockfile-path` or
`CARGO_RESOLVER_LOCKFILE_PATH` overrides the workspace `Cargo.lock`. Bind
evidence to the contents of the selected lockfile.

The [resolver settings](https://doc.rust-lang.org/cargo/reference/config.html#resolver)
do not apply to `cargo install`. For a registry install, verify the
[packaged lockfile](https://doc.rust-lang.org/cargo/commands/cargo-install.html#dealing-with-the-lockfile)
before claiming reproducibility. Cargo 1.100 and later use it by default.
Pass `--locked` on older versions. If the lockfile is missing,
`cargo install --locked` warns and still resolves dependencies.

- Local and CI tool versions should agree when reproducibility matters.
- Docs should not tell maintainers to install a different version than workflows or lockfiles use.
- Recipes should invoke tools through the intended manager (`uv run`, `cargo`, Homebrew path, project-local script) rather than relying on accidental PATH order.
- Lockfiles should be updated when dependency declarations change.
- Version pins should have an update path, especially for Actions, cargo-installed binaries, and tools not covered by a lockfile.

## Currentness Checks

Use the source appropriate to the tool for read-only currentness checks:

- Homebrew tools: `brew info`, `brew outdated`, or Homebrew JSON metadata when available.
- `uv`: installed `uv --version` plus the manager that installed it, then official releases or package-manager metadata for latest-version claims.
- `uv tool` managed tools: `uv tool list` and package index metadata when a non-mutating latest check is required; use the managed update flow above when version updates are in scope.
- Python packages: `uv lock --check`, `uv tree`, package index metadata, or repository-approved read-only commands. Do not mutate project dependency lockfiles during managed CLI update review unless the user explicitly asks for dependency updates.
- Rust toolchain: `rustup show`, `rustup check`, `rust-toolchain.toml`, and official channel metadata.
- Cargo-installed tools: `cargo install --list`, `cargo install-update -l`, `cargo search <crate> --limit 1`, or crates.io metadata; use the managed update flow above when version updates are in scope.
- GitHub Actions: action release pages, tags, GitHub API, or Dependabot/Renovate metadata if configured.

If network access or package-manager metadata is unavailable, report the check as local-only and name what remains unverified.

## Pinning Guidance

- Pin when reproducibility, CI stability, or supply-chain policy matters.
- Allow floating major versions when routine maintenance and upstream security patches are preferred.
- Avoid exact pins in docs if the true source of record is a lockfile or installer manifest.
- Keep generated lockfiles machine-readable and avoid hand-editing them unless the repository explicitly permits it.
- Treat version bumps as behavior changes when they alter formatter output, lints, generated docs, benchmark output, or CI behavior.

## Validators

Use repository guidance first. Otherwise prefer read-only checks:

- `brew bundle check` for Brewfile satisfaction when available.
- `uv lock --check`, `uv tree`, `uv tool list`, or repository `uv` recipes for Python environments and `uv tool` managed CLIs.
- `cargo tree`, `cargo metadata`, `cargo install --list`, `cargo install-update -l`, or repository cargo-tool recipes for Rust tooling.
- `rustup show` and `rustup check` for Rust toolchain status.
- `just --summary` plus relevant check recipes for command-surface consistency.

Do not run broad ecosystem updates such as `brew upgrade`, `uv lock --upgrade`, `cargo update`, or `rustup update` unless the user explicitly asks. `uv tool upgrade` and `cargo install-update` also require an update or maintenance request; reviewing drift alone does not authorize them.
