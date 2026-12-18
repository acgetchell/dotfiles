"""Exercise the validation timer through native processes and executor shells."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import run_timed
from confine_writes import prepare_outputs

if TYPE_CHECKING:
    from typing import TextIO

RUNNER = Path(run_timed.__file__).resolve()
PROBE = """import json, os, sys, time
time.sleep(0.1)
print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'env': os.environ.get('TIMING_TEST_VALUE')}))
os.write(2, b'child stderr\\n')
sys.exit(23)
"""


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

    def launch(self, code: str = "pass", *arguments: str, executable: str = sys.executable) -> list[str]:
        """Write an exact native Python command and return the wrapper invocation."""
        spec = {"schema_version": 1, "argv": [executable, "-c", code, *arguments], "working_directory": str(self.root)}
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
    argv = timing.launch(PROBE, *arguments)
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
    code = "from pathlib import Path; Path('child-started').touch()"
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
    outcome = _run_cli(timing.launch("raise SystemExit(2)"))
    assert outcome.returncode == 2
    finish = timing.events()[1]
    assert finish["status"] == "completed"
    assert finish["command_started"] is True
    assert finish["exit_code"] == 2


def test_preflight_rejects_invalid_specs_before_launch(timing: TimingRun, subtests: pytest.Subtests, capsys: pytest.CaptureFixture[str]) -> None:
    argv = timing.launch("from pathlib import Path; Path('child-started').touch()")[2:]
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
    argv = timing.launch("raise SystemExit(1)")
    output = timing.root / "data & notes.json"
    output.write_bytes(b"original")
    spec = json.loads(timing.source.read_bytes())
    timing.source.write_text(json.dumps({**spec, "stdout_path": str(output)}), encoding="utf-8")
    argv[argv.index("--launch-digest") + 1] = timing.digest
    assert _run_cli(argv).returncode == 2
    assert not timing.receipt.exists()
    assert output.read_bytes() == b"original"


def test_receipt_failure_prevents_execution_and_preserves_old_evidence(timing: TimingRun) -> None:
    argv = timing.launch("from pathlib import Path; Path('child-started').touch()")[2:]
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
    argv = timing.launch("import os; os.write(1, os.read(0, 4) + b'\\x00\\xff\\r\\n')")
    outcome = subprocess.run(argv, input=b"data", capture_output=True, check=False, timeout=10)  # noqa: S603 -- fixture-owned arguments
    assert outcome.returncode == 0
    assert outcome.stdout == b"data\x00\xff\r\n"
    assert outcome.stderr == b""


def test_late_receipt_failure_does_not_reclassify_or_repeat_execution(
    timing: TimingRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = timing.launch("with open('child-started', 'ab') as marker: marker.write(b'x')")[2:]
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
    code = """from pathlib import Path
import time
Path('ready').touch()
while not Path('release').exists():
    time.sleep(0.01)
"""
    with subprocess.Popen(timing.launch(code), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:  # noqa: S603 -- fixture-owned arguments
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
    outcome = _run_cli(timing.launch("import os, signal; os.kill(os.getpid(), signal.SIGTERM)"))
    assert outcome.returncode == 128 + signal.SIGTERM
    finish = timing.events()[1]
    assert finish["exit_code"] == -signal.SIGTERM
    assert finish["status"] == "completed"


@pytest.mark.skipif(os.name == "nt", reason="POSIX runner-only interrupt delivery")
def test_interruption_is_not_success_or_not_run(timing: TimingRun) -> None:
    argv = timing.launch("from pathlib import Path; import time; Path('ready').touch(); time.sleep(30)")
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:  # noqa: S603 -- fixture-owned arguments
        try:
            _wait_for(timing.root / "ready")
            process.send_signal(signal.SIGINT)
            process.communicate(timeout=10)
            assert process.returncode == 130
            finish = timing.events()[1]
            assert finish["status"] == "interrupted"
            assert finish["command_started"] is True
            assert finish["exit_code"] != 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_second_interrupt_reaps_child_and_records_completion(timing: TimingRun, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = timing.launch("import time; time.sleep(30)")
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
    program = """import os
from pathlib import Path
for update in (lambda: os.chmod('retained', 0o111), lambda: os.utime('retained', (1, 1))):
    try:
        update()
    except PermissionError:
        continue
    raise AssertionError('metadata update allowed')
Path('outputs/result').write_text('done')
try:
    Path('exact').mkdir()
    Path('exact/child').write_text('unexpected')
except (FileExistsError, PermissionError):
    pass
Path('exact').write_text('valid')
"""
    grants = ((str(tmp_path / "outputs"), "directory"), (str(tmp_path / "exact"), "file"), (str(tmp_path / "unused"), "log"))
    launch = run_timed.Launch((sys.executable, "-c", program), str(tmp_path), grants)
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
        argv = (sys.executable, "-c", "from pathlib import Path; Path('build/started').touch()")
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


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Graph write isolation runs on Linux and macOS")
def test_interruption_during_handoff_reaps_the_confined_child(timing: TimingRun, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = run_timed.Launch((sys.executable, "-c", "import time; time.sleep(30)"), str(timing.root), ())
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
        assert timing.events()[-1]["status"] == "interrupted"
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_cleanup_failure_preserves_completed_status(timing: TimingRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    spawn = run_timed._spawn

    def cleanup() -> None:
        msg = "scratch cleanup denied"
        raise PermissionError(msg)

    def registered(spec: run_timed.Launch, resources: ExitStack) -> subprocess.Popen[bytes]:
        resources.callback(cleanup)
        return spawn(spec, resources)

    monkeypatch.setattr(run_timed, "_spawn", registered)
    assert run_timed.main(timing.launch("raise SystemExit(23)")[2:]) == 23
    started, finished = timing.events()
    assert started["event"] == "attempt-started"
    assert finished["status"] == "completed"
    assert finished["exit_code"] == 23
    diagnostics = capsys.readouterr().err
    assert "scratch cleanup denied" in diagnostics
    assert "receipt unavailable" not in diagnostics
