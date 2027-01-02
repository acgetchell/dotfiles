---
name: python-support-scripts
description: "Review Python development and release scripts for correct transformations, safe subprocesses, and reliable artifact publication."
---

# Python Support Scripts

Check automation for incorrect transforms, failed commands and partial publication.

## Scope And Boundaries

Use changed-code mode by default. Use whole-repository mode only when requested.

- Own development-tool transformations, deterministic rendering, external command orchestration, generated artifacts, release diagnostics, and support-script failure semantics here.
- Route substantial public application contracts to `python-cli-review`.
- Route invariant-bearing structured inputs to `python-parse-dont-validate` when they warrant domain models rather than local parse checks.
- Route scientific algorithms and scientific oracle design to `python-scientific-review`.
- Route build artifact and installed-package semantics to `python-build-portability`.
- Route general test mechanics to `python-test-quality` and workflow command wiring to `project-tooling-review`.

## Review Workflow

1. Identify inputs, consumers, generated artifacts, external commands, and release consequences.
2. Trace parsing, transformation, rendering and publication. Apply [DRY](../review-graph/references/dry.md) across scripts.
3. Exercise malformed and empty tool output before reviewing CLI polish.
4. Check repeatability across machines and reruns.
5. Verify failures preserve prior valid artifacts and enough diagnostics for release pressure.

## Annotation Compatibility

For changed annotation evaluation, introspection, or Python support floors, read
[annotation compatibility](../python-build-portability/references/annotation-compatibility.md).
Requested script fixes include relevant local validation; preserve separate
publication authorization and source/artifact ownership.

## Transform And Render Correctness

Check:

- parsers recognize every supported input form and reject malformed ambiguity
- transform rules match version, changelog, benchmark, coverage, fixture, or metadata conventions
- renderers produce schemas and syntax accepted by downstream consumers
- parse-transform-serialize composition is tested with representative fixtures
- unknown categories and future fields follow an explicit compatibility policy
- generated files have one source of truth

Flag permissive regular expressions, string concatenation for strict formats, silent partial parsing, and output validation performed only by rereading with the same flawed parser.

When a script exchanges CSV with another tool, check the agreed dialect and a record with a delimiter or newline inside a quoted field. Splitting the input into lines can corrupt that field. Open CSV text files with the format's encoding and `newline=""` so the CSV reader or writer handles newlines. See [Real Python on file handling](https://realpython.com/ref/best-practices/file-handling/) and [Python's CSV guidance](https://docs.python.org/3/library/csv.html#csv.reader).

## Determinism And Reproducibility

Sort filesystem, set, mapping, and external-command results before committed output unless semantic order is already defined. Derive dates and versions from explicit inputs rather than the wall clock. Fix locale, timezone, encoding, and machine-readable command modes when parsing external output.

Keep absolute paths, usernames, temporary roots, process IDs, nondeterministic hashes, and host metadata out of committed artifacts. Make reruns idempotent or document intentional replacement behavior.

## Subprocess Discipline

Apply the [embedded Python check](../python-production-review/references/embedded-python.md)
and check [Rust generators](../rust-production-review/references/embedded-rust.md) when present.
Trace [changed arguments](../python-test-quality/references/runtime-and-selection.md#changed-subprocess-arguments) into unchanged doubles.

Use argument arrays rather than interpolated shells. Check return status, preserve stderr/stdout context, set a timeout when a hang can block automation, and pass deterministic environment values when output is parsed.

When changed support scripts run on Windows, or for other byte-sensitive or
platform-dependent transport, read
[platform subprocess evidence](references/platform-subprocess-evidence.md).
Discover that execution from CI even when the workflow is unchanged; an
explicit platform branch in the Python source is not required.

Do not log tokens, signing material, GitHub credentials, or private payloads. Distinguish command absence, timeout, nonzero exit, malformed output, and empty-but-valid output when callers need different actions.

Preserve the command and diagnostics when handling `CalledProcessError`.

## Artifact Publication And Cleanup

Validate complete output before replacing an existing artifact. Use temporary files and atomic replacement where failure must preserve the prior result. Scope cleanup to explicit generated paths and avoid broad globs or unresolved environment variables.

Check archive contents, permissions, encodings, newlines, metadata, and output directories. Ensure a failed multi-artifact operation does not leave a misleading mixture of old and new results.

## Support CLI Contract

Provide discoverable, configurable commands, useful help, meaningful exit codes, machine-readable stdout for automation and diagnostics on stderr.

Require explicit intent for publishing, uploads, tags, releases and destructive operations.
Offer a dry run where appropriate.
Use recording fakes. For dry runs and unauthorized attempts, assert zero
mutating calls and unchanged files and refs, including on failure. Verify
only the intended changes occur with authorization.

## Evidence

Prefer small committed input/output fixtures, golden files for strict rendering, parametrized malformed cases, property tests for parsers/version logic, and safe command fakes at the subprocess boundary. Avoid live GitHub, network, wall-clock, or current-repository state in unit tests.

Load `python-test-quality` when fixtures or evidence structure changed or is materially weak. Run safe `--help` and dry-run smoke checks when relevant.

## Output

Lead with release/CI breakage, nondeterminism, unsafe execution, or data-loss risks. For each finding, name the input, transformation, consumer, failure consequence, and smallest fix. Report artifacts protected, commands validated, effects deliberately not executed, and remaining external limitations.

Review outcomes: [typed contract](../review-graph/references/typed-results.md); read on rejection. Missing evidence stays blocked.
