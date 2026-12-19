---
name: python-error-handling
description: "Review Python failure contracts when exception translation, typed outcomes, recovery, cancellation, cleanup or diagnostic boundaries affect callers."
---

# Python Error Handling

Trace a failure from the operation that produces it to the caller that must
decide what to do. Review the supplied scope read-only unless fixes are
requested. Follow the parent review's scope and evidence contract.

## Choose The Paths

Start with changed failure behavior and the closest consumers. Include a
successful path as a control. For each materially different failure, identify
the trigger, the evidence available at that point, the caller's next action
and the state left behind. Follow indirect paths through callbacks, context
managers, retries, worker results and CLI adapters when relevant.

Leave routine input constraints to `python-parse-dont-validate`. Select this
pass when the caller's ability to distinguish, propagate, recover from or
report failures is at stake. Coordinate public compatibility with
`python-api-design`, command behavior with `python-cli-review`, and state
across components with `python-production-review`. Reuse their evidence.

## Check The Contract

- **Choose the channel by caller behavior.** Use existing domain types.
  A finite set of expected outcomes with different next actions can use a
  union of immutable variants carrying their own evidence. Parse raw records
  once, reject unknown states and consume the closed set exhaustively.
  Reserve `None` for a single understood absence. Keep natural Python
  exceptions for operations that cannot fulfill their contract.
- **Preserve distinctions that matter.** A built-in exception often suffices.
  Introduce a domain exception or a structured attribute when callers need a
  stable branch. Check for message parsing, lost metadata and changes to
  catchable base classes. A missing optional input may allow a default.
  An unreadable input or a missing dependency inside its loader can require
  a different action.
- **Check the extent of each handler.** Identify every expression in the
  protected region that can raise the caught type. A handler around both a
  lookup and a callback can turn a callback's `KeyError` into a false cache
  miss. Narrow the `try` or use `else`. Check handler ordering, exception
  groups and whether unexpected defects can masquerade as ordinary rejection.
- **Follow the cause.** Use bare `raise` to propagate the active exception and
  `raise DomainError(...) from exc` when translating it. Suppress displayed
  context deliberately. Check what reaches logs, tracebacks, exception notes,
  stdout, stderr and serialized reports. Preserve actionable context without
  exposing private inputs. Avoid logging the same failure at every layer.
- **Verify recovery.** Check whether effects committed before a failure,
  especially on timeout or interruption. Retry only when the failure is
  recoverable and repeating the operation is safe and bounded. Trace partial
  acquisition, rollback and cleanup failures. Watch for suppression by
  `finally`, `__exit__` or broad handlers. Preserve cancellation, interrupts
  and process exit through cleanup. Check that the primary failure remains
  diagnosable if cleanup also fails.

## Pytest Evidence

Use pytest exclusively. Retire `unittest` and `unittest.mock` in the reviewed
scope. In a read-only review, identify remaining uses and recommend their
replacement. When fixes are authorized, migrate `TestCase` methods to pytest
functions, setup and teardown to fixtures, and patches to `monkeypatch`
or small fakes. Update affected test commands. Preserve every scenario,
assertion, cleanup guarantee and platform check through the migration.

Use plain assertions and keep only the failing call inside `pytest.raises`.
Inspect `exc_info.value` for the exception type, structured fields and
`__cause__`. Check state after the context exits. Use `capsys` for Python
diagnostics and `tmp_path` for file effects. Follow
[Python test quality](../python-test-quality/SKILL.md) for broader test design.

Shell scripts and inline shell assertions are not tests. A recipe may launch
pytest. Keep setup, checks and cleanup in Python. Use existing coverage to
compare expected and unexpected failures without real external effects.

Carry the same failing input and expected caller response across passes.
When repairs are authorized, reuse the existing pytest case. Add a case
only for a distinct uncovered behavior. Once reproduced, fix the
implementation and rerun the case unchanged. If it still fails, stop
adding tests and trace the first incorrect decision. Keep the finding
open until the original behavior is corrected.

## Output

Lead with actionable findings in severity order. Cite the changed location,
trigger, propagation path, caller impact, smallest correction and evidence.
Distinguish reproduced behavior from inspection. Avoid findings based only on
style or a preference for custom exceptions. Report coverage and gaps even
when no findings remain.

Follow the [typed review contract](../review-graph/references/typed-results.md).
Keep conclusions blocked when required evidence is missing.
