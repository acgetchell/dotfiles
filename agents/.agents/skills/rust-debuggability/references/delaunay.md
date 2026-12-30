# Delaunay review examples

These regression scenarios come from [dotfiles #581](https://github.com/acgetchell/dotfiles/issues/581).
Use the historical names to find the behavior or its replacement. Verify the
checked-out implementation before reporting a defect.

## When a debug switch selects work

| Control and entry point | Flag this behavior | Preferred design and regression |
| --- | --- | --- |
| `DELAUNAY_DEBUG_VALIDATE_LOCATE` in `src/triangulation/insertion.rs` | A second point-location walk after insertion can fail through `?` after the mutation succeeded. Even a successful replay doubles the walks. | Trace the original location witness. Use an input that needs one walk and a probe that would fail on a second. Require one walk, the same returned key and identical final cells, vertices and adjacency. |
| `DELAUNAY_FORCE_GLOBAL_NEIGHBOR_REBUILD` in `src/triangulation/repair.rs` | A diagnostic branch replaces local repair with a global rebuild. A valid final mesh can hide this change. | Keep any intentional global strategy explicit. Run local repair with an empty frontier, count global calls and neighbor writes, and compare unrelated neighbor slots. Expect zero calls, zero writes and unchanged slots at every verbosity. |
| `DELAUNAY_STRICT_INSPHERE_CONSISTENCY` in `src/geometry/robust_predicates.rs` and `src/delaunay/property_validation.rs` | A check changes a predicate result into an error or scans past the caller's bound. | Exercise a disagreement on each side of the scan limit. Check the predicate result and visited prefix independently. |

For the predicate, fix the order and a positive scan limit `n`. Choose a
prefix with no earlier stopping condition. Repeat both cases with diagnostics
off, at DEBUG and at TRACE.

1. **Inside the bound.** At zero-based index `n - 1`, use a witness where
   the ordinary predicate succeeds and a comparison disagrees. Require the
   original sign and validation outcome. A diagnostic mismatch must never
   introduce an error. For a genuine predicate failure, also check the exact
   variant, witness and source chain at each setting.
2. **Outside the bound.** Put the disagreement at index `n`. Record the
   evaluated keys and call counts. Require exactly the first `n` evaluations
   and zero visits to the disagreeing witness, even with diagnostics enabled.

For each case, explicitly request a separate comparison on the known witness.
Verify both predicate outcomes, including any typed errors, the ordered
simplex, query key and orientation convention needed to replay them.
Retain a stable snapshot identifier if keys can be recycled. If the bound
ends the scan early, report the unexamined suffix. Agreement on the prefix
alone cannot establish agreement everywhere. Use `rust-scientific-correctness`
to assess which result is correct.

## Replace a boolean with a target

For `DELAUNAY_REPAIR_DEBUG_FACETS`, reject unconditional coordinate collection,
printing the whole mesh, or a string-only failure whose keys appear only in a
log. Here is an illustrative fixed-size case for flip repair. Adapt the types
to the crate. The caller can match the failure without collecting events.

```rust
use std::cell::LazyCell;
use std::fmt;

use tracing::{debug, trace};

const FACETS: &str = "delaunay::repair::facets";

#[derive(Debug, PartialEq)]
enum RepairError {
    MissingNeighbor { facet: u64, vertex_keys: [u64; 3] },
}

fn observe_failure(
    error: &RepairError,
    coordinates: impl FnOnce(&[u64; 3]) -> Option<[[f64; 3]; 3]>,
) {
    let RepairError::MissingNeighbor { facet, vertex_keys } = error;
    debug!(target: FACETS, facet = *facet, ?vertex_keys, reason = "missing_neighbor");

    let sample = LazyCell::new(|| coordinates(vertex_keys));
    trace!(
        target: FACETS,
        facet = *facet,
        coordinates = ?fmt::from_fn(|f| fmt::Debug::fmt(&*sample, f)),
    );
}
```

Call this on the original result with
`result.inspect_err(|error| observe_failure(error, |keys| mesh.sample(keys)))`.
A subscriber-only `event_enabled!` guard would skip the `log` fallback.
The field uses [`fmt::from_fn`](https://doc.rust-lang.org/std/fmt/fn.from_fn.html)
(Rust 1.93+) to wait until a consumer formats it.
[`LazyCell`](https://doc.rust-lang.org/std/cell/struct.LazyCell.html)
runs the lookup at most once per event, even with multiple formatters.
On older toolchains, use a local `Debug` implementation with equivalent
behavior. Use a bounded, read-only, non-panicking lookup on a stable
snapshot. Avoid logging or taking locks from the formatter.
If unavailable, report the missing sample and preserve the original error.
Only include coordinates when disclosure is permitted. Pass a redacted
projection or omit the field for sensitive data.

Use this synchronous scope in a tracing application or isolated harness
with `tracing-subscriber`'s `fmt` and `env-filter` features. The caller
chooses the output layer. For stderr, call
`investigate(tracing_subscriber::fmt::layer().with_writer(std::io::stderr), repair)`.
The [fallback probe](log-compatibility.md) supplies a recording layer.

If unrelated callers depend on `tracing`'s fallback to `log`, installing
even a temporary subscriber can silence them. Keep the investigation in
a separate process in that configuration.

`RUST_LOG=off,delaunay::repair::facets=debug` selects the decision. Switch
to `trace` to include the sample. Use the application's configuration
error policy for invalid directives. [`EnvFilter::from_default_env`](https://docs.rs/tracing-subscriber/latest/tracing_subscriber/filter/struct.EnvFilter.html#method.from_default_env)
ignores invalid directives.

```rust
fn investigate<T>(
    output: impl tracing_subscriber::Layer<tracing_subscriber::Registry> + Send + Sync + 'static,
    repair: impl FnOnce() -> T,
) -> T {
    use tracing_subscriber::{EnvFilter, layer::SubscriberExt};

    let subscriber = tracing_subscriber::registry()
        .with(output)
        .with(EnvFilter::from_default_env());
    tracing::subscriber::with_default(subscriber, repair)
}
```

## Whose budget is it?

- **Cavity reduction.** Caching the first caller's environment choice in a
  process-wide cell freezes it for later calls. Accept a per-operation
  diagnostic context. Keep the reduction strategy independent of the filter.
- **Ridge fan dumps.** A global one-shot lets A silence B. For a one-dump
  policy, allocate one slot per repair, cap the number of entries and record
  omissions. Let participating workers claim that repair's slot jointly.
  Spend it only on an eligible dump. A new repair gets a fresh slot.
- **Duplicate detection.** Resetting a global counter at entry corrupts
  concurrent totals. Define what counts as a duplicate. Sum worker-local
  counts once after joining, or pass the same operation-owned counter to
  participating workers. Report overflow explicitly. Return a snapshot to
  the owner before discarding the context. Keep lifetime totals separate.

Overlap two distinct operations, then start a third. Each should receive
its own first eligible dump and expected counts, including when the previous
operation failed. See [scoped capture](scoped-capture.md) for the test pattern.
