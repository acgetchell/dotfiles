---
name: rust-cli-design
description: "Design or review Rust CLI behavior and library/CLI packaging, with validated arguments and deliberate dependency isolation."
---

# Rust CLI Design

Use this skill to design or audit Rust CLIs that sit beside reusable libraries. Prefer small, idiomatic binaries that parse raw arguments at the edge, convert them into validated command/config types, and keep CLI-only dependencies out of normal library builds.

## Core Decision

Inspect the workspace, package manifests and actual callers before choosing
how to isolate CLI dependencies.

- For a binary in a reusable library package, keep CLI-only dependencies
  optional and gate the binary with `required-features`. Use the established
  feature name. `cli` is a common choice for a new feature.
- For a separate binary package, keep CLI dependencies there. Application
  crates can provide the CLI by default.
- Trace notebook calls to the executable, language binding or library API
  they use. Preserve in-process workflows and their installation requirements.

## Packaging and Examples

Ensure the published package includes the sources of any advertised binary.
Keep the established file layout unless it obscures ownership or responsibilities.

Read [packaging and parsing examples](references/implementation-examples.md)
when adding a binary target or designing its argument-to-domain boundary.

## Parse-Don't-Validate Boundary

Raw clap structs are DTOs. Do not pass them into computation.

Parse raw arguments into an opaque validated command before execution. Keep
process exit/output handling at the edge and let terminal runners accept the
validated command.

Validation rules:

- Convert raw positive counts into `NonZero*` or stronger domain types before storing them in validated config.
- Convert dimension strings or numbers into enums or const-generic command variants before execution.
- Store only accepted paths, modes, counts, and output options in validated config.
- Keep passive report/output DTOs flat and serializable; do not reuse them as validated inputs.
- Choose error-enum exhaustiveness from the public compatibility policy. A module boundary alone does not require `#[non_exhaustive]`; adding it to an already published exhaustive enum can break callers.

## Fluent API Lens

Use fluent staging when it clarifies argument parsing and execution; it does not
require exposing an intermediate public stage without caller value.

Do not force internal runners into chains. Once validation has produced a proof-bearing command, named terminal functions such as `run_generate`, `run_stress`, `write_json_output`, or `emit_report` are clearer than deeply chained closures.

## CLI Output

For binaries, stdout/stderr writes are appropriate user-facing IO. If a repository bans `println!` or `eprintln!` in `src/`, use explicit locked handles:

```rust
let stdout = std::io::stdout();
let mut handle = stdout.lock();
writeln!(handle, "...")?;
```

Use stdout for machine-readable telemetry and requested artifacts. Use stderr for process-level errors.

For buffered stdin, use `stdin().lock()` directly as a `BufRead` source.
Check whether a second reader could consume input needed by a later stage.

When launching Windows children, assess `CommandExt::inherit_handles(false)`
if no inherited handles are needed. Verify redirected streams, EOF and
required handles on Windows. For native exit-code forwarding, check
`ExitCodeExt::from_raw` before narrowing a Windows status to eight bits.

## README Guidance

Keep the main README Quickstart aligned with the crate's primary audience.

- Lead with ordinary library usage for a reusable library.
- Document the actual invocation for diagnostics and notebooks. Show the
  relevant feature flag, workspace package, installed binary or repository
  recipe when they launch a process. Explain what extra dependencies it needs.
- For in-process notebooks, show the binding or library setup. Include CLI
  prerequisites only for steps that actually invoke the CLI.

## Validation

After changing CLI packaging or parse boundaries, choose the smallest
non-overlapping set of checks that covers the affected contracts. These examples
assume a library with an optional `cli` feature. Substitute the actual feature.
For a separate workspace binary, select it with `-p <binary-package>` in
the check and run commands. Omit `--features cli` when that package provides
the binary by default. Check the library's default features separately.

```bash
cargo check --no-default-features
cargo check --features cli --bin <name>
cargo clippy --workspace --all-targets --all-features -- -D warnings
cargo run --features cli --bin <name> -- --help
```

Also smoke-test at least one successful command and one rejected invalid argument path. For notebook-backed CLIs, execute or lint the notebook through the repository's notebook validator.

Avoid a ladder of overlapping test tiers solely for reassurance. Run focused
red/green checks when useful during a fix, then any required final aggregate gate
on the final source state even if it repeats those checks. Record the reason for
overlap without counting it as independent evidence. Reuse valid evidence where
the required validation contract permits it; overlap alone requires no approval
or command-surface escalation.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
