"""Frozen bootstrap, validation observations, repair reuse and commit continuation."""

import json
import shlex
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_reuse import WORKTREE_SELECTION_ALGORITHM
from test_support_review_graph import _run_test_git
from test_support_review_graph_evidence import _compact_audit_payload, _compact_independent_payload, _execution_payload
from test_support_review_graph_sessions import _cli, _compile, _frozen_run


def _observe(entry: dict[str, Any], phase: str) -> dict[str, Any]:
    """Execute the capture commands for one validation phase and return its observation descriptor."""
    observation = entry["dispatch"]["validation_observations"][phase]
    subprocess.run(observation["capture_command"], check=True, timeout=60)  # noqa: S603 - runtime-generated fixture capture only.
    subprocess.run(observation["workspace_command"], check=True, capture_output=True, timeout=60)  # noqa: S603 - runtime-owned fixture snapshot.
    return observation


def _stage_index_only(git: str, repository: Path, value: int) -> None:
    """Model a maintainer staging a distinct index version while keeping worktree bytes."""
    path = repository / "tool.py"
    original = path.read_bytes()
    path.write_text(f"value = {value}\n")
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    path.write_bytes(original)


def _reject_old_journal(frozen: Path, journal: Path, node: str, evidence: dict[str, str]) -> None:
    """A history-only attempt cannot be accepted through the old plan."""
    original = journal.read_bytes()
    with pytest.raises(subprocess.CalledProcessError) as rejected:
        _cli(
            frozen,
            "journal-append",
            "--input",
            str(journal.parent / "bootstrap.json"),
            "--journal",
            str(journal),
            "--node-id",
            node,
            "--status",
            "accepted",
            "--artifact",
            evidence["artifact_path"],
            "--metadata",
            evidence["metadata_path"],
        )
    assert b"preserving metadata continuation" in rejected.value.stderr
    assert journal.read_bytes() == original
    original_plan = json.loads(journal.with_name("bootstrap.json").read_bytes())["lifecycle_input"]
    supplied = journal.with_name("old-plan.json")
    supplied.write_text(json.dumps({**original_plan, "sources": [evidence]}))
    output = journal.with_name("old-bundle.json")
    with pytest.raises(subprocess.CalledProcessError) as rejected:
        _cli(frozen, "synthesis-bundle", "--input", str(supplied), "--output", str(output))
    assert b"preserving metadata continuation" in rejected.value.stderr
    assert not output.exists()


def _verify_recovered_schedule(frozen: Path, result: dict[str, Any], node: str) -> tuple[str, ...]:
    """Recheck the admitted gate and return its exact scheduling inputs."""
    ready = Path(result["journal_path"]).parent / "ready.json"
    args = (
        "--input",
        result["lifecycle_input_path"],
        "--dispatches",
        result["dispatches_path"],
        "--journal",
        result["journal_path"],
        "--current-capture",
        result["capture_path"],
    )
    _cli(frozen, "next-ready", *args, "--output", str(ready))
    schedule = json.loads(ready.read_bytes())
    assert node in schedule["lifecycle"]["accepted_node_ids"]
    assert schedule["ready_node_ids"]
    assert node not in schedule["ready_node_ids"]
    assert any("validation-contract-unavailable" in blocker for blocker in schedule["blockers"])
    report = ready.with_name("report.json")
    _cli(frozen, "report-delivery", *args, "--output", str(report))
    delivery = json.loads(report.read_bytes())
    assert delivery["repository_readiness"] == "blocked"
    assert any("validation-contract-unavailable" in blocker for blocker in delivery["blockers"])
    planning = ready.with_name("reconcile.json")
    _cli(frozen, "reconcile-validation-requirements", *args, "--output", str(planning))
    assert json.loads(planning.read_bytes())["status"] == "resolved"
    return tuple(map(str, args))


def _reject_timing_tamper(frozen: Path, result: dict[str, Any], args: tuple[str, ...]) -> None:
    path = Path(result["validation_recovery"][0]["evidence"]["metadata_path"])
    metadata = json.loads(path.read_bytes())
    metadata["validation_boundary"]["timing"]["receipts"][0]["jsonl"] = "replacement"
    path.chmod(0o600)
    path.write_text(json.dumps(metadata))
    with pytest.raises(subprocess.CalledProcessError) as rejected:
        _cli(frozen, "next-ready", *args, "--output", str(path.with_name("tampered.json")))
    assert b"timed validation observations differ" in rejected.value.stderr


def _restage(git: str, repository: Path, result: dict[str, Any]) -> tuple[Path, Path]:
    """Stage again after the first continuation journaled the validator's outcome."""
    previous = Path(result["journal_path"])
    _stage_index_only(git, repository, 4)
    request = {
        **result["lifecycle_input"],
        "previous_capture": json.loads(Path(result["capture_path"]).read_bytes()),
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "journal_path": str(previous),
        "dispatches_path": result["dispatches_path"],
        "artifact_store": str(previous.parent / "restaged"),
    }
    input_path, output = previous.with_name("repeat.json"), previous.with_name("repeated.json")
    input_path.write_text(json.dumps(request))
    return input_path, output


def _recheck_after_rotation(git: str, repository: Path, frozen: Path, result: dict[str, Any], log: Path) -> None:
    """Staging a second time after log rotation must reuse the first archive."""
    previous = Path(result["journal_path"])
    prior_journal = previous.read_bytes()
    original = log.read_bytes()
    log.write_bytes(b"rotated")
    input_path, output = _restage(git, repository, result)
    index = (repository / ".git/index").read_bytes()
    archive = Path(result["validation_log_archives"][0]["path"])
    moved = archive.with_suffix(".saved")
    archive.rename(moved)
    command = ("resume-after-external-metadata", "--input", str(input_path), "--output", str(output))
    with pytest.raises(subprocess.CalledProcessError) as missing:
        _cli(frozen, *command)
    assert b"obtain-evidence" in missing.value.stderr
    assert not output.exists()
    moved.rename(archive)
    receipt = json.loads(_cli(frozen, *command).stdout)
    assert receipt["validation_recovery"][0]["kind"] == "revalidate"
    assert result["validation_recovery"][0]["node_id"] in json.loads(output.read_bytes())["recheck_node_ids"]
    assert Path(receipt["validation_log_archives"][0]["path"]).read_bytes() == original
    assert previous.read_bytes() == prior_journal
    assert log.read_bytes() == b"rotated"
    assert (repository / ".git/index").read_bytes() == index


def _compile_observed(frozen: Path, dispatch_path: Path, journal: Path, entry: dict[str, Any], output: Path) -> None:
    """Compile using both original observations, including the sealed workspace."""
    before, after = (entry["dispatch"]["validation_observations"][phase] for phase in ("before", "after"))
    _compile(
        frozen,
        journal.parent / "bootstrap.json",
        dispatch_path,
        journal,
        entry,
        before["capture_path"],
        after["capture_path"],
        output,
        "--workspace-before",
        before["workspace_path"],
        "--workspace-after",
        after["workspace_path"],
    )


def _reject_stale_compile(frozen: Path, dispatch_path: Path, journal: Path, entry: dict[str, Any], *, selection_drift: bool = False) -> None:
    """Ordinary compilation must not accept stale inputs or consume the worker's output paths."""
    output = journal.parent / "ordinary.json"
    original = journal.read_bytes()
    with pytest.raises(subprocess.CalledProcessError) as rejected:
        _compile_observed(frozen, dispatch_path, journal, entry, output)
    assert rejected.value.returncode == 2
    if selection_drift:
        assert b"input selection" in rejected.value.stderr
        assert b"recapture-source" in rejected.value.stderr
    else:
        assert b"reconcile-transition" in rejected.value.stderr
    assert journal.read_bytes() == original
    assert not output.exists()
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()


def _compile_after_restore(frozen: Path, dispatch_path: Path, journal: Path, entry: dict[str, Any], *, case: str) -> None:
    """A restored index permits ordinary acceptance only for a proven selection."""
    if case in {"restored-selection-drift", "transient-index", "restored-index"}:
        _reject_stale_compile(frozen, dispatch_path, journal, entry, selection_drift=True)
        return
    output = journal.parent / "ordinary.json"
    _compile_observed(frozen, dispatch_path, journal, entry, output)
    assert json.loads(output.read_bytes())["journal_event"]["status"] == "accepted"


def _observe_staging(entry: dict[str, Any], git: str, repository: Path, case: str) -> bytes:
    """Interleave staging with successive phases of the worker handoff."""
    if case == "transient-index":
        log = Path(entry["dispatch"]["validation_unit"]["allowed_artifacts"][0]["path"])
        assert b"tool.py" not in log.read_bytes().split(b"\0")
        _run_test_git(git, "-C", str(repository), "restore", "--staged", "tool.py")
        observation = _observe(entry, "after")
        assert "next_action" not in json.loads(Path(observation["workspace_path"]).read_bytes())
        return (repository / ".git/index").read_bytes()
    if case.startswith("restored-"):
        case = "restored"
    if case == "branch":
        _run_test_git(git, "-C", str(repository), "switch", "-c", "review-validation")
    elif case not in {"late", "restored", "post-workspace"}:
        _stage_index_only(git, repository, 2)
    after = entry["dispatch"]["validation_observations"]["after"]
    if case == "custom":
        assert "receipt_path" in entry["dispatch"]["validation_observations"]["before"]
        assert "receipt_path" in after
    capture = after["capture_command"]
    subprocess.run(capture, check=True, capture_output=True, timeout=60)  # noqa: S603 - frozen capture.
    if case in {"late", "restored", "repeated"}:
        _stage_index_only(git, repository, 3)
    index = repository / ".git/index"
    staged = index.read_bytes()
    workspace = list(after["workspace_command"])
    if case == "index":
        workspace[workspace.index("--output") + 1] = Path(after["workspace_path"]).name
    observed = subprocess.run(workspace, cwd=Path(after["workspace_path"]).parent, check=True, capture_output=True, timeout=60)  # noqa: S603 - frozen observation.
    assert index.read_bytes() == staged
    if case == "post-workspace":
        assert "next_action" not in json.loads(observed.stdout)
        _stage_index_only(git, repository, 3)
        return index.read_bytes()
    assert json.loads(observed.stdout)["next_action"] == {
        "kind": "reconcile-transition",
        "operation": "resume-after-external-metadata",
        "automatic_retry": False,
    }
    return staged


def _simulate_drift(case: str, dispatch: dict[str, Any], log: Path, shell: Path, receipt_path: Path) -> None:
    """Change one live prerequisite or evidence source after the completed execution."""
    if case == "drift":
        log.write_bytes(b"unexpected replacement")
    if case == "directory":
        log.parent.rename(log.parent.with_name("retired-validator"))
    if case == "shell":
        shell.unlink()
    if case == "timing":
        receipt_path.write_bytes(receipt_path.read_bytes().splitlines(keepends=True)[0])
    if case == "digest":
        path = Path(dispatch["validation_observations"]["after"]["workspace_path"])
        snapshot = json.loads(path.read_bytes())
        report = next(item for item in snapshot["records"] if item["path"].endswith("report.txt"))
        report["digest"] = "sha256:" + "a" * 64
        path.write_text(json.dumps(snapshot))
    if case == "workspace":
        for observation in dispatch["validation_observations"].values():
            path = Path(observation["workspace_path"])
            snapshot = json.loads(path.read_bytes())
            snapshot["records"].append({**snapshot["records"][0], "path": "undeclared"})
            path.write_text(json.dumps(snapshot))


def _simulate_interrupted_compile(case: str, frozen: Path, dispatch_path: Path, journal: Path, entry: dict[str, Any]) -> None:
    """Reject a stale compile and model the two links left if ordinary rollback never ran."""
    if case in {"late", "post-workspace"}:
        _reject_stale_compile(frozen, dispatch_path, journal, entry)
    if case == "post-workspace":
        for key in ("artifact_path", "metadata_path"):
            Path(entry[key]).write_bytes(b"interrupted publication")


def _inflight_launch(entry: dict[str, Any], frozen: Path, shell: Path, case: str) -> dict[str, Any]:
    """Use the approved shell until a test explicitly removes it after execution."""
    policy = shell.with_name("shell.json")
    if case == "shell":
        shell.symlink_to("/bin/sh")
    policy.write_text(json.dumps({"shell_argv": [str(shell) if case == "shell" else "/bin/sh", "-c"]}))
    _cli(frozen, "prepare-validation-timing", "--input", entry["worker_payload_contract_path"], "--shell-policy", str(policy))
    return json.loads(Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())["launches"][0]


def _run_observed_command(launch: dict[str, Any], repository: Path, case: str, exit_code: int, git: str) -> None:
    """Expose a transient input only while the real validator enumerates the worktree."""
    transient = repository / "transient.py"
    if case == "transient-index":
        (repository / ".git/info/exclude").write_text("tool.py\n")
        _run_test_git(git, "-C", str(repository), "rm", "--cached", "tool.py")
    if case.endswith("selection-drift"):
        transient.touch()
    run = subprocess.run(launch["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - frozen fixture command.
    assert run.returncode == exit_code
    if case.endswith("selection-drift"):
        transient.unlink()


def _timed_payload(entry: dict[str, Any], case: str, exit_code: int, receipt: bytes, log: Path) -> dict[str, Any]:
    elapsed = json.loads(receipt.splitlines()[-1])["elapsed_seconds"]
    payload = _execution_payload(entry, "failed" if exit_code else "passed", exit_code, f"{elapsed}s")
    if exit_code:
        payload["failure_kind"] = "source"
    execution = payload["executions"][0]
    execution["artifact_paths"] = [str(log)]
    payload["git_dependencies"] = []
    if case == "selection-drift":
        case = "input-selection"
    if case in {"input-selection", "index"}:
        dependency = {"command": execution["command"], "reason": "This gate inspects Git inputs.", "kind": case}
        if case == "input-selection":
            dependency["selection_algorithm"] = WORKTREE_SELECTION_ALGORITHM
        payload["git_dependencies"].append(dependency)
    if case == "prefix":
        payload.update(status="blocked", limitations=["Second command could not start"])
    if case == "drift":
        log.unlink()  # A rotated log must not invalidate its sealed after observation at publication.
    return payload


def _blocked_launch_receipt(tmp_path: Path, frozen: Path, entry: dict[str, Any], *, spawn_failed: bool) -> bytes | None:
    """Observe the workspace and optionally trigger an actual shell spawn failure."""
    policy = tmp_path / "shell.json"
    shell = tmp_path / "approved-shell"
    shell.symlink_to("/bin/sh")
    policy.write_text(json.dumps({"shell_argv": [str(shell), "-c"]}))
    _cli(frozen, "prepare-validation-timing", "--input", entry["worker_payload_contract_path"], "--shell-policy", str(policy))
    _observe(entry, "before")
    receipt = None
    if spawn_failed:
        shell.unlink()
        launch = json.loads(Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())["launches"][0]
        attempt = subprocess.run(launch["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - frozen fixture launch.
        assert attempt.returncode == 2
        receipt = Path(launch["receipt_path"]).read_bytes()
        assert json.loads(receipt.splitlines()[-1])["command_started"] is False
    return receipt


@pytest.mark.parametrize(
    ("spawn_failed", "early", "ledger"),
    [
        (False, True, "empty"),
        (True, True, "empty"),
        (True, False, "empty"),
        (True, True, "not-run"),
        (True, True, "blocked"),
        (False, True, "blocked"),
        (False, True, "not-run"),
        (False, True, "drift"),
    ],
)
def test_staged_blocked_launch_preserves_denial_for_bounded_recovery(tmp_path: Path, spawn_failed: bool, early: bool, ledger: str) -> None:
    git, repo, bundle, dispatches, frozen, dispatch_path = _frozen_run(tmp_path, early=early)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "validation")
    journal = tmp_path / "execution.jsonl"
    node = entry["node_id"]
    _cli(frozen, "journal-append", "--input", str(tmp_path / "bootstrap.json"), "--journal", str(journal), "--node-id", node, "--status", "in-flight")
    receipt = _blocked_launch_receipt(tmp_path, frozen, entry, spawn_failed=spawn_failed)
    _stage_index_only(git, repo, 2)
    log = Path(entry["dispatch"]["validation_unit"]["allowed_artifacts"][0]["path"])
    if ledger == "drift":
        log.write_bytes(b"unexpected output before launch")
    _observe(entry, "after")
    reason = "shell missing before launch" if spawn_failed else "cache permission denied before launch"
    payload = {"schema_version": 4, "status": "blocked", "executions": [], "limitations": [reason]}
    if ledger != "empty":
        payload["executions"] = _execution_payload(entry, "blocked" if ledger == "blocked" else "not-run", None, None)["executions"]
    _cli(frozen, "publish-worker-payload", "--input", entry["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    request = {
        **bundle["lifecycle_input"],
        "previous_capture": bundle["capture"],
        "new_capture": _scope_data(git, repo, "baseline", None, ()),
        "journal_path": str(journal),
        "dispatches_path": str(dispatch_path),
        "artifact_store": str(tmp_path / "continued"),
    }
    path, output = _blocked_request(request, entry, None if spawn_failed else reason, frozen, tmp_path)
    if ledger == "drift":
        prior = journal.read_bytes()
        with pytest.raises(subprocess.CalledProcessError) as rejected:
            _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
        assert b"blocked launch requires an unchanged validation workspace" in rejected.value.stderr
        assert journal.read_bytes() == prior
        assert not output.exists()
        assert log.read_bytes() == b"unexpected output before launch"
        return
    _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
    result = json.loads(output.read_bytes())
    assert result["validation_recovery"][0]["kind"] == "recover-validation-launch"
    assert result["validation_recovery"][0]["node_id"] == node
    child = Path(result["journal_path"]).read_bytes()
    event = json.loads(child.splitlines()[-1])
    assert event["status"] == "blocked"
    assert reason in event["reason"]
    if receipt is not None:
        metadata = json.loads(Path(result["validation_recovery"][0]["evidence"]["metadata_path"]).read_bytes())
        assert metadata["validation_boundary"]["timing"]["receipts"][0]["jsonl"].encode() == receipt
    output.unlink()
    _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
    assert json.loads(output.read_bytes()) == result
    assert Path(result["journal_path"]).read_bytes() == child
    if ledger == "not-run" and not spawn_failed:
        path, output = _restage(git, repo, result)
        _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
        result = json.loads(output.read_bytes())
        (action,) = result["validation_recovery"]
        assert (action["kind"], action["node_id"], action["automatic_retry"]) == ("recover-validation-launch", node, False)
    _recover_blocked_launch(tmp_path, result, frozen, reason, spawn_failed=spawn_failed)
    assert not log.exists()


def _blocked_request(request: dict[str, Any], entry: dict[str, Any], reason: str | None, frozen: Path, tmp_path: Path) -> tuple[Path, Path]:
    """A missing receipt and the worker's limitation alone cannot prove a denied launch."""
    path, output = tmp_path / "resume.json", tmp_path / "resumed.json"
    path.write_text(json.dumps(request))
    if reason is None:
        return path, output
    with pytest.raises(subprocess.CalledProcessError) as rejected:
        _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
    assert b"missing timing receipt requires" in rejected.value.stderr
    assert not output.exists()
    launch = json.loads(Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())["launches"][0]
    denial = {
        "node_id": entry["node_id"],
        "command_started": False,
        "receipt_path": launch["receipt_path"],
        "launch_digest": launch["launch"]["digest"],
        "diagnostic": reason,
    }
    path.write_text(json.dumps({**request, "prelaunch_denials": [denial]}))
    return path, output


def _recover_blocked_launch(tmp_path: Path, result: dict[str, Any], frozen: Path, reason: str, *, spawn_failed: bool) -> None:
    """Use the preserved blocked outcome to request an explicit launch remedy."""
    remedy = {
        **result["lifecycle_input"],
        "artifact_store": str(tmp_path / "remedy"),
        "node_id": result["validation_recovery"][0]["node_id"],
        "failure_kind": "command-launch" if spawn_failed else "cache-access",
        "checks_started": False,
        "reason": reason,
        "remedy": "Use an available shell" if spawn_failed else "Use an accessible cache",
        "environment": "SHELL=/bin/sh" if spawn_failed else "UV_CACHE_DIR=.uv-cache",
        "permission_change": "none",
    }
    retry = tmp_path / "remedy.json"
    retry.write_text(json.dumps(remedy))
    recovered = tmp_path / "recovered.json"
    _cli(
        frozen,
        "recover-validation-launch",
        "--input",
        str(retry),
        "--journal",
        result["journal_path"],
        "--dispatches",
        result["dispatches_path"],
        "--current-capture",
        result["capture_path"],
        "--output",
        str(recovered),
    )
    assert json.loads(recovered.read_bytes())["status"] == "recovered"


def _verify_recovered_boundary(metadata: dict[str, Any], before: dict[str, Any], after: dict[str, Any], receipt: bytes, case: str) -> None:
    """Require original observations and distinguish a completed prefix from a successful gate."""
    boundary = metadata["validation_boundary"]
    assert boundary["timing"]["receipts"][0]["jsonl"].encode() == receipt
    for phase, observation in (("before", before), ("after", after)):
        assert boundary["captures"][phase] == json.loads(Path(observation["capture_path"]).read_bytes())
        assert boundary["workspaces"][phase] == json.loads(Path(observation["workspace_path"]).read_bytes())
        assert metadata["evidence"]["fingerprints"][phase] == boundary["workspaces"][phase]["observed_source_state"]
    if case == "prefix":
        assert metadata["evidence"]["status"] == "blocked"
        assert len(boundary["timing"]["manifest"]["launches"]) == 2
        assert len(boundary["timing"]["receipts"]) == 1


@pytest.mark.parametrize(
    "case",
    [
        "source",
        "input-selection",
        "selection-drift",
        "late",
        "restored",
        "restored-input-selection",
        "restored-index",
        "restored-selection-drift",
        "transient-index",
        "post-workspace",
        "branch",
        "repeated",
        "index",
        "drift",
        "directory",
        "shell",
        "workspace",
        "digest",
        "timing",
        "failed",
        "custom",
        "prefix",
    ],
)
def test_frozen_inflight_validation_survives_staging_at_final_observation(tmp_path: Path, case: str) -> None:  # noqa: PLR0915 - one real, timed execution.
    exit_code = 37 if case == "failed" else 0
    execution = "input-selection" if case == "transient-index" else case.removeprefix("restored-")
    git, repository, bundle, dispatches, frozen, dispatch_path = _frozen_run(
        tmp_path,
        early=True,
        input_selection=execution in {"input-selection", "selection-drift"},
        custom_capture=case == "custom",
        exit_code=exit_code,
        second_command=case == "prefix",
        report=case == "digest",
    )
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "validation")
    node, dispatch = entry["node_id"], entry["dispatch"]
    journal = tmp_path / "execution.jsonl"
    _cli(frozen, "journal-append", "--input", str(tmp_path / "bootstrap.json"), "--journal", str(journal), "--node-id", node, "--status", "in-flight")
    prior_journal = journal.read_bytes()
    shell = tmp_path / "temporary-shell"
    launch = _inflight_launch(entry, frozen, shell, case)
    before = _observe(entry, "before")
    _run_observed_command(launch, repository, case, exit_code, git)
    receipt_path = Path(launch["receipt_path"])
    receipt = receipt_path.read_bytes()
    log = Path(dispatch["validation_unit"]["allowed_artifacts"][0]["path"])
    original = log.read_bytes()
    index = _observe_staging(entry, git, repository, case)
    after = dispatch["validation_observations"]["after"]
    payload = _timed_payload(entry, execution, exit_code, receipt, log)
    _cli(frozen, "publish-worker-payload", "--input", entry["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    if case.startswith("restored") or case == "transient-index":
        if case != "transient-index":
            _run_test_git(git, "-C", str(repository), "restore", "--staged", "tool.py")
        _compile_after_restore(frozen, dispatch_path, journal, entry, case=case)
        assert log.read_bytes() == original
        assert receipt_path.read_bytes() == receipt
        return
    _simulate_interrupted_compile(case, frozen, dispatch_path, journal, entry)
    _simulate_drift(case, dispatch, log, shell, receipt_path)
    request = {
        **bundle["lifecycle_input"],
        "previous_capture": bundle["capture"],
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "journal_path": str(journal),
        "dispatches_path": str(dispatch_path),
        "artifact_store": str(tmp_path / "continued"),
    }
    request_path, output = tmp_path / "resume.json", tmp_path / "resumed.json"
    request_path.write_text(json.dumps(request))
    command = ("resume-after-external-metadata", "--input", str(request_path), "--output", str(output))
    if case in {"timing", "workspace", "digest"}:
        with pytest.raises(subprocess.CalledProcessError) as rejected:
            _cli(frozen, *command)
        assert b"obtain-evidence" in rejected.value.stderr
        if case in {"workspace", "digest"}:
            assert b"workspace snapshot differs from its original observation" in rejected.value.stderr
        assert not output.exists()
        assert journal.read_bytes() == prior_journal
        assert (repository / ".git/index").read_bytes() == index
        assert log.read_bytes() == original
        return
    recovery = json.loads(_cli(frozen, *command).stdout)["validation_recovery"][0]
    result = json.loads(output.read_bytes())
    assert journal.read_bytes() == prior_journal
    assert (repository / ".git/index").read_bytes() == index
    assert receipt_path.read_bytes() == receipt
    assert recovery["automatic_retry"] is False
    metadata = json.loads(Path(recovery["evidence"]["metadata_path"]).read_bytes())
    if case == "post-workspace":
        _verify_recovered_paths(entry, recovery, result)
    _verify_recovered_boundary(metadata, before, after, receipt, case)
    assert metadata["normalized_record"]["executions"] == payload["executions"]
    if case in {"branch", "index", "drift", "directory", "shell", "failed", "prefix", "selection-drift"}:
        assert recovery["kind"] == "revalidate"
        assert node in result["recheck_node_ids"]
        _reject_old_journal(frozen, journal, node, recovery["evidence"])
        if case == "directory":
            assert "validation-directory-unavailable" in result["recheck_reason_counts"]
            log.parent.mkdir()
        log.write_text("rerun")
        assert Path(result["validation_log_archives"][0]["path"]).read_bytes() == original
        return
    assert recovery["kind"] == "continue-review"
    assert recovery["scheduling_gate"] == "historical-source-pass"
    assert recovery["formal_reuse"] == "unproven"
    args = _verify_recovered_schedule(frozen, result, node)
    if case == "source":
        _verify_current_gate_request(tmp_path, frozen, request, entry, result)
        child = Path(result["journal_path"]).read_bytes()
        _cli(frozen, *command)
        assert Path(result["journal_path"]).read_bytes() == child
        log.write_bytes(b"rotated")
        rotated = tmp_path / "rotated.json"
        _cli(frozen, "next-ready", *args, "--output", str(rotated))
        held = json.loads(rotated.read_bytes())
        assert not held["ready_dispatches"]
        audit = next(item["node_id"] for item in held["waiting"] if node in item.get("pre_review_validation_blockers", []))
        with pytest.raises(subprocess.CalledProcessError) as refused:
            _cli(frozen, "journal-append", *args[:2], "--journal", result["journal_path"], "--node-id", audit, "--status", "in-flight")
        assert b"pre-review validation has not passed" in refused.value.stderr
        assert Path(result["journal_path"]).read_bytes() == child
        log.write_bytes(original)
        _verify_historical_fallback(frozen, result, args)
        tool = repository / "tool.py"
        previous = tool.read_bytes()
        tool.write_text("value = 42\n")
        with pytest.raises(subprocess.CalledProcessError) as changed:
            _cli(frozen, "next-ready", *args, "--output", str(tmp_path / "edited.json"))
        assert b"source changed" in changed.value.stderr
        tool.write_bytes(previous)
    if case == "repeated":
        _recheck_after_rotation(git, repository, frozen, result, log)
        with pytest.raises(subprocess.CalledProcessError) as stale:
            _cli(frozen, "next-ready", *args, "--output", str(tmp_path / "stale.json"))
        assert b"index changed" in stale.value.stderr
    _reject_timing_tamper(frozen, result, args)


def _verify_current_gate_request(tmp_path: Path, frozen: Path, request: dict[str, Any], entry: dict[str, Any], historical: dict[str, Any]) -> None:
    """Request current proof from the same parent without changing the checkout or the first continuation."""
    path, output = tmp_path / "formal-request.json", tmp_path / "formal.json"
    path.write_text(json.dumps({**request, "artifact_store": str(tmp_path / "formal"), "require_current_validation": True}))
    _cli(frozen, "resume-after-external-metadata", "--input", str(path), "--output", str(output))
    result = json.loads(output.read_bytes())
    assert result["validation_recovery"][0]["kind"] == "revalidate"
    assert result["validation_log_archives"] == historical["validation_log_archives"]
    unit = next(item for item in result["dispatch_set"]["dispatches"] if item["node_id"] == entry["node_id"])
    _cli(frozen, "prepare-validation-timing", "--input", unit["worker_payload_contract_path"], "--shell-policy", str(tmp_path / "shell.json"))
    ready = tmp_path / "formal-ready.json"
    _cli(
        frozen,
        "next-ready",
        "--input",
        result["lifecycle_input_path"],
        "--dispatches",
        result["dispatches_path"],
        "--journal",
        result["journal_path"],
        "--current-capture",
        result["capture_path"],
        "--output",
        str(ready),
    )
    (replacement,) = json.loads(ready.read_bytes())["ready_dispatches"]
    assert replacement["node_id"] == entry["node_id"]
    for key in ("worker_payload_path", "artifact_path", "metadata_path"):
        assert replacement[key] != entry[key]
        assert not Path(replacement[key]).exists()


def _verify_historical_fallback(frozen: Path, result: dict[str, Any], args: tuple[str, ...]) -> None:
    """A ready audit can move to the coordinator while formal readiness remains blocked."""
    root = Path(result["journal_path"]).parent
    ready = json.loads((root / "ready.json").read_bytes())
    node = next(item["node_id"] for item in ready["ready_dispatches"] if item["dispatch"]["mode"] == "audit")
    request = {**result["lifecycle_input"], "artifact_store": str(root / "fallback"), "node_id": node, "worker_created": False, "reason": "No worker slot."}
    path, output = root / "fallback.json", root / "transition.json"
    path.write_text(json.dumps(request))
    _cli(frozen, "fallback-to-coordinator", "--input", str(path), *args[2:], "--output", str(output))
    fallback = json.loads(output.read_bytes())
    assert (fallback["node_id"], fallback["execution_location"]) == (node, "coordinator")


def _verify_recovered_paths(entry: dict[str, Any], recovery: dict[str, Any], result: dict[str, Any]) -> None:
    """The child consumes the recovered pair while ordinary compiler files remain untouched."""
    preserved = next(item for item in result["dispatch_set"]["dispatches"] if item["node_id"] == entry["node_id"])
    for key in ("artifact_path", "metadata_path"):
        assert Path(entry[key]).read_bytes() == b"interrupted publication"
        assert preserved[key] == recovery["evidence"][key]
        assert preserved[key] != entry[key]
    for key in ("worker_input_path", "worker_execution_path"):
        assert preserved[key] != entry[key]
    assert json.loads(Path(entry["worker_input_path"]).read_bytes()) == entry


@pytest.mark.parametrize(
    ("dependency_kind", "log_kind"),
    [
        ("none", "file"),
        ("none", "symlink"),
        ("input-selection", "file"),
        ("index", "file"),
        ("index", "directory"),
        ("index", "aliased-directory"),
        ("index", "symlink"),
    ],
)
def test_frozen_validator_handoffs_release_source_review_without_metadata_ci_replay(tmp_path: Path, dependency_kind: str, log_kind: str) -> None:  # noqa: PLR0915 - frozen execution through metadata continuation.
    """Use the frozen worker's capture commands and check that an unavailable validation contract still blocks delivery."""
    git, repository, bundle, dispatches, frozen, dispatch_path = _frozen_run(
        tmp_path, early=True, input_selection=dependency_kind == "input-selection", log_kind=log_kind
    )
    validator = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "validation")
    view = json.loads(Path(validator["worker_execution_path"]).read_bytes())
    assert view["dispatch"]["validation_observations"] == validator["dispatch"]["validation_observations"]
    assert "Before execution, run validation_observations.before.capture_command then its workspace_command" in view["instructions"]
    assert "After execution, run validation_observations.after.capture_command then its workspace_command before publishing" in view["instructions"]
    policy = tmp_path / "shell.json"
    policy.write_text(json.dumps({"shell_argv": ["/bin/sh", "-c"]}))
    _cli(frozen, "prepare-validation-timing", "--input", validator["worker_payload_contract_path"], "--shell-policy", str(policy))
    launch = json.loads(Path(validator["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())["launches"][0]
    before = _observe(validator, "before")
    subprocess.run(launch["execute_command"], check=True, capture_output=True, timeout=60)  # noqa: S603 - explicit runtime-owned fixture launch.
    after = _observe(validator, "after")
    receipt_path = Path(launch["receipt_path"])
    receipt_bytes = receipt_path.read_bytes()
    log = Path(validator["dispatch"]["validation_unit"]["allowed_artifacts"][0]["path"])
    payload = _timed_payload(validator, dependency_kind, 0, receipt_bytes, log)
    execution = payload["executions"][0]
    assert execution["command"] == launch["command"]
    assert execution["working_directory"] == launch["working_directory"]
    _cli(frozen, "publish-worker-payload", "--input", validator["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    journal = tmp_path / "execution.jsonl"
    compile_args = (
        frozen,
        tmp_path / "bootstrap.json",
        dispatch_path,
        journal,
        validator,
        before["capture_path"],
        after["capture_path"],
        tmp_path / "validated.json",
    )
    if (dependency_kind, log_kind) == ("none", "file"):
        with pytest.raises(subprocess.CalledProcessError) as rejected:
            _compile(*compile_args, "--workspace-before", before["workspace_path"], "--workspace-after", before["workspace_path"])
        assert b"after workspace must use its dispatched artifact path" in rejected.value.stderr
        assert not journal.exists()
        tool = repository / "tool.py"
        saved = tool.read_bytes()
        tool.write_text("value = 42\n")
        with pytest.raises(subprocess.CalledProcessError) as stale:
            _compile(*compile_args, "--workspace-before", before["workspace_path"], "--workspace-after", after["workspace_path"])
        assert b"source changed" in stale.value.stderr
        assert not journal.exists()
        assert not Path(validator["artifact_path"]).exists()
        assert not Path(validator["metadata_path"]).exists()
        assert not tuple(Path(validator["worker_payload_path"]).parent.glob("*.sealed.json"))
        tool.write_bytes(saved)
    _compile(*compile_args, "--workspace-before", before["workspace_path"], "--workspace-after", after["workspace_path"])
    if dependency_kind == "index" and log_kind == "file":
        log.write_bytes(b"rotated before staging")
    _stage_index_only(git, repository, 2)
    request = {
        **bundle["lifecycle_input"],
        "previous_capture": bundle["capture"],
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "journal_path": str(journal),
        "dispatches_path": str(dispatch_path),
        "artifact_store": str(tmp_path / "continued"),
    }
    request_path, output = tmp_path / "resume.json", tmp_path / "resumed.json"
    request_path.write_text(json.dumps(request))
    _cli(frozen, "resume-after-external-metadata", "--input", str(request_path), "--output", str(output))
    result = json.loads(output.read_bytes())
    decision = next(item for item in result["node_decisions"] if item["node_id"] == validator["node_id"])
    if dependency_kind == "index":
        assert decision["disposition"] == "recheck"
        archive = result["validation_log_archives"][0]
        assert archive["evidence_id"] == validator["dispatch"]["evidence_id"]
        if log_kind in {"directory", "aliased-directory"}:
            assert archive["original_digest_mode"] == "recursive-content-sha256-v2"
            archived_bytes = Path(archive["path"]).read_bytes()
            with tarfile.open(archive["path"]) as retained:
                output = retained.extractfile("nested/ci.log")
                assert output is not None
                assert output.read() == b"passed"
                assert retained.getmember("empty").isdir()
                assert retained.getmember("external-link").issym()
                assert retained.getmember("external-link").linkname == str(tmp_path / "outside.log")
            assert b"external bytes must not be archived" not in archived_bytes
            (Path(archive["original_path"]) / "nested/ci.log").write_text("subsequent validation output\n")
            assert Path(archive["path"]).read_bytes() == archived_bytes
        elif log_kind == "symlink":
            assert archive["original_digest_mode"] == "symlink-target-v1"
            assert Path(archive["path"]).read_bytes() == b"ci.log"
            original = Path(archive["original_path"])
            target = next(item for item in result["validation_log_archives"] if item["original_path"] == str(original.resolve()))
            assert target["original_digest_mode"] == "content-sha256-v1"
            assert Path(target["path"]).read_bytes() == b"passed"
            original.write_bytes(b"later execution")
            assert Path(target["path"]).read_bytes() == b"passed"
            original.unlink()
            original.symlink_to("replacement.log")
            assert Path(archive["path"]).read_bytes() == b"ci.log"
        else:
            assert Path(archive["path"]).read_bytes() == b"passed"
            Path(archive["original_path"]).write_text("subsequent validation output\n")
            assert Path(archive["path"]).read_bytes() == b"passed"
        assert Path(archive["path"]).stat().st_mode & 0o222 == 0
        assert receipt_path.read_bytes() == receipt_bytes
        return
    assert decision["scheduling_gate"] == "historical-source-pass"
    assert decision["formal_reuse"] == "unproven"
    lifecycle = result["lifecycle_input"]
    journal_path = Path(result["journal_path"])
    prefix = journal_path.read_bytes()
    for entry in result["dispatch_set"]["dispatches"]:
        if entry["dispatch"]["mode"] not in {"audit", "independent-review"}:
            continue
        payload = _compact_audit_payload(entry) if entry["dispatch"]["mode"] == "audit" else _compact_independent_payload(entry["dispatch"])
        if entry["dispatch"]["mode"] == "independent-review":
            payload.update(before_state=result["current_source_state"], after_state=result["current_source_state"])
        _cli(frozen, "publish-worker-payload", "--input", entry["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
        _compile(
            frozen,
            Path(result["lifecycle_input_path"]),
            Path(result["dispatches_path"]),
            Path(result["journal_path"]),
            entry,
            result["capture_path"],
            result["capture_path"],
            tmp_path / (entry["node_id"] + ".compiled.json"),
        )
    if (dependency_kind, log_kind) == ("none", "file"):
        progressed = journal_path.read_bytes()
        assert len(progressed) > len(prefix)
        replay = tmp_path / "replayed.json"
        _cli(frozen, "resume-after-external-metadata", "--input", str(request_path), "--output", str(replay))
        assert json.loads(replay.read_bytes()) == result
        assert journal_path.read_bytes() == progressed
    assert receipt_path.read_bytes() == receipt_bytes
    report = tmp_path / "delivery.json"
    _cli(
        frozen,
        "report-delivery",
        "--input",
        result["lifecycle_input_path"],
        "--dispatches",
        result["dispatches_path"],
        "--journal",
        result["journal_path"],
        "--current-capture",
        result["capture_path"],
        "--output",
        str(report),
    )
    delivery = json.loads(report.read_bytes())
    assert delivery["pending_semantic_node_ids"] == []
    assert delivery["repository_readiness"] == "blocked"
    assert any("validation-contract-unavailable" in blocker for blocker in delivery["blockers"])
    assert next(item for item in delivery["validation"] if item["node_id"] == decision["node_id"])["status"] == "historical-only"
    previous = next(item for item in delivery["source_history"] if item["node_id"] == decision["node_id"])
    assert (previous["status"], previous["current_disposition"]) == ("passed", "historical-scheduling-gate")


@pytest.mark.parametrize("external_read", [False, True])
def test_frozen_audit_repair_reuse_and_range_read_commit_continuation(tmp_path: Path, external_read: bool) -> None:  # noqa: PLR0915 - complete frozen workflow.
    """Keep the original dispatch on disk so the repaired run must justify its new read scope from continuation evidence."""
    git, repository, bundle, dispatches, frozen, dispatch_path = _frozen_run(tmp_path, early=False)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("skill_id") == "python-cli-review")
    payload = _compact_audit_payload(audit)
    external = tmp_path / "registry-dependency.rs"
    if external_read:
        external.write_text("pub fn dependency() {}\n")
        payload["nearby_contract_owners"].append(str(external))
    payload["commands_executed"] = [shlex.join(["cat", path]) for path in payload["nearby_contract_owners"]]
    for command in payload["commands_executed"]:
        subprocess.run(shlex.split(command), check=True, capture_output=True, timeout=60)  # noqa: S603 - exact fixture instruction reads.
    _cli(frozen, "publish-worker-payload", "--input", audit["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    journal = tmp_path / "execution.jsonl"
    _compile(frozen, tmp_path / "bootstrap.json", dispatch_path, journal, audit, bundle["capture_path"], bundle["capture_path"], tmp_path / "audited.json")
    original = Path(audit["artifact_path"]).read_bytes()
    (repository / "state.rs").write_text("pub fn state() { let value = 2; }\n")
    (repository / "extra.txt").write_text("repair-added boundary fixture\n")
    bundle["planning_input"]["routing_overrides"].append(
        {
            "catalog_id": "repo.tooling",
            "disposition": "selected",
            "reason": "The scripted repair introduces a repository input contract outside the unchanged Python CLI",
            "applicability_evidence": ["extra.txt is a new untracked repository input"],
            "review_surface": ["extra.txt"],
            "owners": ["tooling"],
        }
    )
    current = _scope_data(git, repository, "baseline", None, ())
    request = {
        **bundle["lifecycle_input"],
        "previous_capture": bundle["capture"],
        "new_capture": current,
        "planning_template": bundle["planning_input"],
        "repair_epoch": 1,
        "changed_paths": ["state.rs", "extra.txt"],
        "authorization_before": "review-and-fix",
        "authorization_after": "review-and-fix",
        "state_verification_command": bundle["materialization_input"]["state_verification_command"],
        "journal_path": str(journal),
        "dispatches_path": str(dispatch_path),
        "artifact_store": str(tmp_path / "repair"),
    }
    request_path, output = tmp_path / "repair.json", tmp_path / "repaired.json"
    request_path.write_text(json.dumps(request))
    _cli(frozen, "advance-after-mutation", "--input", str(request_path), "--output", str(output))
    result = json.loads(output.read_bytes())
    if external_read:
        assert audit["dispatch"]["evidence_id"] not in result["reused_evidence_ids"]
        decision = next(item for item in result["reuse_decisions"] if item["node_id"] == audit["node_id"])
        assert decision["rejected_inputs"] == [{"path": str(external), "classification": "unbound-external-source"}]
        assert Path(audit["artifact_path"]).read_bytes() == original
        return
    assert audit["dispatch"]["evidence_id"] in result["reused_evidence_ids"]
    assert Path(audit["artifact_path"]).read_bytes() == original
    independent = next(entry for entry in result["dispatch_set"]["dispatches"] if entry["dispatch"]["mode"] == "independent-review")
    dispatch = independent["dispatch"]
    comparison = shlex.split(dispatch["change_target"])
    assert comparison[comparison.index("diff") + 1] == bundle["capture"]["head"]
    assert comparison[comparison.index("--") + 1 :] == current["captured_scope_paths"]
    # The original immutable plan/dispatch continues to advertise only its old scope.
    assert "extra.txt" not in bundle["planning_input"]["change_target"]
    # Complete the remaining source audits, then publish the independent reviewer once.
    for entry in result["dispatch_set"]["dispatches"]:
        if entry["dispatch"]["mode"] != "audit":
            continue
        _cli(frozen, "publish-worker-payload", "--input", entry["worker_payload_contract_path"], stdin=json.dumps(_compact_audit_payload(entry)).encode())
        _compile(
            frozen,
            Path(result["lifecycle_input_path"]),
            Path(result["dispatches_path"]),
            Path(result["journal_path"]),
            entry,
            result["capture_path"],
            result["capture_path"],
            tmp_path / (entry["node_id"] + ".compiled.json"),
        )
    payload = _compact_independent_payload(dispatch)
    payload["nearby_contract_owners"].extend([independent["worker_input_path"], dispatch["payload_schema"]["path"]])
    commands = [shlex.join(["sed", "-n", "1,600p", path]) for path in dispatch["owned_paths"]]
    commands += [shlex.join(["cat", path]) for path in payload["nearby_contract_owners"]]
    for command in commands:
        subprocess.run(shlex.split(command), cwd=repository, check=True, capture_output=True, timeout=60)  # noqa: S603 - bounded fixture reads.
    captures = []
    for phase in ("before", "after"):
        capture = tmp_path / f"independent-{phase}.json"
        command = dispatch["state_verification_command"] + " > " + shlex.quote(str(capture))
        subprocess.run(["/bin/sh", "-c", command], check=True, timeout=60)  # noqa: S603 - exact generated fixture capture.
        captures.append(str(capture))
        commands.append(command)
    payload["commands_executed"] = commands
    _cli(frozen, "publish-worker-payload", "--input", independent["worker_payload_contract_path"], stdin=json.dumps(payload).encode())
    _compile(
        frozen,
        Path(result["lifecycle_input_path"]),
        Path(result["dispatches_path"]),
        Path(result["journal_path"]),
        independent,
        captures[0],
        captures[1],
        tmp_path / "independent.compiled.json",
    )
    sealed = Path(independent["artifact_path"]).read_bytes()
    _run_test_git(git, "-C", str(repository), "add", ".")
    _run_test_git(git, "-C", str(repository), "commit", "-m", "Authorized reviewed fixture")
    committed = _scope_data(git, repository, "baseline", None, ())
    handoff = {
        **result["lifecycle_input"],
        "previous_capture": current,
        "new_capture": committed,
        "journal_path": result["journal_path"],
        "dispatches_path": result["dispatches_path"],
        "artifact_store": str(tmp_path / "committed"),
        "authorization": {
            "operation": "branch-commit",
            "repository_root": str(repository),
            "branch": committed["branch"],
            "source_state": result["new_source_state"],
            "user_authorization": "Commit the reviewed fixture.",
        },
        "independent_reviews": {
            independent["node_id"]: {
                "change_target": dispatch["change_target"],
                "comparison_commit": current["head"],
                "reason": "Same complete source and fixed comparison after the authorized fixture commit.",
            }
        },
        "native_ci": {
            entry["node_id"]: {"commands": [f"native-ci --commit {committed['head']}"], "checks": [{"name": "CI", "target": "fixture"}]}
            for entry in result["dispatch_set"]["dispatches"]
            if entry["dispatch"]["mode"] == "validation"
        },
    }
    handoff_path, committed_path = tmp_path / "handoff.json", tmp_path / "committed.json"
    handoff_path.write_text(json.dumps(handoff))
    _cli(frozen, "resume-after-authorized-commit", "--input", str(handoff_path), "--output", str(committed_path))
    continuation = json.loads(committed_path.read_bytes())
    assert independent["node_id"] in continuation["preserved_node_ids"]
    assert Path(independent["artifact_path"]).read_bytes() == sealed
    metadata = json.loads(Path(independent["metadata_path"]).read_bytes())
    assert metadata["normalized_record"]["commands_executed"] == commands
    assert metadata["normalized_record"]["runtime_inputs"]
