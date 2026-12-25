---
name: rust-test-quality
description: "Review Rust tests and fixtures for meaningful failure detection, independent assertions, and reproducible regression evidence."
---

# Rust Test Quality

Rust-orchestrator passes use the shared [execution-v1 contract](../rust-review-orchestrator/references/execution-v1.md).

Strengthen tests that miss behavior, invariant, compatibility or safety failures.

## Ground Rules

- Follow repository-local frameworks, fixture placement, feature policy, commands, and diagnostic tooling.
- Default to changed tests plus the production risk they claim to cover.
- Keep public documentation completeness under `rust-api-docs`, source build-matrix correctness under `rust-build-portability`, and test/CI wiring under `project-tooling-review`.
- Do not require one doctest per public function. Require runnable examples for non-trivial public workflows and semver-relevant contracts where copied usage provides real evidence.
- Do not add a property, fuzz, compile-fail, Miri, Loom, or sanitizer framework merely for ceremony; use established tooling or add it only when the uncovered risk justifies the maintenance cost.
- Do not mutate git state without explicit authorization.

For direct invocation without a parent receipt, read
[standalone validation](references/standalone-validation.md).

## Workflow

### 1. Identify the failure the test must detect

For each changed behavior, name the incorrect implementation, invariant violation, compatibility break, panic, race, or scientific error the test should catch.

Reject tests that only execute code, check `is_ok()`/`is_err()`, assert a generic validity helper, or duplicate production logic as the oracle. Prefer exact outputs, state deltas, typed error variants and fields, independent properties, and observable public behavior.

### 2. Choose the right evidence level

Use:

- unit tests for local algorithms and private invariants
- integration tests for public package behavior and module boundaries
- doctests/examples for realistic downstream usage and import paths
- property or metamorphic tests for broad invariant-bearing input spaces
- fuzzing for parsers, serialization, unsafe boundaries, state machines, and complex mutation sequences
- compile-fail or `trybuild` tests for stable type, trait-bound, lifetime, macro, and misuse contracts
- model checking such as Loom for concurrency interleavings when established and warranted
- benchmarks only as performance evidence after correctness is asserted outside measured work

Prefer focused deterministic regressions for equivalent coverage.

### 3. Cover success, rejection, and failure atomicity

Check:

- smallest successful examples and exact expected results
- empty, boundary, malformed, unsupported, overflow-adjacent, non-finite, and degenerate inputs where relevant
- every meaningful typed rejection category
- public recoverable inputs return `Err`/`None` rather than panic
- failed setters, builders, transactions, repairs, and restores leave promised state unchanged
- operation sequences, inverse behavior, retry, drop rollback, and cache/index consistency
- a regression test exists for each fixed defect

Reserve panic tests for deliberate panic contracts. Assert typed recovery otherwise.

### 4. Make assertions independent and diagnostic

Prefer:

- direct equality or structured field assertions
- exact error variants plus relevant context
- `std::assert_matches!` for patterns with meaningful fields or guards when the
  actual `Debug` value helps diagnose failure
- analytical values, exact arithmetic, trusted independent implementations, or metamorphic properties
- canonical snapshots only when representation stability is part of the contract
- multiple nonfatal assertions when independent postconditions should all be reported

Avoid matching complete error prose, debug formatting, nondeterministic iteration order, or incidental storage layout unless explicitly promised.

### 5. Keep generated and stochastic evidence reproducible

Record failing seeds and minimize counterexamples. Keep generators within the intended domain unless testing rejection. Preserve discovered failures as deterministic regressions.

Property tests fail closed: reject only from raw facts independent of
production. After admission, unexpected `Err` fails with replay context—never
`prop_assume!`, `if let Ok`, or a successful
early return. Require deterministic success or enforced acceptance counts; test
unsupported domains as typed rejections. When affected property tests call fallible production code, read
[`references/fail-closed-property-testing-fixture.md`](references/fail-closed-property-testing-fixture.md)
for the required finding and repair.

For scientific or numerical behavior, cover supported dimensions/features and adversarial regimes with an oracle independent of the production path. Defer mathematical validity to `rust-scientific-correctness` while ensuring the test harness preserves its evidence.

### 6. Test compile and configuration contracts

Apply the [embedded Rust check](../rust-production-review/references/embedded-rust.md)
to fixtures and their drivers. Preserve real compiler outcomes and diagnostics.

When the project requires Cargo 1.101+, set `trim-paths = "all"` in
`[profile.test]`. Run path-sensitive tests. Locate fixtures independently
of `file!()` and diagnostics. Verify failures and source locations.

When public generics, macros, features, cfg-selected APIs, targets, MSRV, or downstream usage changes, check:

- minimal external consumers use only published paths and dependencies
- compile-pass cases exercise intended bounds, lifetimes, conversions, macros, and feature combinations
- compile-fail cases reject dangerous uses through stable categories rather than complete compiler prose
- default, no-default, all, and affected curated feature sets receive appropriate evidence
- doctests/examples do not compile only because of workspace, dev-dependency, or hidden feature context

`rust-build-portability` owns which configurations must build; this skill owns whether durable tests detect regression.

### 7. Test concurrency and unsafe boundaries proportionately

For concurrency, avoid timing-only sleeps; use barriers, channels, deterministic scheduling hooks, or model checking. Assert cancellation, shutdown, join/error propagation, and state consistency.

For unsafe/FFI or aliasing-sensitive code, use targeted regression tests and established Miri, sanitizer, or platform checks where they can exercise the actual assumption. A clean dynamic run supplements rather than proves soundness.

### 8. Check harness reliability

Verify:

- test discovery includes every intended case
- feature and cfg gates do not silently remove critical tests
- ignored tests have documented ownership and execution paths
- fixtures clean up and avoid order dependence
- expected-failure tests fail when the expected condition disappears
- fuzz/property regressions replay in ordinary validation when practical
- benchmark setup and correctness checks remain outside measured closures
- nonzero exits and diagnostic reports propagate through repository commands

## Finding Standard

For each finding, state what wrong implementation could still pass, the missing input/oracle/assertion/configuration, the smallest stronger test, and the command that demonstrates it.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
