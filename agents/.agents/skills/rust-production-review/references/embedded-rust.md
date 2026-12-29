# Rust compiled from strings

Review scoped Rust code, examples, build scripts, tests, fixture generators
and support programs that produce Rust. Check a driver-only change even if
the generated file never appears in Git. In standalone production review run
the check directly. In coordinated reviews `rust-style-hygiene` supplies the
evidence. Build and test reviewers reuse it and verify their own consumers.
Graph auditors inspect source and request reserved commands through the
validator. Synthesis consumes the accepted evidence.

## Local check

Use the selected Python interpreter and the installed skill. Pass explicit
`.rs` and `.py` paths from the supplied scope, including new files. Use the
corresponding captured bytes for a staged or historical review.

```sh
python -I "$SKILLS_ROOT/rust-production-review/scripts/embedded_rust.py" -- build.rs tests/driver.rs scripts/generate.py
```

The scanner reads files without running the reviewed programs. Exit 0 means
no candidates, 1 reports candidates, and 2 means incomplete inspection.
It uses Python syntax trees and a lexical pass over Rust. It follows common
assignments, Rust file writes, byte replacements, compiler stdin and simple
command wrappers. Cargo matches are file-local leads. Confirm the package,
target and features actually consume each candidate.

For Python drivers, trace `Path.write_text` through stored argument lists,
conditional `extend` calls and split executable/argv helpers such as
`run_safe_command("rustc", args)`. Check interpolated module paths for quotes
and backslashes that can change syntax. Distinguish a compiled unit from a
version probe or a different named input.

## Trace the compiler inputs

- Trace fixed strings, raw and byte literals, interpolation, formatting and
  replacements through variables, wrappers and temporary files. Inspect
  `rustc -`, Cargo, Clippy, doctests, `include!`, generated `OUT_DIR` files,
  build scripts and procedural macros. Follow unchanged callers and consumers.
  Manually inspect shell recipes, other host languages, indirect writes,
  branches, aliases, cross-file calls and macro expansion even after a clean scan.
- Fixed source embedded in a driver can escape rustfmt, editor checks and
  normal Rust review. With interpolation, data can become Rust syntax. Check
  whether a named module, existing fixture, typed argument or data file can
  express the variation. Keep intentional code generation when necessary.
  Verify input constraints, escaping, deterministic output, rebuild triggers
  and compilation under the supported configurations.
- Establish actual use. Parser samples, diff and routing inputs, diagnostics,
  notebook cells and source fingerprints can contain Rust without reaching a
  compiler. A named source copied byte-for-byte and a compiler version probe
  are ordinary cases. Preserve intentional compile-fail inputs and confirm
  the expected diagnostic.
- Retain compiler and target selection, features, edition, MSRV, offline
  and isolation settings, process status and diagnostics. Exercise the
  original behavior and its correction with real consumers when authorized.

Report the scope and command, source and consuming sites, fixed or dynamic
risk, replacement or justified exception, validation and remaining limits.
Include a clean result when supported. Report missing or stale evidence to
the coordinator. Never compile untrusted code just to classify it.
