---
name: rust-cargo-hygiene
description: "Review Cargo declarations for dependency, feature, MSRV, lint, and publishing correctness when crate configuration changes."
---

# rust-cargo-hygiene

Rust-orchestrator passes use the shared [execution-v1 contract](../rust-review-orchestrator/references/execution-v1.md).

Treat the manifest as public API. Audit dependency scopes, default features,
MSRV, lint policy, semver and release readiness.

This skill owns declaration and release hygiene. Route source-level `cfg` agreement, feature/target matrix compilation, build scripts, generated code, cross-compilation, `no_std`, WASM, FFI/linking, and external-consumer proof to `rust-build-portability`; route workflow mechanics to `project-tooling-review`.

Route Clippy/Semgrep usefulness, overlap, rule retirement, and effective
static-analysis coverage to `project-tooling-review`; retain declaration and
release-compatibility checks here.

## Scope

Focus on newly added or modified files such as:

- `Cargo.toml` (root, workspace, and per-crate)
- `Cargo.lock` only when the lock file is committed (binary crates or workspace policy)
- `clippy.toml`, `rustfmt.toml`, `.cargo/config.toml`
- crate-root attributes (`#![deny(...)]`, `#![warn(...)]`, `#![forbid(...)]`)
- `rust-toolchain.toml`

For direct invocation, read [the standalone workflow](references/standalone-workflow.md).

Read
[`references/release-readiness.md`](references/release-readiness.md) only for
explicit release preparation, version-bump, or publish-readiness work. Never
change package or lockfile versions without that authorization.

## Review goals

### 1. Package metadata

Check:

- `name`, `version`, `edition`, `rust-version`, `description`, `license`, `repository`, `documentation`, `homepage`, `categories`, `keywords`, and `readme` are populated where appropriate for a published crate
- `version` follows semver and matches the changelog entry being prepared, when the task is explicitly release-preparation work
- `edition` is set explicitly and matches the rest of the workspace
- `rust-version` is present for any published crate that wants a meaningful MSRV
- `license` field agrees with `LICENSE`/`LICENSE-*` files in the repository

Flag:

- missing or stale metadata for a crate about to publish
- mismatched `version` between manifest and `CHANGELOG.md`
- license fields that disagree with the repository's license files

### 2. Dependencies

Check:

- runtime, build, and dev dependencies live in the right tables
- version specifiers are realistic: avoid `*`, avoid pinning to exact patch versions for libraries
- With Cargo 1.99 or later, edition 2024 members can override inherited
  `default-features`. Check the resolved feature graph for other edges
  re-enabling unwanted defaults.
- requested features match actual use
- optional dependencies have explicit feature gates
- shared dependencies use workspace inheritance consistently
- published crates pair intentional `path` or `git` sources with registry versions

Use the Git CLI by default for Cargo Git fetches. Check that Git is on the
selected PATH and that managed commands and CI inherit the intended transport.
For source changes, verify the locked revision against the intended upstream
even when Git rewrites the URL. Keep offline validation offline.

Flag:

- runtime use of items only enabled via dev/test
- accidental `default-features = true` on heavy ecosystem crates (e.g., `tokio`, `reqwest`, `serde`)
- duplicated dependencies between root and workspace members at different versions
- transitive features enabled implicitly that change behavior
- direct dependencies on yanked or deprecated versions

Use `cargo::unused_dependencies` as evidence for selected packages.
Review dev-dependencies separately and verify feature-only uses before removal.

### 3. Feature flag design

Check:

- features are additive: enabling a feature should not remove or replace functionality
- default features make sense for the broadest reasonable consumer
- internal "implementation detail" features are documented or prefixed (for example `_internal-*`) so they are clearly unstable
- features that flip safety, dependencies, or runtime behavior are clearly named
- removing or renaming a public feature is treated as a breaking change

Flag:

- non-additive features
- features that silently change MSRV
- public feature names that leak third-party crate names callers should not depend on

Route compilation of default, minimal, all, and curated feature combinations to `rust-build-portability`; this pass owns whether the manifest declares a coherent feature surface.

### 4. MSRV and toolchain

Check:

- `rust-version` and edition declarations are explicit and consistent across the published workspace
- `rust-toolchain.toml` is intentional and matches contributor expectations
- bumping MSRV is treated as at least a minor version change for libraries
- dependency policy does not make the declared MSRV meaningless without an explicit compatibility strategy

Route proof that source, dependencies, build scripts, proc macros, and generated code compile on the declared MSRV to `rust-build-portability`.

### 5. Lints and style configuration

Check:

- the `[lints]` table or crate-root attributes set a coherent baseline
- `#![forbid(unsafe_code)]` (or `[lints.rust] unsafe_code = "forbid"`) is set when the project's policy forbids unsafe; this is the right place for that policy, not a code review checklist
- `clippy.toml` rules are documented when non-default
- `rustfmt.toml` matches the project's formatting expectations
- `#![deny(missing_docs)]`, `#![deny(rustdoc::broken_intra_doc_links)]`, and similar are configured for published crates
- lint levels are consistent across workspace members through the workspace `[lints]` table

Flag:

- unsafe-policy crates that lack `forbid(unsafe_code)` enforcement
- per-file `#[allow(...)]` for lints that should be allowed crate-wide (or vice versa)
- workspace members that override workspace lint settings without justification

For temporary exceptions, assess `#[expect(lint, reason = "...")]`. Keep
`unfulfilled_lint_expectations` visible. Check which features and targets
actually trigger the lint before replacing conditional allowances.

### 6. Workspace and publishing

Check:

- `[workspace]` inheritance covers shared metadata, dependencies, and lints
- `publish = false` is set for internal-only crates
- `exclude`/`include` are set when the published tarball needs trimming
- `[package.metadata.docs.rs]` is configured when feature flags affect docs.rs builds
- workspace members that should not be published explicitly opt out

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
