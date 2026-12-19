"""Offline composition tests with a staged selection and recorded review outcomes."""

import json
import os
import socket
import subprocess
import sys
from argparse import Namespace
from enum import StrEnum
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
from typing import Any

import pytest
from benchmark_review import (
    GIT_LOCATION_VARIABLES,
    _completed_review,
    _run_review,
    _staged_siblings,
    _terminal_record,
    _verify_worktree,
    main,
    reconcile_review,
)
from research_repo_tools.candidate_reuse import CandidatePreflight
from research_repo_tools.evidence import sha256
from research_repo_tools.process import ExecutableNotFoundError, run_command_bytes


@pytest.fixture(autouse=True)
def _isolate_fixture_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never modify the caller's index or references from a temporary test checkout."""
    for key in GIT_LOCATION_VARIABLES:
        monkeypatch.delenv(key, raising=False)


def _recipe_output(change: str, terminal: dict[str, Any]) -> bytes:
    """Encode the terminal record and any simulated recipe footer."""
    output = b"" if change == "no-output" else json.dumps({} if change == "no-terminal" else terminal).encode()
    if change == "recipe-footer":
        output += b"\nBranch review complete.\n"
    if change == "duplicate-terminal":
        output += b"\n" + json.dumps(terminal).encode()
    return output


def _mock_branch_review(monkeypatch: pytest.MonkeyPatch, tree: Path, checkout: Path, sibling: str, change: str) -> list[tuple[str, ...]]:
    """Install a fake review runner and return the call list it appends to during reconciliation."""
    calls: list[tuple[str, ...]] = []
    reviewed = [] if change == "skipped-sibling" else sorted([sibling, "Report.md"] if change == "case-rename" else [sibling])
    terminal = {
        "type": "rrt_review_result",
        "schema": "research-repo-tools/review-result/v1",
        "status": "completed",
        "findings": 0,
        "reused": change == "cached-result",
        "skipped": False,
        "reviewed_files": reviewed,
        "unreviewed_files": [sibling] if change == "skipped-sibling" else [],
    }

    def recorded_run(base: str, working_tree: Path, timeout: int) -> CompletedProcess[bytes]:
        args = ("review", base)
        calls.append(args)
        assert base == "base"
        assert working_tree == tree
        assert timeout == 240
        if change == "checkout-base-during":
            run_command_bytes("git", ("-C", str(checkout), "update-ref", "refs/heads/base", "HEAD"))
        if change == "restored-base-during":
            for revision in ("preparation", "HEAD"):
                run_command_bytes("git", ("-C", str(tree), "update-ref", "--create-reflog", "refs/heads/base", revision))
        if change == "changed-during":
            (tree / sibling).write_text("changed during review")
        if change == "switched-head-during":
            run_command_bytes("git", ("-C", str(tree), "switch", "-c", "other-review"))
        if change == "restored-during":
            original = (tree / sibling).read_bytes()
            (tree / sibling).write_bytes(b"different while the review was reading")
            (tree / sibling).write_bytes(original)
        if change == "index-refresh":
            index = tree / ".git/index"
            before = index.read_bytes()
            run_command_bytes("git", ("-C", str(tree), "status", "--porcelain"))
            assert index.read_bytes() != before
        return CompletedProcess(args, 3 if change == "failed-review" else 0, _recipe_output(change, terminal), b"")

    monkeypatch.setattr("benchmark_review._run_review", recorded_run)
    return calls


def _mock_preflight(monkeypatch: pytest.MonkeyPatch, prep: str, raw: Path, sibling: str) -> None:
    """Keep the supplier preflight offline and distinguish invalid owner bytes."""

    def offline_preflight(_root: Path, evidence: bytes, _policy: bytes, **kwargs: Any) -> CandidatePreflight:
        if (
            evidence != b"verified payload"
            or kwargs["commit"] != prep
            or kwargs["publication_sha256"] != sha256(kwargs["publication_receipt"])
            or kwargs["acquisition_sha256"] != sha256(b"assertion")
        ):
            msg = "preflight mismatch"
            raise ValueError(msg)
        return CandidatePreflight(prep, "fixture", (str(raw), sibling))

    monkeypatch.setattr("benchmark_review.parse_evidence", lambda payload, _manifest: payload)
    monkeypatch.setattr("benchmark_review.parse_candidate_policy", lambda policy: policy)
    monkeypatch.setattr("benchmark_review.preflight_candidate_release", offline_preflight)


def _stage_projection(tree: Path, sibling: str, preparation: str) -> None:
    """Stage a clean sibling with new timestamps and disabled index refresh."""
    run_command_bytes("git", ("-C", str(tree), "restore", "--source", preparation, "--staged", "--worktree", "--", sibling))
    run_command_bytes("git", ("-C", str(tree), "config", "diff.autoRefreshIndex", "false"))
    path = tree / sibling
    metadata = path.stat()
    os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns - 2_000_000_000))


def _clone_preparation(tree: Path, base: str) -> Path:
    """Give preflight a separate checkout whose base can move independently."""
    checkout = tree.parent / "preparation"
    run_command_bytes("git", ("clone", "--local", str(tree), str(checkout)))
    run_command_bytes("git", ("-C", str(checkout), "branch", "base", base))
    return checkout


class _ProjectionChange(StrEnum):
    """Changes applied after preparing both checkouts and before invoking review."""

    LINE_ENDINGS = "checkout-line-endings"
    CHECKOUT_BASE = "checkout-base-before"
    HIDDEN_SIBLING = "hidden-sibling"
    BASE = "changed-base"
    SIBLING = "changed-sibling"
    PAYLOAD = "changed-payload"
    CALLER_INDEX = "caller-index"


def _change_projection(request: Namespace, sibling: str, change: _ProjectionChange, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the requested change after preparing both checkouts."""
    tree = request.review_tree

    def git(*args: str) -> None:
        run_command_bytes("git", ("-C", str(tree), *args))

    match change:
        case _ProjectionChange.LINE_ENDINGS:
            git("config", "core.autocrlf", "true")
            (tree / sibling).write_bytes(b"Findings\r\n")
        case _ProjectionChange.CHECKOUT_BASE:
            run_command_bytes("git", ("-C", str(request.checkout), "update-ref", "refs/heads/base", request.preparation))
        case _ProjectionChange.HIDDEN_SIBLING:
            git("update-index", "--assume-unchanged", sibling)
            (tree / sibling).write_text("hidden")
        case _ProjectionChange.BASE:
            git("update-ref", "refs/heads/base", request.preparation)
        case _ProjectionChange.SIBLING:
            (tree / sibling).write_text("changed after review")
            git("add", sibling)
        case _ProjectionChange.PAYLOAD:
            (request.owner / "run.json").write_bytes(b"changed acquisition")
        case _ProjectionChange.CALLER_INDEX:
            monkeypatch.setenv("GIT_INDEX_FILE", str(request.checkout / ".git/index"))
            monkeypatch.setenv("GIT_DIR", str(request.checkout / ".git"))


def _comparison_ref(tree: Path, checkout: Path, base: str, prep: str, change: str) -> str:
    """Build a stale remote-tracking ref when the case requires a freshness check."""
    if change not in {"stale-origin-main", "stale-full-origin-main"}:
        return "base"
    run_command_bytes("git", ("-C", str(tree), "remote", "add", "origin", str(checkout)))
    run_command_bytes("git", ("-C", str(checkout), "branch", "main", prep))
    for repository in (tree, checkout):
        run_command_bytes("git", ("-C", str(repository), "update-ref", "refs/remotes/origin/main", base))
    return "refs/remotes/origin/main" if change == "stale-full-origin-main" else "origin/main"


@pytest.mark.parametrize(
    ("change", "error", "invocations"),
    [
        ("none", None, 1),
        ("index-refresh", None, 1),
        ("case-rename", None, 1),
        (_ProjectionChange.CALLER_INDEX, None, 1),
        (_ProjectionChange.LINE_ENDINGS, "worktree bytes or mode differ", 0),
        ("skipped-sibling", "terminal branch review lacks complete coverage", 1),
        ("cached-result", "terminal branch review lacks complete coverage", 1),
        (_ProjectionChange.BASE, "comparison base tip changed", 0),
        ("stale-origin-main", "differs from the remote main branch", 0),
        ("stale-full-origin-main", "differs from the remote main branch", 0),
        (_ProjectionChange.CHECKOUT_BASE, "comparison base tip changed", 0),
        ("checkout-base-during", "comparison base tip changed", 1),
        ("restored-base-during", "selection changed during", 1),
        ("sha-base", "named comparison branch", 0),
        (_ProjectionChange.PAYLOAD, "preflight mismatch", 0),
        (_ProjectionChange.SIBLING, "staged review must contain every sibling", 0),
        ("omitted-gitlink", "staged review must contain every sibling", 0),
        (_ProjectionChange.HIDDEN_SIBLING, "index flags", 0),
        ("changed-during", "unstaged or untracked changes", 1),
        ("switched-head-during", "selection changed during", 1),
        ("restored-during", "selection changed during", 1),
        ("no-terminal", "terminal branch review lacks complete coverage", 1),
        ("recipe-footer", None, 1),
        ("duplicate-terminal", "after the terminal branch review is ambiguous", 1),
        ("no-output", "successful terminal completion", 1),
        ("failed-review", "successful terminal completion", 1),
    ],
)
def test_projection_requires_verified_payload_and_every_reviewed_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, error: str | None, invocations: int
) -> None:
    tree, owner = tmp_path / "review", tmp_path / "owner"
    tree.mkdir()
    owner.mkdir()

    def git(*args: str) -> str:
        return run_command_bytes("git", ("-c", "commit.gpgSign=false", "-C", str(tree), *args)).stdout.decode().strip()

    git("init", "-b", "base")
    git("config", "core.autocrlf", "false")
    git("config", "user.email", "test@example.org")
    git("config", "user.name", "Fixture")
    if change == "case-rename":
        (tree / "Report.md").write_bytes(b"Findings\n")
        git("add", "Report.md")
    git("commit", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("switch", "-c", "preparation")
    raw = Path("studies/runs/fixture/run.json")
    (tree / raw).parent.mkdir(parents=True)
    (tree / raw).write_bytes(b"verified payload")
    sibling = "report.md"
    if change == "case-rename":
        git("rm", "Report.md")
    (tree / sibling).write_bytes(b"Findings\n")
    git("add", ".")
    if change == "omitted-gitlink":
        git("config", "diff.ignoreSubmodules", "all")
        git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor")
    git("commit", "-m", "preparation")
    prep = git("rev-parse", "HEAD")
    checkout = _clone_preparation(tree, base)
    git("switch", "--detach", base)
    if change == "case-rename":
        git("rm", "Report.md")
    _stage_projection(tree, sibling, prep)
    for name, data in (
        ("publication.json", json.dumps({"identity": "fixture", "archive": "studies"}).encode()),
        ("run.json", b"verified payload"),
        ("policy.json", b"{}"),
        ("evidence.json", b"{}"),
    ):
        (owner / name).write_bytes(data)
    calls = _mock_branch_review(monkeypatch, tree, checkout, sibling, change)

    _mock_preflight(monkeypatch, prep, raw, sibling)
    request = Namespace(
        checkout=checkout,
        review_tree=tree,
        owner=owner,
        review_timeout=240,
        base=base if change == "sha-base" else _comparison_ref(tree, checkout, base, prep, change),
        base_tip=base,
        preparation=prep,
        acquisition_sha256=sha256(b"assertion"),
        publication_sha256=sha256((owner / "publication.json").read_bytes()),
    )
    if isinstance(change, _ProjectionChange):
        _change_projection(request, sibling, change, monkeypatch)
    if error is not None:
        with pytest.raises(ValueError, match=error):
            reconcile_review(request)
    else:
        result = reconcile_review(request)
        assert result["payload"] == raw.as_posix()
        assert result["preparation"] == prep
        assert result["base_tip"] == base
        assert result["staged_paths"] == result["terminal_review"]["reviewed_files"] == (["Report.md", sibling] if change == "case-rename" else [sibling])
    assert len(calls) == invocations


@pytest.mark.parametrize(
    "failure",
    [
        ExecutableNotFoundError("just is unavailable"),
        TimeoutExpired(["git", "rev-parse", "HEAD"], 120, output=b"git progress\n", stderr=b"git stalled\n"),
        RuntimeError("cleanup did not finish"),
        CalledProcessError(1, "git", stderr=b"filter failed"),
    ],
)
def test_cli_reports_process_failures(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: Exception) -> None:
    def fail(_args: Namespace) -> None:
        raise failure

    monkeypatch.setattr("benchmark_review._selection", fail)
    options = ["checkout", "review-tree", "owner", "base", "base-tip", "preparation", "acquisition-sha256", "publication-sha256"]
    monkeypatch.setattr(sys, "argv", ["benchmark_review", *(arg for option in options for arg in ("--" + option, "fixture"))])
    assert main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    if isinstance(failure, CalledProcessError):
        assert "exit status 1" in captured.err
        assert "filter failed" in captured.err
    elif isinstance(failure, TimeoutExpired):
        assert "120 seconds" in captured.err
        assert str(failure) in captured.err
        assert captured.err.count("git progress") == captured.err.count("git stalled") == 1
    else:
        assert captured.err.strip() == str(failure)


@pytest.mark.parametrize("invalid", [{"reviewed_files": "a"}, {"reviewed_files": [1]}, {"findings": True}, {"findings": -1}, {"reused": 1}, {"skipped": True}])
def test_completed_result_requires_supplier_field_types(invalid: dict[str, Any]) -> None:
    terminal = {
        "type": "rrt_review_result",
        "schema": "research-repo-tools/review-result/v1",
        "status": "completed",
        "findings": 1,
        "reused": False,
        "skipped": False,
        "reviewed_files": ["a"],
    }
    assert _completed_review(terminal).reviewed_files == ("a",)
    for key in ("findings", "reused"):
        with pytest.raises(ValueError, match="terminal branch review"):
            _completed_review({field: value for field, value in terminal.items() if field != key})
    with pytest.raises(ValueError, match="terminal branch review"):
        _completed_review({**terminal, **invalid})


def test_terminal_result_rejects_conflicting_finding_counts() -> None:
    output = b'{"type":"rrt_review_result","findings":1,"findings":0}\nBranch review complete.\n'
    with pytest.raises(ValueError, match="duplicate field"):
        _terminal_record(output)


def test_ignored_worktree_copy_of_removed_sibling(tmp_path: Path) -> None:
    run_command_bytes("git", ("-C", str(tmp_path), "init"))
    exclude = tmp_path / ".git/info/exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text("old.txt\n")
    _verify_worktree(tmp_path, ["old.txt"])
    (tmp_path / "old.txt").write_text("local copy")
    with pytest.raises(ValueError, match="deleted sibling remains"):
        _verify_worktree(tmp_path, ["old.txt"])


@pytest.mark.parametrize(("base_mode", "index_mode"), [("120000", None), ("120000", "100644"), ("100644", "120000"), ("100644", None)])
def test_staged_sibling_checks_both_git_modes(tmp_path: Path, base_mode: str, index_mode: str | None) -> None:
    def git(*args: str) -> str:
        return run_command_bytes("git", ("-C", str(tmp_path), *args)).stdout.decode().strip()

    git("init")
    (tmp_path / "name").write_bytes(b"target")
    blob = git("hash-object", "-w", "name")
    git("update-index", "--add", "--cacheinfo", f"{base_mode},{blob},name")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "-c", "commit.gpgSign=false", "commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    if index_mode is not None:
        git("update-index", "--cacheinfo", f"{index_mode},{blob},name")
    else:
        git("update-index", "--force-remove", "name")
    if "120000" in (base_mode, index_mode):
        with pytest.raises(ValueError, match="full local review for changed symbolic link: name"):
            _staged_siblings(tmp_path, base)
    else:
        assert _staged_siblings(tmp_path, base) == ["name"]


def test_review_timeout_keeps_partial_diagnostics(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("benchmark_review._selection", lambda _args: {"staged_paths": ["a"]})

    def timeout(base: str, _tree: Path, seconds: int) -> None:
        raise TimeoutExpired(base, seconds, output=b"review started\n", stderr=b"waiting\n")

    monkeypatch.setattr("benchmark_review._run_review", timeout)
    with pytest.raises(TimeoutExpired) as error:
        reconcile_review(Namespace(review_timeout=17, review_tree=tmp_path, base="main"))
    assert error.value.timeout == 17
    direct = capsys.readouterr()
    assert direct.out == ""
    assert direct.err.splitlines() == ["waiting", "review started"]
    options = ["checkout", "review-tree", "owner", "base", "base-tip", "preparation", "acquisition-sha256", "publication-sha256"]
    monkeypatch.setattr(sys, "argv", ["benchmark_review", "--review-timeout", "17", *(arg for option in options for arg in ("--" + option, "fixture"))])
    assert main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "17 seconds" in captured.err
    assert captured.err.count("waiting") == captured.err.count("review started") == 1


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_supervisor_failure_preserves_both_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: type[BaseException]
) -> None:
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "unrelated-index"))

    def fail(_tree: Path, command: tuple[str, ...], environment: dict[str, str], _timeout: int) -> None:
        assert "GIT_INDEX_FILE" not in environment
        Path(command[5]).write_bytes(b"partial stdout\n")
        Path(command[6]).write_bytes(b"partial stderr\n")
        msg = "review interrupted"
        raise failure(msg)

    monkeypatch.setattr("benchmark_review.resolve_executable", lambda *_args, **_kwargs: Path(sys.executable))
    monkeypatch.setattr("benchmark_review.capture_process_tree", fail)
    with pytest.raises(failure, match="review interrupted"):
        _run_review("main", tmp_path, 5)
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err.splitlines() == ["partial stderr", "partial stdout"]


def test_timeout_releases_descendant_resources_and_preserves_its_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with the real just executable installed by the locked RRT tooling environment."""
    shell = json.dumps([sys.executable, "-c"])
    (tmp_path / "justfile").write_text(
        f"set shell := {shell}\nset windows-shell := {shell}\nreview base:\n"
        '    @import subprocess, sys, time; subprocess.Popen([sys.executable, "child.py"]); time.sleep(90)\n'
    )
    # Exercise the standalone PATH example with just available only beside the tooling Python.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))
    with socket.socket(type=socket.SOCK_DGRAM) as ready:
        ready.bind(("127.0.0.1", 0))
        ready.settimeout(30)
        (tmp_path / "child.py").write_text(
            'import socket, time\ns = socket.socket()\ns.bind(("127.0.0.1", 0))\ns.listen()\n'
            "port = str(s.getsockname()[1])\nprint(port, flush=True)\n"
            f'with socket.socket(type=socket.SOCK_DGRAM) as ready: ready.sendto(port.encode(), ("127.0.0.1", {ready.getsockname()[1]}))\ntime.sleep(90)\n'
        )
        enter = subprocess.Popen.__enter__
        ready_port = None

        def await_startup(process: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
            # Both supplier supervisors start the launcher before entering its timed wait.
            nonlocal ready_port
            if ready_port is None:
                try:
                    ready_port = ready.recv(16)
                except TimeoutError:
                    ready_port = b""  # Let the supervisor clean up before reporting startup failure.
            return enter(process)

        monkeypatch.setattr(subprocess.Popen, "__enter__", await_startup)
        with pytest.raises(TimeoutExpired) as timed_out:
            _run_review("main", tmp_path, 1)
    assert ready_port is not None
    assert ready_port != b"", "descendant did not report a listening port within 30 seconds"
    assert timed_out.value.stdout is not None
    assert timed_out.value.stdout.splitlines() == [ready_port]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", int(ready_port)))
