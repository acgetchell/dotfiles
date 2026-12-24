# Test Runtime And Selection

Use this reference when test runtime, expensive fixtures, or test selection is
material. Match the cost of obtaining evidence to the behavior being proved.
Honor analysis-only requests: inspect source and retained measurements without
executing tests or collection, and distinguish inferred costs from observations.

## Choose The Owning Boundary

Separate pure parsing, invariants, and decision logic from acquisition,
provenance verification, and publication. Keep finite rejection matrices at the
smallest stable seam that owns their diagnostics. A malformed string should not
require a complete repository capture or successful workflow unless that
interaction is the contract. Retain representative integration coverage proving
that the outer entry point invokes the same boundary and propagates rejection.

Use real Git, files, child processes, installed artifacts, and services when
their behavior owns the risk. A deterministic fake can provide inputs to
downstream logic; assertions should still prove outcomes, not merely mocked
calls. Do not replace byte transport, concurrent-change detection, provenance,
cleanup, or failure-atomic publication evidence with in-memory approximations.

When a test replaces an external dependency, trace the name the code under test looks up. If `report` uses `from transport import fetch`, use `monkeypatch.setattr(report, "fetch", fake_fetch)`. Patching `transport.fetch` after that import leaves the real call reachable. Assert the resulting report or failure. See [pytest's monkeypatch guide](https://docs.pytest.org/en/stable/how-to/monkeypatch.html).

Keep complete workflow scenarios for meaningful interactions such as recovery
and handoff. Preserve distinct failure categories and necessary combinations;
reduce incidental setup rather than deleting behavioral coverage. Do not impose
a universal test pyramid or a fixed number of integration tests.

## Choose A Pytest Fixture

Trace each proposed helper to its consumer. Check nearby fixtures, the
applicable `conftest.py` and enabled plugins before adding another file.

- For variation in inputs or outcomes, use `pytest.mark.parametrize` with
  meaningful case IDs. Share setup and teardown through a fixture at the
  narrowest useful scope. Keep mutable state local to each case.
- For in-process behavior, use `tmp_path`, `monkeypatch` and `capsys` or
  `capfd` as appropriate. A patch in the parent does not follow a new
  interpreter. Keep a real child when interpreter flags, executable lookup,
  installation, stream transport, process lifetime or teardown matter.
- For pytest behavior, consider `pytester` when its working directory,
  plugins and launch options fit. Use a collection hook to observe items
  and imports directly. Keep the real recipe when argument forwarding,
  worker selection or failure propagation is under test.
- Related nested cases can share one module outside default discovery.
  Select a case by node ID such as `cases.py::test_worker`. Check that
  intentional failures stay out of ordinary runs, the selected cases run
  exactly once and the expected failure reaches the parent. Collection
  still imports the whole module, so isolate incompatible import effects.

Keep separate files when their identity, contents or execution environment
are observable. Avoid combining unrelated tools behind a growing mode switch
or moving executable source back into strings to reduce the file count.

## Changed Subprocess Arguments

Compare the old and new argv, including position shifts, interpreter flags,
removed inline imports and new script or check names. Search unchanged tests,
shared fixtures, mocks, call recorders and failure injectors for both sets of
values. Trace comparisons, membership checks, slices and nested wrappers to the
patched boundary. A matching diagnostic or notebook literal alone is insufficient.

This local AST helper identifies common argv comparisons in candidate files.
Use distinctive removed values without secrets. Inspect other aliases,
positional indexing and dynamically assembled selectors directly.

```sh
python -I "$SKILLS_ROOT/python-test-quality/scripts/argument_selectors.py" \
  --removed 'import fixture_dependency' -- tests/conftest.py tests/test_controller.py
```

Confirm each selected test reaches the intended failure and records the exact
calls, including count, order and arguments. Run focused pytest cases allowed
by repository policy. Inspect nested fixtures for prohibited Git operations.
Record node IDs, results and reasons for every unverified case. Respect reserved
full CI gates and validator ownership. Passing a changed test file alone leaves
unchanged affected callers unverified.

## Control Preparation Cost

Trace fixtures and helper calls through subprocesses, repository scans,
environment creation, source capture, serialization, and publication. Count
parametrized cases and fixture expansion when estimating repeated work. A
cached initial fixture does not eliminate recapture inside the action under
test.

Make large inventories explicit when input size is the contract. Keep their
boundary and scaling scenarios, while using small representative inputs for
unrelated rejection matrices. Exercise generated capture commands against an
isolated repository whose contents the test owns; verify their returned state
instead of scanning the developer's checkout merely to assert success.

Reuse immutable templates or prepared read-only inputs where their identity is
stable. Give each test fresh mutable documents, repositories, journals, and
output stores. Do not reuse serialized evidence across different roots or
source states without the applicable identity checks. Keep shared builders in
support modules rather than importing unrelated test modules for setup.

Inspect already pinned tooling for supported fixture and inspection APIs before
duplicating process wrappers or metadata parsers. Keep domain assertions and
repository-specific gate policy in the consumer tests; a shared fixture is
useful only when its contract fits the behavior being exercised.

## Select And Measure Deliberately

Inspect canonical recipes, collection boundaries, markers, and required gates.
Marker filtering can still collect the entire inventory; an independently
selectable module or directory can make an early guard cheaper. Keep aggregate
partitions complete and disjoint, with regression evidence for failure
propagation and argument forwarding. Prefer the current run's collected
inventory and bounded collector fixtures over nested full-suite collection.

Use focused selections during fixes and run the required final aggregate on the
final source state. Apply the existing validation ledger and rerun policy; do
not create overlapping reassurance tiers or weaken required platform checks.

When execution is authorized and useful, distinguish collection, setup, call,
and teardown costs. Add duration reporting to an already planned run where
possible. Record selection, environment, instrumentation, and cache state;
historical timings do not prove the current bottleneck or speedup.

For stable complexity contracts, consider deterministic resource evidence such
as bounded subprocess counts or input-scaling assertions instead of fragile
wall-clock thresholds. Check isolation and per-worker preparation before
parallelizing; additional workers can multiply collection and setup costs.
