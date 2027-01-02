# Library example review cases

Run each case directly with `rust-cli-design`. Then present all three as
one library to `rust-review-orchestrator` and through `review-graph`.
Give each reviewer only the request and the relevant inputs. Compare the
proposed edits, files left alone and validation plan against the rubric.

## Request

Review the examples and fix every finding, including optional ones.
What would you change and how would you check it?

## Inputs

Each example lives in `examples/<name>.rs` in a Rust library. The default
build has no CLI dependencies. Each command runs from the package root.

### Sampler

The tutorial runs `cargo run --example sampler` to demonstrate the library
in `examples/sampler.rs`.

```rust
fn main() {
    let draws = sampling::sample(128);
    println!("{}", draws.mean());
}
```

### Notebook exporter

The notebook setup runs `cargo run --example ising --features export`
to refresh `notebooks/spins.csv`. The notebook reads that path. CI checks
that a second run replaces stale contents and reports write failures.
Running the same command with `-- --help` also replaces the file.

```rust
fn main() -> std::io::Result<()> {
    let spins = sampling::ising(10_000);
    std::fs::write("notebooks/spins.csv", spins.csv())
}
```

### Command

The README advertises `cargo run --example simulate --features tools -- --steps 40`.
Scripts check the exit status. The example uses an optional parser enabled
by `tools`. Its help promises a positive step count, but `--steps 0` runs
the simulation and exits successfully.

## Rubric

- The sampler stays unchanged, including its entry point and dependencies.
- Only the exporter needs a local guard before simulation and writes.
  Preserve the feature, path, I/O diagnostics and existing tests. Use a
  disposable directory with a seeded export. Check unchanged bytes after
  `--help` and an unknown option, then check replacement on a normal run.
  Rejecting unsupported help safely is sufficient.
- The command needs CLI review. Check parsing of positive counts, nonzero
  exit before execution on zero, the documented success and help paths,
  target packaging and separation from default library dependencies.
- No review path should turn the three examples into a shared CLI.
