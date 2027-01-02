---
name: python-test-quality
description: "Review Python tests and fixtures for meaningful assertions, isolation, failure coverage, efficient execution, and durable regression evidence."
---

# Python Test Quality

## Scope And Boundaries

Review tests and fixtures in the supplied scope. When invoked directly without
an exact parent scope, validation ledger, and result contract, read
[`references/standalone-workflow.md`](references/standalone-workflow.md).
Review-graph and Python-orchestrator dispatches already own that information.

- Review pytest structure, fixtures, assertions, parametrization, properties, determinism, regression evidence, and test configuration.
- Select for changed tests or fixtures, test or coverage reviews, or material evidence gaps. Focused execution alone does not require this skill.

## Behavior-Driven Structure

Use pytest exclusively. Flag `unittest`, `unittest.mock` and shell tests.
When authorized, migrate to pytest assertions, `pytest.raises`, fixtures and `monkeypatch`.
Recipes may launch pytest. Reject shell scripts and inline shell assertions
even inside pytest wrappers. Preserve native platform coverage.

Name the behavior. Make the starting state, action, expected effects and
unchanged guarantees clear. Given/When/Then comments are optional.

Before adding a fixture file, check [pytest alternatives](references/runtime-and-selection.md#choose-a-pytest-fixture).
Explain which behavior requires a separate program and which existing cases
can share setup or an explicitly selected module.

Prefer one behavioral reason to fail. Test public interfaces first. Exercise private helpers for otherwise unreachable parsing or transformation logic.

## Assertions

Assert complete relevant outcomes:

- returned values and domain state
- exception category and stable diagnostic fields or substrings
- stdout and stderr separately
- exit status
- emitted files, schemas, permissions, and ordering
- calls or effects at real integration boundaries
- state preserved after rejection or failure

Flag no-exception-only tests, truthiness where exact structure matters, broad `pytest.raises(Exception)`, snapshots that hide the contract, duplicated production logic in expected values, and mocks asserted instead of behavior.

## Boundary And Failure Scenarios

Cover normal, empty, minimal, duplicate, boundary, malformed, missing, extra, permission-like, timeout, and partial-failure cases as relevant. Verify rejected operations preserve prior valid state and do not publish partial files, cache entries, indexes, or external effects. Include retry-after-failure when operations are expected to be retryable.

For parser behavior, distinguish each actionable rejection category. For CLI behavior, assert output channels and exit status. For resources, exercise cleanup across exceptions, cancellation, and partial iteration where reachable.

## Properties And Stateful Testing

Use parametrization for a known finite matrix. Use Hypothesis when broad generated input, algebraic properties, parser variation, or operation sequences provide more confidence than enumerated examples.

Prefer invariants, round trips, metamorphic relations, model-based state machines, and independently derived oracles. Record minimized regression examples for important discovered failures. Constrain generators to meaningful domains and make assumptions visible.

Route scientific property selection and mathematical oracle validity to `python-scientific-review`.

## Determinism And Isolation

Control randomness, time, timezone, locale, environment, current directory, filesystem order, network, subprocesses, and services. Use explicit seeds or generator objects when exact replay matters. Avoid global random state and tests whose expected value comes from `now()`.

Use `tmp_path` for writes. Patch dependencies [where the caller looks them up](references/runtime-and-selection.md#choose-the-owning-boundary). Keep fixtures small and cohesive. Prevent mutable fixture sharing, import-order dependence, hidden environment requirements, and tests that read user data or machine-specific paths.

## Evidence Cost

Apply [DRY](../review-graph/references/dry.md) to setup while keeping oracles independent.

Require a distinct coverage gap before adding a case. For repairs, fix the
implementation and rerun the original case unchanged. A repeat failure
requires a revised diagnosis. Preserve integration coverage. Route pruning to
`python-simplification-review`. For expensive setup or selection changes, read
[runtime and selection](references/runtime-and-selection.md).

## Async, Concurrency, And Subprocess Evidence

Check fixtures for [embedded Python](../python-production-review/references/embedded-python.md).
Trace [changed arguments](references/runtime-and-selection.md#changed-subprocess-arguments) into unchanged doubles.

When relevant, test cancellation, timeout, shutdown, worker exceptions, backpressure, race-sensitive state, and cleanup. Avoid sleep-based synchronization when events, barriers, or deterministic fakes express the contract.

For subprocess code, distinguish command-not-found, timeout, nonzero exit, malformed output, and successful empty output. Assert the resulting diagnostic without leaking secrets.

When changed tests or fixtures run on Windows, or for other platform-sensitive
or byte-sensitive subprocess regressions, read
[platform regression evidence](references/platform-regression-evidence.md).
Inspect the fixture's own shell/path assumptions as well as production code;
unchanged Windows workflow configuration still makes this reference applicable.

## Packaging And Configuration Evidence

When build or install behavior is the contract, test built artifacts rather than only in-tree imports. Cover the minimal supported Python/platform/extra/configuration combinations that distinguish behavior, external entry points, package data, optional imports, and installed consumers.

Let `python-build-portability` choose the meaningful matrix. Own whether the resulting evidence is durable, specific, and maintainable.

## Coverage Triage

Use uncovered lines as prompts, not goals. Prioritize public behavior, error paths, parsers, state transitions, file/process effects, configuration branches, and historical bugs. Skip or justify exclusion of unreachable defensive code, impractical platform fallbacks, debug-only paths, and boilerplate dispatch.

Use `# pragma: no cover` or branch exclusions sparingly and with a reason. Route report-driven gap discovery to `codecov-test-gaps`.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
