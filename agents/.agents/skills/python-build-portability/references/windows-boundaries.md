# Windows Source And Fixture Boundaries

Apply this review to changed code and fixtures exercised on Windows, including
unpackaged repository tooling. Inspect unchanged CI configuration to identify
the actual shell, Python version, and native tools.

Trace native Python paths through the configured shell. Git Bash/MSYS `$PWD`,
Windows drive/UNC paths, separators, case, quoting, spaces, and non-ASCII names
need not have identical string representations. Compare filesystem identity
when that is the contract; use explicit normalization only for a defined
textual format. A fixture that compares a shell's cwd string to `str(Path)`
needs this review even if production code already handles paths correctly.

`OSError` renders filenames with repr-style quoting and escaping, so Windows
backslashes can be doubled in diagnostics. Distinguish that representation from
application messages that deliberately print raw paths.

`Path.write_text()` can translate LF to CRLF on Windows; Git's
`core.autocrlf=false` does not control Python writes. Identify whether the
contract requires unchanged bytes or text with a specified newline convention.
Route fixture construction and regression assertions to
`python-test-quality/references/platform-regression-evidence.md`.

Treat `readlink()` output as an OS representation, not a round trip of the
argument passed to `symlink_to()`. Windows may return a substitution path with
the `\\?\` prefix. Use `link.samefile(expected_target)` for an existing target's
identity; do not strip prefixes as a general normalization rule. Relative link
targets are relative to the link's parent, not the process cwd.

Review executable lookup (`.exe`, `.cmd`, `PATHEXT`, shebangs), symlink
privileges, open-file replacement/deletion, and encoding/newline behavior where
the changed boundary depends on them. Route durable fixture evidence to
`python-test-quality` and support-process transport to `python-support-scripts`.

## Working Directory And Pytest Teardown

Trace each process working directory change to the point that restores it.
Check that the process leaves the temporary project **before cleanup starts**,
on success and on exceptions. [Windows locks the current directory](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-setcurrentdirectory#remarks),
so removing the tree can fail even when the test body passes. A nested
directory such as `project.root / "src"` is enough to block cleanup.

Follow fixture dependencies and context manager exits. In this failing
example, `project` depends on `monkeypatch`. Pytest [tears down yield fixtures
in reverse order](https://docs.pytest.org/en/stable/how-to/fixtures.html#teardown-cleanup-aka-fixture-finalization),
so the temporary project context tries to delete the tree before the shared
`monkeypatch` restores the working directory.

```python
@pytest.fixture
def project(monkeypatch):
    with temporary_project() as project:
        monkeypatch.setenv("PROJECT_ROOT", str(project.root))
        yield project


def test_build(project, monkeypatch):
    original = Path.cwd()
    monkeypatch.chdir(project.root)
    build()
    assert Path.cwd() == original  # Fails even on POSIX.
```

Accept `monkeypatch.chdir` when restoration precedes deletion. Here a nested
`monkeypatch.context()` restores the directory on either exit path and leaves
the fixture's environment patch intact.

```python
def test_build(project, monkeypatch):
    original = Path.cwd()
    with monkeypatch.context() as local:
        local.chdir(project.root)
        build()
    assert Path.cwd() == original
```

For a directory change alone, prefer `with contextlib.chdir(project.root):`
on Python 3.11+. In a portable regression, compare `Path.cwd()` with the
original directory immediately after the operation and before fixture
teardown. Catch an expected exception **outside** the directory scope so the
check also exercises unwinding. Run the [pytest examples](../scripts/test_windows_boundaries.py)
on native Windows as well to verify cleanup.

## Paths In Generated Command Files

For runtime code, fixture generators, and installed-consumer tests, trace the
Python string through the generated file's grammar, then through any shell,
to the child's argument list. Prefer passing the path as an argument or
environment value. If it must appear in the file, use that format's literal
or serializer. Shell quoting takes effect only after the file parses.

For example, Just reads backslash escapes in double-quoted strings. Its
single-quoted literal preserves the backslashes in this fixed test path. For
arbitrary paths that can contain the quote delimiter, pass the value as data.
The [runnable pytest example](../scripts/test_windows_boundaries.py) generates
a Justfile with `target='C:\apps with spaces\python.exe'` and runs it with
`just` and the environment's `python` on `PATH`. The child reports its argument
list as JSON so the test can check the exact path on both success and exit 37.
Exercise the real path on native Windows as well when the consumer must find
or launch that executable.

## Imports And Platform Targets

Trace both import-time and call-time use of platform-specific standard-library
modules and constants, including helper entry points launched by filename or
with `-I -S`. Guard the implementation's imports and uses, not only its callers.
Where the checker supports a Windows target, run it before native CI using the
project's locked version, strictness, configuration, and file-selection flags.
For example, run this from the `research-repo-tools` root to check its
calibration launcher and the consumer tests that exercise it.

```sh
uv run --locked --group dev ty check --python-platform win32 \
  --error all --no-force-exclude --no-respect-ignore-files \
  src/research_repo_tools/_calibration_process.py \
  tests/performance/public_calibration_consumer.py \
  tests/performance/test_public_calibration.py
```

Adapt the paths and flags to the project. Include callbacks and fixture
generators reached from the affected entry points. Record the command, host,
target, outcome, and commit SHA or content identity for a dirty tree (including
relevant untracked files). If review or CI edits change covered code, tests,
fixtures, checker configuration, or the locked toolchain, rerun the affected
check and hand off the new identity. Record native Windows job results and
their revisions separately from this static check.

## Stream And Process Boundaries

Trace producer, spool or pipe, forwarder, caller, and diagnostic output for both
stdout and stderr. Check binary mode at every boundary, short reads/writes,
buffering, shared stream ordering, descriptor/handle inheritance, delete sharing,
and cleanup while descendants retain handles. A binary final consumer cannot
repair bytes changed earlier. Separate Python text/newline translation from
Windows CRT descriptor modes; do not infer a specific transformation from a
generic byte-mismatch assertion.

Filename visibility does not establish immediate readability. On Windows a
rename can make the new name visible before the renamer closes its DELETE
handle; another process's ordinary read open can fail without compatible
`FILE_SHARE_DELETE`. Review `exists()`/notification-then-open handshakes and
completion files as well as output payloads. Prefer a protocol that does not
need a conflicting open, or establish the required sharing explicitly. See
[Microsoft's rename-stage explanation](https://devblogs.microsoft.com/oldnewthing/20211022-00/?p=105822).

Exercise successful output, expected validation failures, child failure, and
timeouts while preserving the same literal CRLF/non-UTF-8 payload and stream
ownership. An expected nonzero status must be caused by the expected failure:
an unrelated forwarder or cleanup error must not satisfy a missing-marker test.
Include callable helpers and their real subprocess fixtures even when the
workflow or helper was not changed in the patch.

## Native Failure Diagnosis

Start with the failed job's actual output and preserve the existing regression
contract. If assertions hide decisive values, obtain bounded diagnostic evidence
before choosing a fix.

For a byte mismatch, inspect bounded evidence such as lengths, the first differing
offset, and small escaped prefix/suffix windows. Keep large payloads and private
output out of logs. Preserve the original payload and assertion; add diagnostic
context instead of normalizing away CRLFs, accepting partial output, or weakening
expected success. For ordering failures, identify which process writes each
stream and how completion is synchronized before changing buffering or timing.

Run the implicated existing regression early on the native platform where
practical, without removing it from the complete source and installed suites.
Follow the required checks for the fixed commit; queued jobs and successful
startup probes do not establish package or platform correctness.

If a local model is used, demonstrate its sensitivity to the
defective boundary and leave native confirmation explicit. A successful retry
does not by itself explain or resolve an intermittent failure. If the log lacks
the decisive values, say that the cause is unproven and collect those values
rather than presenting a guess as a Windows fix.

Inspect native Windows CI evidence supplied by the coordinator; report missing,
stale, or failed evidence as a gap. A passing local run or path model cannot
resolve a native Windows failure. Preserve the failing job/step and require
current native evidence before claiming the Windows fix is verified.
