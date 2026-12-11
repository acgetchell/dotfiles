"""Run an exact argument vector with portable, execution-side timing evidence."""

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, assert_never

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TextIO


def _valid_arguments(argv: object) -> bool:
    """Accept immutable subprocess arguments with a nonempty executable."""
    return isinstance(argv, tuple) and bool(argv) and all(isinstance(arg, str) and "\0" not in arg for arg in argv) and bool(argv[0])


@dataclass(frozen=True)
class Launch:
    """A coordinator-supplied command; no shell parsing or environment rewriting."""

    argv: tuple[str, ...]
    working_directory: str

    def __post_init__(self) -> None:
        """Require a complete native argument vector and a usable directory before recording an attempt."""
        if not _valid_arguments(self.argv):
            msg = "argv must be a nonempty string array with an executable"
            raise ValueError(msg)
        directory = self.working_directory
        if not isinstance(directory, str) or "\0" in directory or not Path(directory).is_absolute() or not Path(directory).is_dir():
            msg = "working_directory must name an existing absolute directory"
            raise ValueError(msg)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate launch fields before constructing an argument specification."""
    fields: dict[str, object] = {}
    for name, value in pairs:
        if name in fields:
            msg = "duplicate launch field"
            raise ValueError(msg)
        fields[name] = value
    return fields


def read_launch(path: Path) -> Launch:
    """Reject ambiguous inputs and unsupported wrapper options before execution."""
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(value, dict) or set(value) != {"schema_version", "argv", "working_directory"}:
        msg = "expected schema_version, argv, and working_directory only"
        raise ValueError(msg)
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        msg = "unsupported launch schema"
        raise ValueError(msg)
    argv = value["argv"]
    if not isinstance(argv, list):
        msg = "argv must be a nonempty string array with an executable"
        raise ValueError(msg)  # noqa: TRY004 - a malformed JSON field is a launch specification error.
    return Launch(tuple(argv), value["working_directory"])


def _record(stream: TextIO, event: dict[str, object]) -> None:
    """Write one JSON line, flush it, and sync the receipt to disk before proceeding."""
    stream.write(json.dumps(event, ensure_ascii=True, allow_nan=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def _stop(process: subprocess.Popen[bytes]) -> int:
    """Terminate a running child, escalate to a kill after five seconds, and reap its exit status."""
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
    try:
        return process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


@dataclass(frozen=True, slots=True)
class _LaunchFailed:
    """The OS did not start a child, so no process exit code exists."""

    error_type: str
    errno: int | None


@dataclass(frozen=True, slots=True)
class _Completed:
    """The child exited or was terminated by a signal."""

    exit_code: int


@dataclass(frozen=True, slots=True)
class _Interrupted:
    """The wrapper was interrupted and reaped the child's final status."""

    exit_code: int


def _run(launch: Launch) -> _LaunchFailed | _Completed | _Interrupted:
    """Return one terminal outcome with only the evidence this path can produce."""
    try:
        # Inherit all three streams and the environment; never use shell=True.
        process = subprocess.Popen(launch.argv, cwd=launch.working_directory)  # noqa: S603 -- exact authorized dispatch arguments
    except (OSError, UnicodeEncodeError) as error:
        return _LaunchFailed(type(error).__name__, error.errno if isinstance(error, OSError) else None)

    try:
        return _Completed(process.wait())
    except KeyboardInterrupt:
        try:
            code = _stop(process)
        except KeyboardInterrupt:
            process.kill()
            code = process.wait()
        return _Interrupted(code)


def execute(launch: Launch, stream: TextIO) -> int:
    """Keep the child's raw exit code in the receipt and return the corresponding shell status."""
    _record(
        stream, {"schema_version": 1, "event": "attempt-started", "argv": launch.argv, "working_directory": launch.working_directory, "platform": sys.platform}
    )
    started = time.monotonic_ns()
    outcome = _run(launch)
    event: dict[str, object] = {"event": "finished", "elapsed_seconds": (time.monotonic_ns() - started) / 1_000_000_000}
    match outcome:
        case _LaunchFailed(error_type, errno):
            event.update(status="launch-failed", command_started=False, exit_code=None, error_type=error_type, errno=errno)
            status = 2
        case _Completed(code):
            event.update(status="completed", command_started=True, exit_code=code)
            status = 128 - code if os.name == "posix" and code < 0 else code
        case _Interrupted(code):
            event.update(status="interrupted", command_started=True, exit_code=code)
            status = 130
        case _ as unreachable:
            assert_never(unreachable)
    _record(stream, event)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    """Create a new private JSONL receipt and run one command.

    Return 74 on receipt I/O failure. Inspect the receipt before retrying because
    the command may already have run.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="coordinator-approved launch JSON")
    parser.add_argument("--receipt", type=Path, required=True, help="new absolute path approved for timing evidence")
    args = parser.parse_args(argv)
    try:
        launch = read_launch(args.input)
        if not args.receipt.is_absolute():
            msg = "receipt path must be absolute"
            raise ValueError(msg)
    except (OSError, ValueError, RecursionError):  # fmt: skip
        print("run_timed: invalid or unreadable launch specification; command not started", file=sys.stderr)
        return 2
    try:
        fd = os.open(args.receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            return execute(launch, stream)
    except OSError:
        print("run_timed: timing receipt unavailable; inspect existing evidence before retrying", file=sys.stderr)
        return 74


if __name__ == "__main__":
    raise SystemExit(main())
