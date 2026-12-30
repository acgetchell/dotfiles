---
name: rust-debuggability
description: "Implement or review Rust tracing, logging, diagnostic switches, failure reports and telemetry for behavior changes, hidden costs and leaks across callers."
---

# Rust Debuggability

Rust-orchestrator passes use the shared [execution-v1 contract](../rust-review-orchestrator/references/execution-v1.md).

Let a caller investigate one operation. With the same inputs and policy,
varying diagnostics must preserve the result, error contract, state, selected
algorithmic work and other callers' diagnostics. Check those properties even
when the final values happen to agree.

## Follow each control to its effects

Start with the requested change and its callers. Find who sets the switch,
its default, parsing and precedence, when it is sampled and who can reset it.
Search for the literal name, aliases, macros and wrapper methods. Follow
cached environment reads (`OnceLock`, lazy statics), propagated options and
callbacks through **both** arms of each branch, including early returns,
fallbacks, error conversions and cleanup. Inspect examples, tests and
benchmarks for alternate setup or hidden dependencies. Compare relevant
features, compile-time level caps, `cfg`, debug assertions and release builds.

Classify each effect separately. Split mixed controls at the decision point.

| Effect | What to check |
| --- | --- |
| Logging | Emit facts already known at the decision. Let the caller filter them. |
| Diagnostic work | Bound and defer snapshots, formatting or extra checks. Give fallible replays and comparisons their own explicit report API. |
| Metrics | Identify the counted operation, owner, lifetime, limit, overflow and reset behavior. Keep diagnostic counters independent of algorithm budgets. |
| Algorithm policy | Make strategy, validation strength, retries and scan limits explicit choices with documented results and failures. |
| Workload input | Keep seeds, sizes, datasets and benchmark iterations in the caller's input. Hold them fixed for comparisons. |

Preserve intentional policy and input controls when removing logging flags.
Check compatibility before retiring an environment variable. Read the
[Delaunay review examples](references/delaunay.md) for mixed switches,
failure witnesses, target selection and per-operation limits.

## Put evidence where the caller can use it

- **Typed errors** carry the actionable category, object or operation key,
  minimal observed and expected facts, and relevant source chain even without
  a subscriber. Preserve the original failing witness through conversion.
- **Diagnostic reports** return requested comparisons, counterexamples or
  bounded samples with scope, coverage and truncation. Expose an incomplete
  probe separately from the original result. Never let a probe's `?` turn
  completed work into a failure.
- **Traces** explain the path taken. Use stable subsystem targets and named
  fields. Correlate operations with a span or ID. Use DEBUG for the decision
  and reason, TRACE for bounded detail. Keep secrets and sensitive inputs out
  of all three channels. Check derived `Debug`, automatic argument recording
  and source messages before exposing data.

Keep the existing facade when it supports the contract. Libraries emit
events. Leave subscriber or logger installation, filters, destinations and
`RUST_LOG` to applications and harnesses. Avoid global initialization and
process logging preferences in library code. Check bridges for duplicate
events or eager evaluation. With `log`, use [`log_enabled!`](https://docs.rs/log/latest/log/macro.log_enabled.html)
with the event's target and level for expensive preparation.

For a single `tracing` event, put fields inside the macro so it can check
subscriber interest and any `log` fallback. Cached interest can still
evaluate fields on other threads. Defer expensive debug values until
formatting and memoize per event when multiple consumers can request them.
For subscriber-only preparation outside the macro, such as building a
bounded set of events, match target, level, event kind and field names with
[`tracing::event_enabled!`](https://docs.rs/tracing/latest/tracing/macro.event_enabled.html).
This guard cannot see a `log`-only consumer. A
[metadata check](https://docs.rs/tracing/latest/tracing/macro.enabled.html#usage)
can disagree with the actual callsite. Test the configured filters. Never
make correctness, permission to disclose data or required bookkeeping
depend on enablement. Watch for formatting under locks, consumed iterators,
RNG draws, cache mutation and discarded telemetry callbacks.

## Verify isolation and behavior

A target selects a subsystem. To investigate one call, filter a shared
subscriber by operation span or scope the subscriber to that operation.
First check [`log` compatibility](references/log-compatibility.md) if callers
rely on fallback. Even a temporary subscriber can disable that path across
the process after the scope exits. Isolate the probe in a subprocess.
Adding an ID only to the output still makes every caller pay for collection.
Keep counters and dump budgets local unless aggregation is explicit. Define
what nested calls inherit and how scope exits on error, unwind or cancellation.
A global atomic can be race-free while letting the first caller consume
everyone's sample.

Use the [scoped capture pattern](references/scoped-capture.md) for subscriber
tests, worker propagation or legacy environment controls. For async work,
check [polling and cancellation](references/scoped-capture.md#check-who-drops-a-cancelled-future)
separately. Verify which subscriber receives events from destructors.

Compare disabled, DEBUG and TRACE on identical successful and failing inputs.
For other facades or optional callbacks, use their equivalent settings.
Measure ordinary work independently of events. Count expensive diagnostic
construction separately. Overlap OFF and TRACE callers and verify each
caller's counts, captured events and scope restoration.

In review, show the control-to-effect path with source locations, the
observable difference, a minimal correction and the regression that would
detect it. Distinguish tested configurations from gaps. Stay read-only for
review requests. For implementation, follow the repository's focused checks.

Use `rust-error-variants` for failure taxonomy and conversions,
`rust-test-quality` for regression strength, `rust-concurrency-async` for task
lifetimes, `rust-invariant-state-transitions` for rollback and
`rust-invariant-performance` for measured costs.

On rejection, read the [typed review contract](../review-graph/references/typed-results.md). Missing evidence stays blocked.
