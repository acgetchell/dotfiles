"""Run an exact argument vector with portable, execution-side timing evidence."""

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, assert_type

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from typing import TextIO

    from doi_pipeline import DoiEvidence, DoiPlan


def _doi_contract() -> type[DoiPlan]:
    """Load the adjacent DOI contract only for DOI operations."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scientific-citation-audit" / "scripts"))
    try:
        from doi_pipeline import DoiPlan  # noqa: PLC0415
    finally:
        sys.path.pop(0)
    return DoiPlan


def _valid_arguments(argv: object) -> bool:
    """Accept immutable subprocess arguments with a nonempty executable."""
    return isinstance(argv, tuple) and bool(argv) and all(isinstance(arg, str) and "\0" not in arg for arg in argv) and bool(argv[0])


def _valid_write_paths(paths: object) -> bool:
    return isinstance(paths, tuple) and all(
        isinstance(item, tuple)
        and len(item) == 2
        and isinstance(item[0], str)
        and "\0" not in item[0]
        and Path(item[0]).is_absolute()
        and ".." not in Path(item[0]).parts
        and item[1] in ("file", "directory", "log")
        for item in paths
    )


@dataclass(frozen=True)
class Launch:
    """A coordinator-supplied process and optional graph write grants."""

    argv: tuple[str, ...]
    working_directory: str
    write_paths: tuple[tuple[str, str], ...] | None = None

    def __post_init__(self) -> None:
        """Require a complete native argument vector and a usable directory before recording an attempt."""
        if not _valid_arguments(self.argv):
            msg = "argv must be a nonempty string array with an executable"
            raise ValueError(msg)
        if self.write_paths is not None and not _valid_write_paths(self.write_paths):
            msg = "write_paths must contain absolute output paths"
            raise ValueError(msg)
        directory = self.working_directory
        if not isinstance(directory, str) or "\0" in directory or not Path(directory).is_absolute() or not Path(directory).is_dir():
            msg = "working_directory must name an existing absolute directory"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class DoiLaunch:
    """A Python operation with an immutable inventory and exclusive report."""

    plan: DoiPlan
    working_directory: str

    def __post_init__(self) -> None:
        """Check direct construction and deserialization before the attempt starts."""
        plan_type = _doi_contract()
        directory = self.working_directory
        if (
            not isinstance(self.plan, plan_type)
            or not isinstance(directory, str)
            or not Path(directory).is_dir()
            or Path(directory).resolve() != Path(directory)
        ):
            msg = "invalid DOI working directory or plan"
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


def read_launch(path: Path, *, expected_digest: str) -> Launch | DoiLaunch:
    """Reject ambiguous inputs and unsupported wrapper options before execution."""
    content = path.read_bytes()
    if "sha256:" + sha256(content).hexdigest() != expected_digest:
        msg = "launch bytes differ from the approved dispatch"
        raise ValueError(msg)
    value = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(value, dict) or set(value) not in (
        {"schema_version", "argv", "working_directory"},
        {"schema_version", "argv", "working_directory", "write_paths"},
        {"schema_version", "doi_plan", "working_directory"},
    ):
        msg = "expected schema_version, working_directory and exactly one of argv or doi_plan"
        raise ValueError(msg)
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        msg = "unsupported launch schema"
        raise ValueError(msg)
    if "doi_plan" in value:
        plan_type = _doi_contract()
        return DoiLaunch(plan_type.from_document(value["doi_plan"]), value["working_directory"])
    argv = value["argv"]
    if not isinstance(argv, list):
        msg = "argv must be a nonempty string array with an executable"
        raise ValueError(msg)  # noqa: TRY004 - a malformed JSON field is a launch specification error.
    if "write_paths" in value and not isinstance(value["write_paths"], dict):
        msg = "write_paths must map absolute paths to output types"
        raise ValueError(msg)
    return Launch(tuple(argv), value["working_directory"], tuple(value["write_paths"].items()) if "write_paths" in value else None)


def _record(stream: TextIO, event: dict[str, object]) -> None:
    """Write one JSON line, flush it, and sync the receipt to disk before proceeding."""
    stream.write(json.dumps(event, ensure_ascii=True, allow_nan=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def _signal_tree(process: subprocess.Popen[bytes], *, force: bool) -> None:
    """Signal the private POSIX group even after leader exit, falling back to a live launcher if the group is absent or unsupported."""
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
            return
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            if force:
                process.kill()
            else:
                process.terminate()


def _stop(process: subprocess.Popen[bytes], *, interrupted: bool = False) -> int:
    """Reap the launcher and signal surviving members of its private group on POSIX. Other hosts can stop only the launcher."""
    # A reaped POSIX launcher can leave workers holding a log open, even on normal exit.
    if not interrupted and isinstance(process.returncode, int):
        if os.name == "posix":
            _signal_tree(process, force=True)
        return process.returncode
    _signal_tree(process, force=False)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    finally:
        _signal_tree(process, force=True)
    return process.wait()


@dataclass(frozen=True, slots=True)
class _LaunchFailed:
    """The OS did not start a child, so no process exit code exists."""

    error_type: str
    errno: int | None


@dataclass(frozen=True, slots=True)
class _DoiFailure:
    """The DOI operation failed before it could publish a report."""

    diagnostic: str
    errno: int | None


@dataclass(frozen=True, slots=True)
class _Interrupted:
    """The child status is unknown if interrupted during the launch handshake."""

    exit_code: int | None
    status: int = 130


def _interrupt_status(error: KeyboardInterrupt) -> int:
    """Distinguish the CLI's SIGTERM from a regular keyboard interrupt."""
    return 128 + signal.SIGTERM if error.args == (signal.SIGTERM,) else 130


def _reap_abandoned(process: subprocess.Popen[bytes]) -> None:
    """Handle failed handoffs without signalling an already cleaned group a second time."""
    if process.returncode is None:
        _stop(process)


@contextlib.contextmanager
def _defer_launch_interrupts() -> Generator[None]:
    """Deliver timer interrupts once the new child has an owner, without masking signals in the child."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    pending: int | None = None

    def remember(signum: int, _frame: object) -> None:
        nonlocal pending
        pending = pending or signum

    def deliver() -> None:
        if pending is not None:
            raise KeyboardInterrupt(pending)

    with contextlib.ExitStack() as handlers:
        # Run last, after restoring both handlers, including when Popen raises.
        handlers.callback(deliver)
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(signum)
            if previous is signal.default_int_handler or previous is _terminate:
                handlers.callback(signal.signal, signum, previous)
                signal.signal(signum, remember)
        yield


def _spawn(launch: Launch, resources: contextlib.ExitStack) -> subprocess.Popen[bytes]:
    """Start standalone commands in a private session on POSIX. Confined launches require a supported POSIX host."""
    if launch.write_paths is None:
        with _defer_launch_interrupts():
            child = subprocess.Popen(launch.argv, cwd=launch.working_directory, start_new_session=os.name == "posix")  # noqa: S603 -- standalone native argv
            resources.callback(_reap_abandoned, child)
        return child
    if os.name != "posix":
        msg = "graph command isolation requires macOS or Linux"
        raise OSError(msg)
    # The error pipe closes on exec. A setup failure is a blocked launch,
    # never a result attributed to a validator that did not start.
    # Give each process tree private scratch without granting the shared
    # system temporary directory or retaining scratch as review evidence.
    scratch = str(Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="validator-"))).resolve())
    environment = {**os.environ, "TMPDIR": scratch, "TEMP": scratch, "TMP": scratch}
    grants = {**dict(launch.write_paths), scratch: "directory"}
    from confine_writes import prepare_outputs  # noqa: PLC0415 - standalone launches do not use platform isolation.

    rollback = resources.enter_context(contextlib.ExitStack())
    prepare_outputs(grants, rollback, resources)
    child = _start_confined(launch, grants, environment, resources)
    rollback.pop_all()
    return child


def _start_confined(launch: Launch, grants: dict[str, str], environment: dict[str, str], resources: contextlib.ExitStack) -> subprocess.Popen[bytes]:
    """Commit prepared outputs only after the helper reports a successful exec."""
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb"), _defer_launch_interrupts():
            helper = Path(__file__).with_name("confine_writes.py")
            args = (sys.executable, "-I", "-S", "-B", str(helper), str(write_fd), json.dumps(grants), *launch.argv)
            child = subprocess.Popen(  # noqa: S603 -- trusted helper and approved arguments
                args, cwd=launch.working_directory, env=environment, pass_fds=(write_fd,), start_new_session=True
            )
            # Reap before removing outputs or scratch, including during the handoff to wait().
            resources.callback(_reap_abandoned, child)
        result = reader.read()
    if result != b"ready":
        child.wait()
        number = result.removeprefix(b"ready")
        raise OSError(int(number) if number.isdigit() else None, "could not confine or start validator")
    return child


def _run(launch: Launch) -> int | _LaunchFailed | _Interrupted:
    """Return one terminal outcome with only the evidence this path can produce."""
    resources = contextlib.ExitStack()
    try:
        try:
            process = _spawn(launch, resources)
        except KeyboardInterrupt as interrupt:
            return _Interrupted(None, _interrupt_status(interrupt))
        except (OSError, UnicodeEncodeError) as error:
            return _LaunchFailed(type(error).__name__, error.errno if isinstance(error, OSError) else None)

        try:
            process.wait()
            return _stop(process)
        except KeyboardInterrupt as interrupt:
            try:
                code = _stop(process, interrupted=True)
            except KeyboardInterrupt:
                _signal_tree(process, force=True)
                code = process.wait()
            return _Interrupted(code, _interrupt_status(interrupt))
    finally:
        try:
            resources.close()
        except OSError as error:
            print(f"run_timed: validator cleanup failed: {error}", file=sys.stderr)


def _run_doi(launch: DoiLaunch) -> DoiEvidence | _DoiFailure | _Interrupted:
    from doi_pipeline import execute_doi  # noqa: PLC0415 - already loaded from the adjacent skill.

    try:
        with contextlib.chdir(launch.working_directory):
            return execute_doi(launch.plan)
    except Exception as error:  # noqa: BLE001 - every started operation needs a terminal failure receipt.
        diagnostic = f"{type(error).__name__}: {error}" if isinstance(error, (OSError, ValueError)) else type(error).__name__
        print(f"DOI execution failed: {diagnostic}", file=sys.stderr)
        return _DoiFailure(diagnostic, error.errno if isinstance(error, OSError) else None)
    except KeyboardInterrupt as interrupt:
        status = _interrupt_status(interrupt)
        return _Interrupted(status, status)


def execute(launch: Launch | DoiLaunch, stream: TextIO) -> int:
    """Keep the child's raw exit code in the receipt and return the corresponding shell status."""
    attempt: dict[str, object] = {
        "schema_version": 1,
        "event": "attempt-started",
        **({"doi_plan": launch.plan.to_document()} if isinstance(launch, DoiLaunch) else {"argv": launch.argv}),
        "working_directory": launch.working_directory,
        "platform": sys.platform,
    }
    if isinstance(launch, Launch) and launch.write_paths is not None:
        attempt["write_paths"] = dict(launch.write_paths)
    _record(stream, attempt)
    started = time.monotonic_ns()
    outcome = _run_doi(launch) if isinstance(launch, DoiLaunch) else _run(launch)
    event: dict[str, object] = {"event": "finished", "elapsed_seconds": (time.monotonic_ns() - started) / 1_000_000_000}
    match outcome:
        case _LaunchFailed(error_type, errno):
            event.update(status="launch-failed", command_started=False, exit_code=None, error_type=error_type, errno=errno)
            status = 2
        case int(code):
            event.update(status="completed", command_started=True, exit_code=code)
            status = 128 - code if os.name == "posix" and code < 0 else code
        case _DoiFailure(diagnostic, errno):
            event.update(status="completed", command_started=True, exit_code=2, failure={"diagnostic": diagnostic, "errno": errno})
            status = 2
        case _Interrupted(code, status):
            event.update(status="interrupted", command_started=True if code is not None else None, exit_code=code)
        case report:
            # Keep the standalone shell timer independent of the citation skill.
            assert_type(report, "DoiEvidence")
            event.update(status="completed", command_started=True, exit_code=report.exit_code, report_digest=report.report_digest)
            status = report.exit_code
    try:
        _record(stream, event)
    except OSError:
        if "report_digest" in event:
            print(json.dumps(event, allow_nan=False), file=sys.stderr, flush=True)
        raise
    return status


def main(argv: Sequence[str] | None = None) -> int:
    """Create a new private JSONL receipt and run one command.

    Return 74 on receipt I/O failure. Inspect the receipt before retrying because
    the command may already have run.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="coordinator-approved launch JSON")
    parser.add_argument("--launch-digest", required=True, help="SHA-256 from the coordinator-approved dispatch")
    parser.add_argument("--receipt", type=Path, required=True, help="new absolute path approved for timing evidence")
    args = parser.parse_args(argv)
    try:
        launch = read_launch(args.input, expected_digest=args.launch_digest)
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


def _terminate(signum: int, _frame: object) -> None:
    """Use the interrupt cleanup path for POSIX termination of this CLI."""
    raise KeyboardInterrupt(signum)


if __name__ == "__main__":
    if os.name == "posix":
        signal.signal(signal.SIGTERM, _terminate)
    raise SystemExit(main())
