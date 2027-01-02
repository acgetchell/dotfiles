"""Exercise the validation timer through native processes and executor shells."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import run_timed
from confine_writes import prepare_outputs

if TYPE_CHECKING:
    from typing import TextIO

RUNNER = Path(run_timed.__file__).resolve()
CHILD = str(Path(__file__).with_name("timing_child.py"))


class TimingRun:
    """Own one launch specification and its receipt in a path containing spaces."""

    def __init__(self, root: Path) -> None:
        """Keep launch inputs and receipts outside the repository."""
        self.root = root
        self.source = root / "launch input.json"
        self.receipt = root / "timing receipt.jsonl"

    @property
    def digest(self) -> str:
        return "sha256:" + sha256(self.source.read_bytes()).hexdigest()

    def launch(self, action: str = "noop", *arguments: str, executable: str = sys.executable) -> list[str]:
        """Write an exact native Python command and return the wrapper invocation."""
        spec = {"schema_version": 1, "argv": [executable, CHILD, action, *arguments], "working_directory": str(self.root)}
        self.source.write_text(json.dumps(spec), encoding="utf-8")
        return [sys.executable, str(RUNNER), "--input", str(self.source), "--launch-digest", self.digest, "--receipt", str(self.receipt)]

    def events(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.receipt.read_bytes().splitlines()]


@pytest.fixture
def timing(tmp_path: Path) -> TimingRun:
    root = tmp_path / "validation timing"
    root.mkdir()
    return TimingRun(root.resolve())


def _run_cli(argv: list[str] | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=15)  # noqa: S603 -- fixture-owned arguments


def test_direct_launch_requires_valid_arguments_and_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="argv"):
        run_timed.Launch(("",), str(tmp_path))
    with pytest.raises(ValueError, match="working_directory"):
        run_timed.Launch((sys.executable,), str(tmp_path / "missing"))


def _shell_invocation(name: str, argv: list[str]) -> list[str] | str:
    executable = shutil.which(name)
    if executable is None:
        if os.name == "nt":
            pytest.fail(f"required native executor {name} unavailable")
        pytest.skip(f"native {name} unavailable")
    if name == "cmd":
        # cmd consumes a raw command line. Avoid a second round of C runtime escaping.
        return f'"{executable}" /d /s /c "{subprocess.list2cmdline(argv)}"'
    if name in {"powershell", "pwsh"}:
        command = "& " + " ".join("'" + argument.replace("'", "''") + "'" for argument in argv) + "; exit $LASTEXITCODE"
        return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
    return [executable, "-c", shlex.join(argv)]


@pytest.mark.parametrize("executor", ["direct", *(("cmd", "powershell", "pwsh") if os.name == "nt" else ("bash", "zsh"))])
def test_native_executor_preserves_exit_arguments_environment_and_streams(timing: TimingRun, monkeypatch: pytest.MonkeyPatch, executor: str) -> None:
    arguments = ("", "two words", "quotes\"'", "$HOME; & | %PATH%", "café", "trailing\\") if executor == "direct" else ("", "literal $;&|%", "two words")
    argv = timing.launch("probe", *arguments)
    monkeypatch.setenv("TIMING_TEST_VALUE", "inherited fixture value")
    outcome = _run_cli(argv if executor == "direct" else _shell_invocation(executor, argv))
    assert outcome.returncode == 23, outcome.stderr
    assert json.loads(outcome.stdout) == {"argv": list(arguments), "cwd": str(timing.root), "env": "inherited fixture value"}
    assert outcome.stderr == "child stderr\n"
    assert b"inherited fixture value" not in timing.receipt.read_bytes()
    start, finish = timing.events()
    assert start["event"] == "attempt-started"
    assert finish["exit_code"] == 23
    elapsed = finish["elapsed_seconds"]
    assert isinstance(elapsed, float)
    assert elapsed >= 0.1


@pytest.mark.parametrize(
    "failure", ["FileNotFoundError", pytest.param("UnicodeEncodeError", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX argv"))]
)
def test_launch_failure_is_not_an_executed_command_failure(timing: TimingRun, failure: str) -> None:
    code = "touch"
    argv = timing.launch(code, executable=str(timing.root / "nonexistent-executable")) if failure == "FileNotFoundError" else timing.launch(code, "\ud800")
    outcome = _run_cli(argv)
    assert outcome.returncode == 2
    assert outcome.stderr == ""
    assert not (timing.root / "child-started").exists()
    start, finish = timing.events()
    assert start["event"] == "attempt-started"
    assert finish["status"] == "launch-failed"
    assert finish["error_type"] == failure
    assert finish["exit_code"] is None
    assert finish["command_started"] is False
    if failure == "UnicodeEncodeError":
        assert finish["errno"] is None


def test_command_exit_two_is_still_an_executed_failure(timing: TimingRun) -> None:
    outcome = _run_cli(timing.launch("exit", "2"))
    assert outcome.returncode == 2
    finish = timing.events()[1]
    assert finish["status"] == "completed"
    assert finish["command_started"] is True
    assert finish["exit_code"] == 2


def test_preflight_rejects_invalid_specs_before_launch(timing: TimingRun, subtests: pytest.Subtests, capsys: pytest.CaptureFixture[str]) -> None:
    argv = timing.launch("touch")[2:]
    valid = json.loads(timing.source.read_bytes())
    invalid = {
        "wrapper": {"timing_wrapper": "time -p"},
        "environment": {"environment": {}},
        "boolean version": {"schema_version": True},
        "string command": {"argv": "just ci"},
        "unknown grant on existing directory": {"write_paths": {str(timing.root): "other"}},
        "unnamed grant": {"write_paths": [str(timing.root)]},
        "empty argv": {"argv": []},
        "empty program": {"argv": [""]},
        "nul": {"argv": ["bad\0program"]},
        "relative": {"working_directory": "."},
        "missing": {"working_directory": str(timing.root / "missing")},
    }
    cases = {name: json.dumps({**valid, **changes}) for name, changes in invalid.items()}
    cases["duplicate key"] = '{"schema_version": 1, ' + json.dumps(valid)[1:]
    cases["deep nesting"] = "[" * 1_000_000 + "]" * 1_000_000
    for name, content in cases.items():
        with subtests.test(case=name):
            timing.source.write_text(content, encoding="utf-8")
            argv[argv.index("--launch-digest") + 1] = timing.digest
            assert run_timed.main(argv) == 2
            output = capsys.readouterr()
            assert output.out == ""
            assert output.err == "run_timed: invalid or unreadable launch specification; command not started\n"
            assert not (timing.root / "child-started").exists()
            assert not timing.receipt.exists()


def test_stdout_redirect_is_not_a_launch_contract(timing: TimingRun) -> None:
    argv = timing.launch("exit", "1")
    output = timing.root / "data & notes.json"
    output.write_bytes(b"original")
    spec = json.loads(timing.source.read_bytes())
    timing.source.write_text(json.dumps({**spec, "stdout_path": str(output)}), encoding="utf-8")
    argv[argv.index("--launch-digest") + 1] = timing.digest
    assert _run_cli(argv).returncode == 2
    assert not timing.receipt.exists()
    assert output.read_bytes() == b"original"


def test_receipt_failure_prevents_execution_and_preserves_old_evidence(timing: TimingRun) -> None:
    argv = timing.launch("touch")[2:]
    timing.receipt.write_bytes(b"prior evidence\n")
    assert run_timed.main(argv) == 74
    assert timing.receipt.read_bytes() == b"prior evidence\n"
    argv[-1] = str(timing.root / "absent" / "receipt.jsonl")
    assert run_timed.main(argv) == 74
    assert not (timing.root / "child-started").exists()


def test_monotonic_clock_supplies_duration(timing: TimingRun, monkeypatch: pytest.MonkeyPatch) -> None:
    readings = iter((100_000_000_000, 102_500_000_000))
    monkeypatch.setattr(run_timed, "time", SimpleNamespace(monotonic_ns=readings.__next__))
    assert run_timed.main(timing.launch()[2:]) == 0
    assert timing.events()[1]["elapsed_seconds"] == 2.5


def test_stdin_and_binary_output_are_not_reencoded(timing: TimingRun) -> None:
    argv = timing.launch("binary")
    outcome = subprocess.run(argv, input=b"data", capture_output=True, check=False, timeout=10)  # noqa: S603 -- fixture-owned arguments
    assert outcome.returncode == 0
    assert outcome.stdout == b"data\x00\xff\r\n"
    assert outcome.stderr == b""


def test_late_receipt_failure_does_not_reclassify_or_repeat_execution(
    timing: TimingRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = timing.launch("append")[2:]
    record = run_timed._record

    def fail_final_record(stream: TextIO, event: dict[str, object]) -> None:
        if event["event"] == "finished":
            message = "fixture exception text"
            raise OSError(message)
        record(stream, event)

    monkeypatch.setattr(run_timed, "_record", fail_final_record)
    assert run_timed.main(argv) == 74
    assert (timing.root / "child-started").read_bytes() == b"x"
    assert len(timing.events()) == 1
    assert capsys.readouterr().err == "run_timed: timing receipt unavailable; inspect existing evidence before retrying\n"


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert path.exists(), "child did not reach the handshake"


def test_polling_preserves_the_original_success_receipt(timing: TimingRun) -> None:
    with subprocess.Popen(timing.launch("wait"), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:  # noqa: S603 -- fixture-owned arguments
        try:
            _wait_for(timing.root / "ready")
            assert process.poll() is None
            assert len(timing.events()) == 1
            (timing.root / "release").touch()
            assert process.communicate(timeout=5) == (b"", b"")
            assert process.returncode == 0
            recorded = timing.receipt.read_bytes()
            process.poll()
            process.wait()
            assert timing.receipt.read_bytes() == recorded
            start, finish = timing.events()
            assert start["event"] == "attempt-started"
            assert finish["status"] == "completed"
            assert finish["command_started"] is True
            assert finish["exit_code"] == 0
        finally:
            (timing.root / "release").touch()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal return codes")
def test_signal_exit_retains_raw_code(timing: TimingRun) -> None:
    outcome = _run_cli(timing.launch("terminate"))
    assert outcome.returncode == 128 + signal.SIGTERM
    finish = timing.events()[1]
    assert finish["exit_code"] == -signal.SIGTERM
    assert finish["status"] == "completed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX runner-only interrupt delivery")
@pytest.mark.parametrize(("action", "interrupt"), [("ready", signal.SIGINT), ("tree", signal.SIGINT), ("tree", signal.SIGTERM)])
def test_interruption_is_not_success_or_not_run(timing: TimingRun, action: str, interrupt: signal.Signals) -> None:
    argv = timing.launch(action)
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:  # noqa: S603 -- fixture-owned arguments
        try:
            _wait_for(timing.root / "ready")
            process.send_signal(interrupt)
            try:
                assert process.communicate(timeout=10) == (b"", b"")
            except subprocess.TimeoutExpired:
                if os.name == "posix" and action == "tree":
                    with suppress(ProcessLookupError):
                        os.kill(int((timing.root / "descendant").read_text()), signal.SIGKILL)
                raise
            assert process.returncode == 128 + interrupt
            start, finish = timing.events()
            assert start["event"] == "attempt-started"
            assert finish["event"] == "finished"
            assert finish["status"] == "interrupted"
            assert finish["command_started"] is True
            assert finish["exit_code"] != 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphaned process group")
def test_cleanup_stops_descendant_after_launcher_exit(timing: TimingRun) -> None:
    """A worker retaining stdout must not outlive its reaped launcher and the receipt."""
    with subprocess.Popen([sys.executable, CHILD, "tree"], cwd=timing.root, start_new_session=True, stdout=subprocess.PIPE) as process:  # noqa: S603
        try:
            _wait_for(timing.root / "ready")
            process.kill()
            code = process.wait(timeout=10)
            assert run_timed._stop(process) == code
            assert process.communicate(timeout=2)[0] == b""
        finally:
            if os.name == "posix":
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


@pytest.mark.parametrize("force", [True, False])
def test_without_group_signaling_only_a_live_launcher_is_signaled(monkeypatch: pytest.MonkeyPatch, *, force: bool) -> None:
    calls: list[str] = []
    launcher: Any = SimpleNamespace(poll=lambda: None, kill=lambda: calls.append("kill"), terminate=lambda: calls.append("terminate"))
    monkeypatch.setattr(run_timed, "os", SimpleNamespace(name="nt"))
    run_timed._signal_tree(launcher, force=force)
    assert calls == ["kill" if force else "terminate"]
    launcher.poll = lambda: 0
    run_timed._signal_tree(launcher, force=force)
    assert calls == ["kill" if force else "terminate"]


def test_second_interrupt_reaps_child_and_records_completion(timing: TimingRun, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = timing.launch("sleep")
    launch = run_timed.read_launch(timing.source, expected_digest=timing.digest)
    assert isinstance(launch, run_timed.Launch)
    with subprocess.Popen(launch.argv, cwd=launch.working_directory) as process:  # noqa: S603 -- fixture-owned arguments
        wait = process.wait
        interrupts = iter((True, True))

        def interrupted_wait(timeout: float | None = None) -> int:
            if next(interrupts, False):
                raise KeyboardInterrupt
            return wait(timeout=timeout)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(run_timed.subprocess, "Popen", lambda *_args, **_kwargs: process)
                patch.setattr(process, "wait", interrupted_wait)
                try:
                    outcome = run_timed.main(argv[2:])
                except KeyboardInterrupt:
                    pytest.fail("a second interrupt escaped without recording completion")
            assert outcome == 130
            assert process.returncode is not None
            start, finish = timing.events()
            assert start["event"] == "attempt-started"
            assert finish["event"] == "finished"
            assert finish["status"] == "interrupted"
            assert finish["command_started"] is True
            assert finish["exit_code"] == process.returncode != 0
            elapsed = finish["elapsed_seconds"]
            assert isinstance(elapsed, float)
            assert elapsed >= 0
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Graph write isolation runs on Linux and macOS")
def test_confined_validator_cannot_change_retained_metadata(tmp_path: Path) -> None:
    retained = tmp_path / "retained"
    retained.write_bytes(b"original")
    before = retained.stat()
    grants = ((str(tmp_path / "outputs"), "directory"), (str(tmp_path / "exact"), "file"), (str(tmp_path / "unused"), "log"))
    launch = run_timed.Launch((sys.executable, CHILD, "metadata"), str(tmp_path), grants)
    with (tmp_path / "receipt").open("x", encoding="utf-8") as stream:
        assert run_timed.execute(launch, stream) == 0
    assert (tmp_path / "exact").read_text() == "valid"
    assert not (tmp_path / "unused").exists()
    assert (tmp_path / "outputs/result").read_text() == "done"
    assert retained.stat().st_mode == before.st_mode
    assert retained.stat().st_mtime_ns == before.st_mtime_ns


def test_interrupted_startup_does_not_claim_an_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(run_timed, "_spawn", interrupted)
    launch = run_timed.Launch((sys.executable, "-V"), str(tmp_path))
    receipt = tmp_path / "receipt"
    with receipt.open("x", encoding="utf-8") as stream:
        assert run_timed.execute(launch, stream) == 130
    started, finished = map(json.loads, receipt.read_bytes().splitlines())
    assert started["event"] == "attempt-started"
    assert finished["status"] == "interrupted"
    assert finished["command_started"] is None
    assert finished["exit_code"] is None


@pytest.mark.parametrize("fault", ["preflight", "later-grant", "exec"])
def test_failed_confinement_preserves_unstarted_workspace(tmp_path: Path, fault: str) -> None:
    if sys.platform not in {"linux", "darwin"}:
        pytest.skip("Graph write isolation runs on Linux and macOS")
    retained = tmp_path / "kept"
    retained.write_bytes(b"original")
    binary = tmp_path / "invalid-executable"
    binary.write_bytes(b"invalid executable")
    binary.chmod(0o700)
    grants = [(str(tmp_path / "new" / "report"), "file"), (str(tmp_path / "build"), "directory")]
    argv = (str(binary),)
    if fault != "exec":
        argv = (sys.executable, CHILD, "build")
        # This child passes preflight, then its parent becomes the first file placeholder.
        conflict = retained if fault == "preflight" else tmp_path / "new/report/child"
        grants.append((str(conflict), "directory"))
    launch = run_timed.Launch(argv, str(tmp_path), tuple(grants))
    with (tmp_path / "receipt").open("x", encoding="utf-8") as stream:
        assert run_timed.execute(launch, stream) == 2
    finished = json.loads((tmp_path / "receipt").read_bytes().splitlines()[-1])
    assert finished["command_started"] is False
    assert not (tmp_path / "new").exists()
    assert not (tmp_path / "build").exists()
    assert retained.read_bytes() == b"original"
    if fault != "exec":
        valid = run_timed.Launch(argv, str(tmp_path), tuple(grants[:-1]))
        with (tmp_path / "retry").open("x", encoding="utf-8") as stream:
            assert run_timed.execute(valid, stream) == 0
        assert (tmp_path / "build/started").is_file()


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Graph write isolation runs on Linux and macOS")
def test_setup_failure_preserves_new_output_and_original_diagnostic(tmp_path: Path) -> None:
    directory = tmp_path.resolve() / "new"
    output = directory / "result"

    def fail_setup() -> None:
        with ExitStack() as rollback, ExitStack() as placeholders:
            prepare_outputs({str(directory): "directory"}, rollback, placeholders)
            output.write_bytes(b"concurrent output")
            msg = "setup denied"
            raise PermissionError(msg)

    with pytest.raises(PermissionError, match="setup denied"):
        fail_setup()
    assert output.read_bytes() == b"concurrent output"


@pytest.mark.parametrize(
    "write_paths",
    [
        pytest.param(None, id="standalone"),
        pytest.param(
            (), id="confined", marks=pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Graph write isolation runs on Linux and macOS")
        ),
    ],
)
def test_interruption_during_handoff_reaps_the_child(
    timing: TimingRun, monkeypatch: pytest.MonkeyPatch, write_paths: tuple[tuple[str, str], ...] | None
) -> None:
    launch = run_timed.Launch((sys.executable, CHILD, "sleep"), str(timing.root), write_paths)
    children: list[subprocess.Popen[bytes]] = []
    spawn = run_timed._spawn

    def interrupt(spec: run_timed.Launch, resources: ExitStack) -> None:
        children.append(spawn(spec, resources))
        raise KeyboardInterrupt

    monkeypatch.setattr(run_timed, "_spawn", interrupt)
    try:
        with timing.receipt.open("x", encoding="utf-8") as stream:
            assert run_timed.execute(launch, stream) == 130
        assert children[0].returncode is not None
        assert children[0].returncode != 0
        started, finished = timing.events()
        assert started["event"] == "attempt-started"
        assert finished["status"] == "interrupted"
        assert finished["command_started"] is None
        assert finished["exit_code"] is None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


@pytest.mark.parametrize("confined", [False, pytest.param(True, marks=pytest.mark.skipif(os.name != "posix", reason="POSIX confinement"))])
def test_interrupt_before_launch_returns_reaps_child(timing: TimingRun, monkeypatch: pytest.MonkeyPatch, *, confined: bool) -> None:
    launch = run_timed.Launch((sys.executable, CHILD, "sleep"), str(timing.root), () if confined else None)
    children: list[subprocess.Popen[bytes]] = []
    start = subprocess.Popen.__init__

    def interrupt(child: subprocess.Popen[bytes], *args: Any, **kwargs: Any) -> None:
        start(child, *args, **kwargs)
        children.append(child)
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(subprocess.Popen, "__init__", interrupt)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with timing.receipt.open("x", encoding="utf-8") as stream:
            assert run_timed.execute(launch, stream) == 130
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        assert children[0].returncode is not None
        assert timing.events()[1]["status"] == "interrupted"
    finally:
        signal.signal(signal.SIGINT, previous)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_interrupt_takes_priority_over_a_simultaneous_launch_failure(timing: TimingRun, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt_and_fail(*_args: object, **_kwargs: object) -> None:
        signal.raise_signal(signal.SIGINT)
        msg = "startup failed"
        raise OSError(msg)

    monkeypatch.setattr(run_timed.subprocess, "Popen", interrupt_and_fail)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        assert run_timed.main(timing.launch("exit", "0")[2:]) == 130
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        assert timing.events()[1]["status"] == "interrupted"
    finally:
        signal.signal(signal.SIGINT, previous)


def test_cleanup_failure_preserves_completed_status(timing: TimingRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    spawn = run_timed._spawn

    def cleanup() -> None:
        msg = "scratch cleanup denied"
        raise PermissionError(msg)

    def registered(spec: run_timed.Launch, resources: ExitStack) -> subprocess.Popen[bytes]:
        resources.callback(cleanup)
        return spawn(spec, resources)

    monkeypatch.setattr(run_timed, "_spawn", registered)
    assert run_timed.main(timing.launch("exit", "23")[2:]) == 23
    started, finished = timing.events()
    assert started["event"] == "attempt-started"
    assert finished["status"] == "completed"
    assert finished["exit_code"] == 23
    diagnostics = capsys.readouterr().err
    assert "scratch cleanup denied" in diagnostics
    assert "receipt unavailable" not in diagnostics
