"""Executable bootstrap, runner, timing and fresh-worker handoff regressions."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data, persist_capture
from graph_tool import install_tool
from review_graph_bootstrap import RUNTIME_SCHEMA, bootstrap_document
from review_graph_execution import capture_execution_context, command_prefix
from review_graph_isolation import IsolationPublicationError
from review_graph_plan import plan_from_document
from review_graph_read_provenance import bind_runtime_reads
from review_graph_schema import require_schema_definition
from review_graph_session import _check_portable_references, freeze_runtime, verify_snapshot
from review_graph_timing import _seconds, completed_timing, timing_blocker, timing_documents, verify_saved_execution
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    _fixture_receipts,
    _materialize,
    _prepare_all_fixture_timing,
    _publish,
    _run_test_git,
    _sparse_plan_document,
    _worker_input_document,
    _worker_input_fixture,
)
from test_support_review_graph_evidence import _compact_audit_payload, _execution_payload
from test_support_review_graph_handoffs import _external, _handoff, _staging_fixture
from test_support_review_graph_lifecycle import _baseline_planning_inputs
from test_support_review_graph_sessions import _fixture, _invoke

if TYPE_CHECKING:
    from collections.abc import Generator


@pytest.mark.parametrize("form", ["token", "relative", "absolute", "outside", "symlink"])
def test_static_reference_diagnostics_precede_freezing(tmp_path: Path, form: str) -> None:
    root = tmp_path / "skills"
    reference = root / "tool/references/policy.md"
    reference.parent.mkdir(parents=True)
    reference.write_text("policy\n")
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n")
    link = root / "tool/references/link.md"
    link.symlink_to(reference)
    choices = {
        "token": "$SKILLS_ROOT/tool/references/policy.md",
        "relative": "tool/references/policy.md",
        "absolute": str(reference),
        "outside": str(outside),
        "symlink": str(link),
    }
    path = tmp_path / "template.json"
    path.write_text(json.dumps({"routing_overrides": [{"static_references": [choices[form]]}]}))
    if form in {"token", "relative"}:
        _check_portable_references(path, root)
    else:
        expected = {"absolute": r"use \$SKILLS_ROOT/tool/references/policy.md or tool/references/policy.md", "outside": "outside", "symlink": "symlink"}
        with pytest.raises(ValueError, match=expected[form]):
            _check_portable_references(path, root)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["outside.md", "skills", "template.json"]


def test_starter_to_grouped_schedule_and_continuation_without_plan_transcription(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, choices = _fixture(tmp_path)
    status, bundle_path = _invoke(tmp_path, capture, choices)
    assert status == 0
    bootstrap = json.loads(capsys.readouterr().out)
    assert runtime.main(bootstrap["next_command"][2:]) == 0
    materialized = json.loads(capsys.readouterr().out)
    capacity = Path(materialized["scheduler_prerequisite"]["path"])
    capacity.write_text(json.dumps({"source": "fixture aggregate", "concurrent_worker_limit": 3, "active_workers": 0}))
    assert runtime.main(materialized["next_command"][2:]) == 0
    first = json.loads(capsys.readouterr().out)
    result = json.loads(Path(first["output"]["path"]).read_bytes())
    schedule = json.loads(Path(result["schedule_input_path"]).read_bytes())
    require_schema_definition(schedule, RUNTIME_SCHEMA, "schedule-ready")
    assert schedule["plan"] == json.loads(bundle_path.read_bytes())["plan"]
    assert "worker_capacity" not in schedule
    assert result["reserved_node_ids"]
    assert (
        runtime.main(
            [
                "schedule-ready",
                "--input",
                result["schedule_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                result["current_capture_path"],
                "--worker-capacity",
                str(capacity),
                "--output",
                str(tmp_path / "next.json"),
            ]
        )
        == 0
    )
    second = json.loads((tmp_path / "next.json").read_bytes())
    assert not set(second["ready_node_ids"]) & set(result["reserved_node_ids"])
    assert set(result["reserved_node_ids"]) <= set(second["reserved_node_ids"])
    capsys.readouterr()
    print(
        json.dumps(
            {
                "initial_cli_invocations_after_capture": 3,
                "initial_protocol_operations_after_capture": 4,
                "model_facing_receipt_bytes": sum(len(json.dumps(value).encode()) for value in (bootstrap, materialized, first)),
                "operator_capacity_bytes": capacity.stat().st_size,
                "source_review_executions": 0,
                "validator_executions": 0,
                "model_tokens": None,
                "provider_cost": None,
            }
        )
    )


def test_validation_log_stream_verifies_every_chunk_before_publication(tmp_path: Path) -> None:
    log = tmp_path / "ci.log"
    archive = tmp_path / "saved.log"
    payload = b"step complete\r\n" * 160_000 + b"\x00\xffend"
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    log.write_bytes(payload[:-1] + b"!")
    with log.open("rb") as stream, pytest.raises(ValueError, match="log changed before archival"):
        runtime._publish_log_stream(stream, archive, digest)
    assert list(tmp_path.iterdir()) == [log]
    log.write_bytes(payload)
    with log.open("rb") as stream:
        runtime._publish_log_stream(stream, archive, digest)
    assert archive.read_bytes() == payload
    assert runtime._archived_log_digest(archive) == digest
    with log.open("rb") as stream:
        runtime._publish_log_stream(stream, archive, digest)
        assert stream.tell() == 0


def _staging_observations(tmp_path: Path, *, during_append: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, Path], dict[str, Any]]:
    """Use the same authenticated captures and snapshots as a dispatched validation."""
    git, repo, template, _capture = _baseline_planning_inputs(tmp_path)
    (repo / "state.rs").write_text("pub fn state() { assert!(true); }\n")
    (repo / "tool.py").write_text("value = 2\n")
    if during_append:
        _run_test_git(git, "-C", str(repo), "add", ".")
    capture = _scope_data(git, repo, "staged" if during_append else "worktree", None, ())
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repo)
    lifecycle, dispatches, dispatch_path = _materialize(tmp_path, capture, plan)
    paths = {"dispatches": dispatch_path, "input": tmp_path / "input.json", "journal": tmp_path / "journal.jsonl"}
    paths["input"].write_text(json.dumps(lifecycle))
    _prepare_all_fixture_timing(dispatches)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "validation")
    observations = entry["dispatch"]["validation_observations"]
    for name, phase in observations.items():
        persist_capture(capture, Path(phase["capture_path"]))
        args = Namespace(
            dispatches=paths["dispatches"], node_id=entry["node_id"], current_capture=Path(phase["capture_path"]), output=Path(phase["workspace_path"])
        )
        workspace = runtime._snapshot_workspace_from_files(lifecycle, args)
        assert workspace["capture_digest"] == runtime.digest_json(capture)
        assert ("validation_log_archives" in workspace) == (name == "after")
        runtime._publish_workspace_observation(Path(phase["workspace_path"]), json.dumps(workspace).encode())
    return lifecycle, entry, paths, capture


@pytest.mark.parametrize("during_append", [False, True])
def test_validation_publication_rolls_back_late_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], during_append: bool
) -> None:
    lifecycle, entry, paths, capture = _staging_observations(tmp_path, during_append=during_append)
    repo = Path(capture["repository_root"])
    git = "git"
    observations = entry["dispatch"]["validation_observations"]
    after_capture = Path(observations["after"]["capture_path"])
    payload = _execution_payload(entry, "passed", 0, "0s")
    _fixture_receipts(entry, payload)
    _publish(entry, payload)
    output, journal = tmp_path / "ordinary.json", paths["journal"]
    runtime.append_journal_event(journal, lifecycle, runtime.JournalEventRequest(entry["node_id"], "in-flight"))
    original = journal.read_bytes()
    observed = []

    def index(_repository: Path) -> str:
        """Simulate external staging only once the indicated writes are visible."""
        changed = journal.read_bytes() != original if during_append else output.exists()
        observed.append(changed)
        return "staged" if changed else str(capture["index_fingerprint"])

    monkeypatch.setattr(runtime, "live_index_fingerprint", index)
    arguments = [
        "compile-node",
        "--input",
        str(paths["input"]),
        "--dispatches",
        str(paths["dispatches"]),
        "--journal",
        str(journal),
        "--node-id",
        entry["node_id"],
        "--before-capture",
        observations["before"]["capture_path"],
        "--after-capture",
        str(after_capture),
        "--workspace-before",
        observations["before"]["workspace_path"],
        "--workspace-after",
        observations["after"]["workspace_path"],
        "--output",
        str(output),
    ]
    assert runtime.main(arguments) == 2
    diagnostic = capsys.readouterr().err
    if during_append:
        assert "recapture-source" in diagnostic
        assert "resume-after-external-metadata" not in diagnostic
    else:
        assert "resume-after-external-metadata" in diagnostic
    assert observed[0] is False
    assert observed[-1] is True
    assert journal.read_bytes() == original
    assert not output.exists()
    assert not Path(entry["metadata_path"]).exists()
    assert not Path(entry["artifact_path"]).exists()
    assert Path(entry["worker_payload_path"]).exists()
    if during_append:
        (repo / "tool.py").write_text("value = 3\n")
        _run_test_git(git, "-C", str(repo), "add", ".")
        after_capture.unlink()
        Path(observations["after"]["receipt_path"]).unlink()
        persist_capture(_scope_data(git, repo, "staged", None, ()), after_capture)
        # The changed staged capture must be rejected before reading the live index again.
        observed.clear()
        assert runtime.main(arguments) == 2
        assert "recapture-source" in capsys.readouterr().err
        assert not observed
        assert journal.read_bytes() == original
        assert not output.exists()


def test_validation_append_rolls_back_a_concurrent_source_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    persist = runtime._persist_journal_event

    def edit_after_append(*args: Any, **kwargs: Any) -> None:
        persist(*args, **kwargs)
        (tmp_path / "repository" / "tool.py").write_text("value = 42\n")

    monkeypatch.setattr(runtime, "_persist_journal_event", edit_after_append)
    with pytest.raises(ValueError, match="source changed"):
        _handoff(tmp_path, dependencies=[])
    assert not (tmp_path / "execution.jsonl").exists()
    assert not (tmp_path / "compiled.json").exists()
    assert (tmp_path / "repository" / "tool.py").read_text() == "value = 42\n"


def test_interrupt_after_journal_commit_preserves_validation_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    append = runtime._journal_append
    interrupt = KeyboardInterrupt()

    @contextmanager
    def interrupt_after_commit(*args: Any, **kwargs: Any) -> Generator[object]:
        with append(*args, **kwargs) as transaction:
            yield transaction
        raise interrupt

    monkeypatch.setattr(runtime, "_journal_append", interrupt_after_commit)
    with pytest.raises(KeyboardInterrupt) as failure:
        _handoff(tmp_path, dependencies=[])
    assert failure.value is interrupt

    event = json.loads((tmp_path / "execution.jsonl").read_bytes())
    assert event["status"] == "accepted"
    result = json.loads((tmp_path / "compiled.json").read_bytes())
    assert result["journal_event"] == event
    metadata = json.loads(Path(result["metadata_path"]).read_bytes())
    assert runtime.digest_bytes(Path(result["artifact_path"]).read_bytes()) == event["evidence"]["artifact_digest"]
    assert runtime.digest_bytes(Path(result["worker_payload_path"]).read_bytes()) == metadata["worker_payload_digest"]


def test_retained_execution_requires_typed_policy_fields(subtests: pytest.Subtests) -> None:
    boundary = {"workspaces": {"before": {}, "after": {}}, "captures": {}}
    timing = {"receipts": [], "manifest": {"policy": {"shell_argv": ["/bin/sh", "-c"]}}}
    for name in ("launch_blocked", "selection_verified"):
        with subtests.test(name=name), pytest.raises(TypeError, match=name):
            runtime._retained_execution({**boundary, "timing": {**timing, name: "true"}})
    with pytest.raises(ValueError, match="shell_argv"):
        runtime._retained_execution({**boundary, "timing": {**timing, "manifest": {"policy": {"shell_argv": []}}}})


@pytest.mark.parametrize("change", ["index", "parent journal", "external edit", "unstaged"])
def test_resume_checks_for_changes_after_archival_even_without_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    if change == "external edit":
        request, _validator, repository, entries = _external(tmp_path)
        audit = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    else:
        git, repository, request, audit, _entries = _staging_fixture(tmp_path)
    archive = runtime._archive_metadata_validation_logs
    journal = Path(request["journal_path"])
    original = journal.read_bytes()

    def change_after_archive(*args: Any) -> list[dict[str, str]]:
        result = archive(*args)
        if change == "index":
            _run_test_git(git, "-C", str(repository), "add", "state.rs")
        else:
            runtime.append_journal_event(journal, request, runtime.JournalEventRequest(audit["node_id"], "invalidated", reason="Review invalidated."))
        return result

    publish = runtime._write_metadata_journal

    def edit_during_publication(*args: Any, **kwargs: Any) -> None:
        (repository / "tool.py").write_text("value = 42\n")
        publish(*args, **kwargs)

    if change == "unstaged":
        monkeypatch.setattr(runtime, "_write_metadata_journal", edit_during_publication)
    else:
        monkeypatch.setattr(runtime, "_archive_metadata_validation_logs", change_after_archive)
    resume = runtime.resume_after_external_source if change == "external edit" else runtime.resume_after_external_metadata
    message = {"index": "index changed", "unstaged": "source changed"}.get(change, "parent journal changed")
    with pytest.raises(ValueError, match=message):
        resume(request)
    assert not (Path(request["artifact_store"]) / "execution.jsonl").exists()
    if change in {"index", "unstaged"}:
        assert journal.read_bytes() == original
    else:
        assert json.loads(journal.read_bytes().splitlines()[-1])["status"] == "invalidated"
    if change == "index":
        assert not (Path(request["artifact_store"]) / "dispatches.json").exists()


def test_interrupted_workspace_publication_allows_a_changed_retry_until_the_snapshot_exists(tmp_path: Path) -> None:
    args = Namespace(operation="snapshot-workspace")
    path = tmp_path / "workspace.json"
    seal = runtime._workspace_seal(path)
    # An interruption left the first seal, then the index changed before the retry.
    seal.write_bytes((runtime.digest_bytes(b"{}\n") + "\n").encode())
    changed = {"next_action": {"kind": "reconcile-transition", "operation": "resume-after-external-metadata", "automatic_retry": False}}
    runtime._write_json_operation_result(args, path, changed)
    assert runtime._read_workspace_observation(path, require_seal=True) == changed
    published = path.read_bytes(), seal.read_bytes()
    with pytest.raises(ValueError, match="non-identical"):
        runtime._write_json_operation_result(args, path, {})
    assert (path.read_bytes(), seal.read_bytes()) == published
    invalid = tmp_path / "incomplete.json"
    runtime._write_json_operation_result(args, invalid, {"next_action": {}})
    with pytest.raises(ValueError, match="invalid workspace recovery action"):
        runtime._read_workspace_observation(invalid)


def test_unreadable_log_cannot_be_reported_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "ci.log"
    absent = runtime.ArtifactIdentity(log.name, runtime.digest_bytes(b"absent"), "absent-v1", "log", "outside-repository")
    assert runtime._live_artifact_identity(absent, tmp_path) == (absent.digest, absent.digest_mode)
    original = Path.lstat

    def denied(path: Path) -> os.stat_result:
        if path == log:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(PermissionError):
        runtime._workspace_content_digest(log, log=True)
    assert runtime._live_artifact_identity(absent, tmp_path) is None


def test_legacy_link_archives_exact_spelling_only_for_revalidation(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    link = repository / "log"
    link.symlink_to("./ci.log")
    # Historic non-log snapshots discarded "./". Keep the old artifact independent
    # of how the current workspace implementation records the link.
    digest = runtime.digest_bytes(b"symlink:ci.log")
    artifact = runtime.ArtifactIdentity(link.name, digest, "symlink-target-v1", "log", "ignored")
    with pytest.raises(ValueError, match="log changed before archival"):
        runtime._archive_validation_log(tmp_path / "proof", repository, artifact, ("validator", "current"))
    archive = runtime._archive_validation_log(tmp_path / "proof", repository, artifact, ("validator", "old"), allow_legacy=True)
    assert archive["original_content"] == "unproven"
    assert archive["original_digest"] == digest
    assert archive["observed_digest"] == runtime.digest_bytes(b"symlink:./ci.log")
    assert Path(archive["path"]).read_bytes() == b"./ci.log"


@pytest.mark.parametrize("name", ["build", "logs"])
def test_directory_log_binds_bytes_under_pruned_subtrees(tmp_path: Path, name: str) -> None:
    repository = tmp_path / "repo"
    directory = repository / name
    log = directory / "target" / "nested" / "ci.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"before")
    (log.parent / "linked").symlink_to("./ci.log")
    exists, digest, mode = runtime._workspace_content_digest(directory, log=True)
    assert exists
    assert mode == "recursive-content-sha256-v2"
    _, old_digest, old_mode = runtime._workspace_content_digest(directory)
    legacy = runtime.ArtifactIdentity(name, old_digest, old_mode, "log", "ignored")
    migrated = runtime._archive_validation_log(tmp_path / "proof", repository, legacy, ("validator", "legacy"), allow_legacy=True)
    assert (migrated["original_digest"], migrated["original_digest_mode"]) == (old_digest, old_mode)
    assert migrated["original_content"] == "unproven"
    with Path(migrated["path"]).open("rb") as stream:
        assert runtime._archived_directory_identity(stream) == digest
    artifact = runtime.ArtifactIdentity(name, digest, mode, "log", "ignored")
    log.write_bytes(b"after!")
    assert runtime._workspace_content_digest(directory, log=True)[1] != digest
    with pytest.raises(ValueError, match="log changed before archival"):
        runtime._archive_validation_log(tmp_path / "proof", repository, artifact, ("validator", "attempt"))
    log.write_bytes(b"before")
    archive = runtime._archive_validation_log(tmp_path / "proof", repository, artifact, ("validator", "attempt"))
    with Path(archive["path"]).open("rb") as stream:
        assert runtime._archived_directory_identity(stream) == digest


def test_log_snapshot_rejects_unarchivable_special_files(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Requires POSIX filesystem named pipes")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    for path in (pipe, tmp_path):
        with pytest.raises(ValueError, match=r"unsupported special file.*pipe"):
            runtime._workspace_content_digest(path, log=True)
        artifact = runtime.ArtifactIdentity(str(path), runtime.digest_bytes(b"original"), "content-sha256-v1", "log", "outside-repository")
        assert runtime._live_artifact_identity(artifact, tmp_path) is None


def test_timing_duration_comparison_preserves_all_significant_digits() -> None:
    assert _seconds("1000ms") == _seconds("1.0s") == _seconds(1)
    assert _seconds("1.00000000000000000000000000001s") != _seconds(1)
    assert _seconds("60m") == _seconds("1h") == _seconds(3600)
    with pytest.raises(ValueError, match="unsupported elapsed duration"):
        _seconds("1e-999999999999999999999999999999s")


def _prepare_timing(entry: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    """Run timing preparation with the fixture shell policy and load its manifest."""
    policy = tmp_path / "shell.json"
    policy.write_text(json.dumps({"shell_argv": ["/bin/sh", "-c"]}))
    assert runtime.main(["prepare-validation-timing", "--input", entry["worker_payload_contract_path"], "--shell-policy", str(policy)]) == 0
    return json.loads(Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"]).read_bytes())


def test_starter_validator_is_held_until_exact_timing_launch_exists(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, choices = _fixture(tmp_path)
    status, bundle_path = _invoke(tmp_path, capture, choices)
    assert status == 0
    bootstrap = json.loads(capsys.readouterr().out)
    assert runtime.main(bootstrap["next_command"][2:]) == 0
    receipt = json.loads(capsys.readouterr().out)
    dispatch_set = json.loads(Path(receipt["output"]["path"]).read_bytes())
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"]["mode"] == "validation")
    bundle = json.loads(bundle_path.read_bytes())
    lifecycle = {**bundle["lifecycle_input"], "current_source_state": bundle["lifecycle_input"]["source_state"]}
    initial = runtime.next_ready_nodes(lifecycle, journal_events=(), dispatch_set=dispatch_set)
    assert entry["node_id"] not in initial["ready_node_ids"]
    assert next(item for item in initial["waiting"] if item["node_id"] == entry["node_id"])["timing_prerequisite"]["prepare_command"]
    manifest = _prepare_timing(entry, tmp_path)
    assert timing_blocker(entry["dispatch"]) is None
    launch = manifest["launches"][0]
    raw = json.loads(Path(launch["launch"]["path"]).read_bytes())
    assert raw["argv"] == ["/bin/sh", "-c", entry["dispatch"]["validation_unit"]["commands"][0]]
    ready = runtime.next_ready_nodes(lifecycle, journal_events=(), dispatch_set=dispatch_set)
    assert entry["node_id"] in ready["ready_node_ids"]
    result = subprocess.run(  # noqa: S603 - explicit shell launches the isolated stand-in only.
        launch["execute_command"], env={**os.environ, "PATH": str(tmp_path / "host") + os.pathsep + os.defpath}, check=False
    )
    assert result.returncode == 7
    finished = json.loads(Path(launch["receipt_path"]).read_text().splitlines()[-1])
    assert finished["elapsed_seconds"] >= 0
    assert finished["exit_code"] == 7
    blocker = timing_blocker(entry["dispatch"])
    assert blocker is not None
    assert "already exists" in blocker["reason"]
    assert entry["node_id"] not in runtime.next_ready_nodes(lifecycle, journal_events=(), dispatch_set=dispatch_set)["ready_node_ids"]


@pytest.mark.parametrize("flags", [["-n", "-c"], ["-nc"], ["-c", "true"], ["-c", "--", "true"], ["-s"], ["--help", "-c"], []])
def test_timing_rejects_nonexecuting_options_at_preparation_and_replay(tmp_path: Path, flags: list[str]) -> None:
    _, entries = _worker_input_fixture(tmp_path)
    dispatch = next(entry["dispatch"] for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "validation")
    unit = dispatch["validation_unit"]
    unit["commands"] = ["false"]
    policy = {"shell_argv": ["/bin/sh", *flags]}
    with pytest.raises(ValueError, match="command mode"):
        timing_documents(dispatch, policy)
    _, manifest = timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    with pytest.raises(ValueError, match="command mode"):
        verify_saved_execution({"manifest": {**manifest, "policy": policy}, "receipts": []}, unit, [])


def test_command_mode_runs_the_exact_program_and_reports_failure(tmp_path: Path) -> None:
    dispatch = {
        "mode": "validation",
        "node_id": "exact",
        "source_state": ["scope", "worktree", "repository"],
        "skill_path": str(SKILL_ROOT / "review-validator/SKILL.md"),
        "timing_prerequisite": {"manifest_path": str(tmp_path / "exact.json")},
        "validation_unit": {"commands": ["printf observed", "false"], "working_directories": [str(tmp_path)] * 2, "dependency_policy": "stop-on-failure"},
    }
    writes, manifest = timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    for path, raw in writes.items():
        path.write_bytes(raw)
    for launch, expected in zip(manifest["launches"], (0, 1), strict=True):
        attempt = subprocess.run(launch["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - fixture launch.
        assert attempt.returncode == expected
        if expected == 0:
            assert attempt.stdout == b"observed"
        assert json.loads(Path(launch["receipt_path"]).read_bytes().splitlines()[-1])["exit_code"] == expected


def test_timing_requires_shell_execute_permission_at_preparation_and_dispatch(tmp_path: Path) -> None:
    _, entries = _worker_input_fixture(tmp_path)
    dispatch = next(entry["dispatch"] for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "validation")
    shell = tmp_path / "validator-shell"
    install_tool(shell)
    shell.chmod(0o600)
    policy = {"shell_argv": [str(shell), "-c"]}
    with pytest.raises(ValueError, match="executable"):
        timing_documents(dispatch, policy)

    shell.chmod(0o700)
    writes, manifest = timing_documents(dispatch, policy)
    for path, content in writes.items():
        path.write_bytes(content)
    assert timing_blocker(dispatch) is None

    shell.chmod(0o600)
    blocker = timing_blocker(dispatch)
    assert blocker is not None
    assert "executable" in blocker["reason"]
    assert all(not Path(launch["receipt_path"]).exists() for launch in manifest["launches"])


def _two_launch_fixture(tmp_path: Path, policy: str = "stop-on-failure", second_exit: int = 0) -> tuple[dict[str, Any], Path, dict[str, Any], dict[str, Any]]:
    dispatch = {
        "mode": "validation",
        "node_id": "blocked",
        "source_state": ["scope", "worktree", "repository"],
        "skill_path": str(SKILL_ROOT / "review-validator/SKILL.md"),
        "timing_prerequisite": {"manifest_path": str(tmp_path / "timing.json")},
        "validation_unit": {"commands": ["printf first", f"exit {second_exit}"], "working_directories": [str(tmp_path)] * 2, "dependency_policy": policy},
    }
    shell = tmp_path / "approved-shell"
    shell.symlink_to("/bin/sh")
    writes, manifest = timing_documents(dispatch, {"shell_argv": [str(shell), "-c"]})
    for path, raw in writes.items():
        path.write_bytes(raw)
    first, second = manifest["launches"]
    return dispatch, shell, first, second


@pytest.mark.parametrize(("policy", "exit_code"), [("stop-on-failure", 0), ("continue-independent", 0), ("continue-independent", 1)])
def test_launch_failure_allows_only_independent_work_to_continue(tmp_path: Path, policy: str, exit_code: int) -> None:
    dispatch, shell, first, second = _two_launch_fixture(tmp_path, policy, exit_code)
    shell.unlink()
    attempt = subprocess.run(first["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - fixture launch.
    assert attempt.returncode == 2
    shell.symlink_to("/bin/sh")
    measured = subprocess.run(second["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - fixture launch.
    assert measured.returncode == exit_code
    elapsed = json.loads(Path(second["receipt_path"]).read_bytes().splitlines()[-1])["elapsed_seconds"]
    rows = [
        {"command": first["command"], "working_directory": str(tmp_path), "result": "blocked", "exit_code": None, "elapsed": None},
        {
            "command": second["command"],
            "working_directory": str(tmp_path),
            "result": "failed" if exit_code else "passed",
            "exit_code": exit_code,
            "elapsed": elapsed,
        },
    ]
    if policy == "stop-on-failure":
        with pytest.raises(ValueError, match="earlier launch failure"):
            completed_timing(dispatch, rows, blocked=True)
        return
    with pytest.raises(ValueError, match="dispatch order"):
        completed_timing(dispatch, rows[1:], blocked=True)
    timing = completed_timing(dispatch, rows, blocked=exit_code == 0)
    assert [item["path"] for item in timing["receipts"]] == [first["receipt_path"], second["receipt_path"]]
    assert "launch_blocked" not in timing
    if exit_code:
        Path(first["receipt_path"]).unlink()
        with pytest.raises(ValueError, match="missing timing receipt"):
            completed_timing(dispatch, rows)


@pytest.mark.parametrize("result", ["failed", "blocked"])
def test_stop_on_failure_rejects_a_later_launch_attempt(tmp_path: Path, result: str) -> None:
    dispatch, _, first, second = _two_launch_fixture(tmp_path)
    rows = [
        {"command": first["command"], "working_directory": str(tmp_path), "result": result, "exit_code": 1, "elapsed": "1s"},
        {"command": second["command"], "working_directory": str(tmp_path), "result": "not-run", "exit_code": None, "elapsed": None},
    ]
    _fixture_receipts({"dispatch": dispatch}, {"executions": rows})
    with pytest.raises(ValueError, match="unsuccessful command"):
        completed_timing(dispatch, rows, blocked=True)
    Path(second["receipt_path"]).unlink()
    assert [item["path"] for item in completed_timing(dispatch, rows, blocked=True)["receipts"]] == [first["receipt_path"]]


def test_timing_preserves_exact_receipt_seconds(tmp_path: Path) -> None:
    dispatch, shell, first, _ = _two_launch_fixture(tmp_path)
    row = {"command": first["command"], "working_directory": str(tmp_path), "result": "passed", "exit_code": 0, "elapsed": "1000ms"}
    receipt = Path(first["receipt_path"])

    def record(seconds: str) -> None:
        started = {
            "schema_version": 1,
            "event": "attempt-started",
            "write_paths": {},
            "argv": [str(shell), "-c", row["command"]],
            "working_directory": str(tmp_path),
        }
        finished = '{"event":"finished","command_started":true,"status":"completed","exit_code":0,"elapsed_seconds":' + seconds + "}"
        receipt.write_text(f"{json.dumps(started)}\n{finished}\n", encoding="utf-8")

    record("1.0")
    assert completed_timing(dispatch, [row], blocked=True)["receipts"][0]["path"] == str(receipt)
    record("1.00000000000000000000000000001")
    with pytest.raises(ValueError, match="differs from its execution"):
        completed_timing(dispatch, [row], blocked=True)


def test_replaced_launch_and_receipts_cannot_redefine_approved_shell(tmp_path: Path) -> None:
    dispatch, _, first, second = _two_launch_fixture(tmp_path)
    replacement, manifest = timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    for path in [Path(dispatch["timing_prerequisite"]["manifest_path"]), *(Path(item["launch"]["path"]) for item in manifest["launches"])]:
        path.write_bytes(replacement[path])
    blocker = timing_blocker(dispatch)
    assert blocker is not None
    assert "differs from its bound validator" in blocker["reason"]
    rows = [
        {"command": launch["command"], "working_directory": str(tmp_path), "result": "passed", "exit_code": 0, "elapsed": "1s"} for launch in (first, second)
    ]
    _fixture_receipts({"dispatch": dispatch}, {"executions": rows})
    with pytest.raises(ValueError, match="differs from its dispatch"):
        completed_timing(dispatch, rows)


def test_blocked_prefix_cannot_hide_started_commands(tmp_path: Path) -> None:
    dispatch, shell, first, second = _two_launch_fixture(tmp_path)
    with pytest.raises(ValueError, match="every execution"):
        completed_timing(dispatch, [])
    subprocess.run(first["execute_command"], check=True, capture_output=True, timeout=60)  # noqa: S603 - fixture launch.
    with pytest.raises(ValueError, match="cannot discard a recorded validation attempt"):
        completed_timing(dispatch, [], blocked=True)
    first_receipt = Path(first["receipt_path"])
    elapsed = json.loads(first_receipt.read_bytes().splitlines()[-1])["elapsed_seconds"]
    execution = {"command": first["command"], "working_directory": first["working_directory"], "result": "passed", "exit_code": 0, "elapsed": elapsed}
    with pytest.raises(ValueError, match="cannot discard a recorded validation attempt"):
        completed_timing(dispatch, [{**execution, "result": "blocked", "exit_code": None, "elapsed": None}], blocked=True)
    original = first_receipt.read_bytes()
    interrupted = original.replace(b'"completed"', b'"interrupted"')
    first_receipt.write_bytes(interrupted)
    with pytest.raises(ValueError, match="differs from its execution"):
        completed_timing(dispatch, [execution], blocked=True)
    timing = completed_timing(dispatch, [{**execution, "result": "blocked"}], blocked=True)
    assert timing["receipts"][0]["jsonl"].encode() == interrupted
    assert "launch_blocked" not in timing
    first_receipt.write_bytes(original)
    shell.unlink()
    attempt = subprocess.run(second["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - fixture launch.
    assert attempt.returncode == 2
    second_receipt = Path(second["receipt_path"])
    started, finished = map(json.loads, second_receipt.read_bytes().splitlines())
    for field in ("exit_code", "errno"):
        incomplete = {key: value for key, value in finished.items() if key != field}
        second_receipt.write_bytes((json.dumps(started) + "\n" + json.dumps(incomplete) + "\n").encode())
        with pytest.raises(ValueError, match="cannot discard"):
            completed_timing(dispatch, [execution], blocked=True)
    second_receipt.write_bytes((json.dumps(started) + "\n" + json.dumps({**finished, "errno": None}) + "\n").encode())
    assert len(completed_timing(dispatch, [execution], blocked=True)["receipts"]) == 2
    first_receipt.rename(tmp_path / "missing-first")
    with pytest.raises(ValueError, match="gap"):
        completed_timing(dispatch, [], blocked=True)


def test_timing_launches_preserve_command_directory_pairs(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    dispatch: dict[str, Any] = {
        "mode": "validation",
        "node_id": "validation-pairs",
        "source_state": ["scope", "worktree", "repository"],
        "skill_path": str(SKILL_ROOT / "review-validator/SKILL.md"),
        "timing_prerequisite": {"manifest_path": str(tmp_path / "timing.json")},
        "validation_unit": {"commands": ["printf first", "printf second"], "working_directories": [str(first), str(second)]},
    }
    writes, manifest = timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    launches = manifest["launches"]
    assert [(item["command"], item["working_directory"]) for item in launches] == [("printf first", str(first)), ("printf second", str(second))]
    assert [json.loads(writes[Path(item["launch"]["path"])]) for item in launches] == [
        {"schema_version": 1, "write_paths": {}, "argv": ["/bin/sh", "-c", "printf first"], "working_directory": str(first)},
        {"schema_version": 1, "write_paths": {}, "argv": ["/bin/sh", "-c", "printf second"], "working_directory": str(second)},
    ]
    for directories in ([str(first)], [str(first), str(second), str(first)]):
        dispatch["validation_unit"]["working_directories"] = directories
        with pytest.raises(ValueError, match="zip"):
            timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    assert sorted(path.name for path in tmp_path.iterdir()) == ["first", "second"]


@pytest.mark.parametrize("ledger", ["commands_executed", "files_inspected", "nearby_contract_owners"])
def test_fresh_audit_rejection_retains_attempt_and_only_replaces_failed_node(tmp_path: Path, ledger: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    other = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "validation")
    view = json.loads(Path(audit["worker_execution_path"]).read_bytes())
    assert "validator/CI evidence" in view["instructions"]
    assert "Fresh audit isolation" in audit["worker_prompt"]
    originals = {entry["worker_input_path"]: Path(entry["worker_input_path"]).read_bytes() for entry in entries["dispatches"]}
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    payload = _compact_audit_payload(audit)
    payload[ledger] = [*payload[ledger], shlex.join(["cat", other["metadata_path"]]) if ledger == "commands_executed" else other["metadata_path"]]
    content = json.dumps(payload).encode()
    for _retry in range(2):
        with pytest.raises(IsolationPublicationError) as failure:
            runtime.publish_worker_payload_bytes(contract, content)
        receipt = failure.value.receipt
        assert receipt["replacement_allowed"]
        assert receipt["node_id"] == audit["node_id"]
        assert Path(receipt["rejected_payload"]["path"]).read_bytes() == content
        assert not Path(audit["worker_payload_path"]).exists()
    clean = json.dumps(_compact_audit_payload(audit)).encode()
    assert runtime.publish_worker_payload_bytes(contract, clean)["status"] == "published"
    assert all(Path(path).read_bytes() == content for path, content in originals.items())
    assert not Path(other["worker_payload_path"]).exists()


def test_second_isolation_failure_exhausts_only_this_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    other = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "validation")
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    clean = json.dumps(_compact_audit_payload(audit)).encode()
    approval = runtime.review_worker_payload_write(contract, clean)["approval_identity"]

    def reject(field: str) -> bool:
        with pytest.raises(IsolationPublicationError) as failure:
            runtime.publish_worker_payload_bytes(contract, json.dumps(_compact_audit_payload(audit, commands=(shlex.join(["cat", other[field]]),))).encode())
        allowed = failure.value.receipt["replacement_allowed"]
        assert isinstance(allowed, bool)
        return allowed

    assert reject("metadata_path")
    lock = runtime._submission_lock

    def exhaust_before_lock(path: Path) -> Any:
        monkeypatch.setattr(runtime, "_submission_lock", lock)
        assert not reject("worker_execution_path")
        return lock(path)

    monkeypatch.setattr(runtime, "_submission_lock", exhaust_before_lock)
    with pytest.raises(ValueError, match="replacement exhausted"):
        runtime.publish_worker_payload_bytes(contract, clean)
    with pytest.raises(ValueError, match="replacement exhausted"):
        runtime.persist_worker_payload_bytes(contract, clean, approval_identity=approval)
    # Replaying the first rejected bytes is idempotent and does not restore budget.
    with pytest.raises(IsolationPublicationError) as failure:
        runtime.publish_worker_payload_bytes(
            contract, json.dumps(_compact_audit_payload(audit, commands=(shlex.join(["cat", other["metadata_path"]]),))).encode()
        )
    assert not failure.value.receipt["replacement_allowed"]
    assert len(failure.value.receipt["rejected_attempts"]) == 2


@pytest.mark.parametrize(
    "selector", ["absolute-glob", "relative-glob", "directory", "sealed-payload", "timing-receipt", "coverage-proof", "chdir-glob", "pattern-file"]
)
def test_isolation_rejects_selectors_that_read_other_workers(tmp_path: Path, selector: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    directory = Path(audit["worker_input_path"]).parent
    other = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "validation")
    selected = {
        "absolute-glob": f"{directory}/*.execution.json",
        "relative-glob": os.path.relpath(directory, audit["dispatch"]["repository_root"]) + "/*.execution.json",
        "directory": str(directory),
        "sealed-payload": f"{directory}/{other['node_id']}.worker-payload.digest.sealed.json",
        "timing-receipt": f"{directory}/{other['node_id']}.timing-0.receipt.jsonl",
        "coverage-proof": f"{directory}/{other['node_id']}.coverage-proof.json",
        "chdir-glob": str(directory),
        "pattern-file": os.path.relpath(other["metadata_path"], audit["dispatch"]["repository_root"]),
    }[selector]
    command = f"cat {selected}" if selector != "directory" else f"rg -n . {selected}"
    if selector == "chdir-glob":
        command = f"cd {selected} && cat ./*.execution.json"
    elif selector == "pattern-file":
        command = f"rg -f {selected} source.py"
    payload = _compact_audit_payload(audit, commands=(command,))
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    with pytest.raises(IsolationPublicationError, match="another node"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    state = audit["dispatch"]["source_state"]
    with pytest.raises(ValueError, match="another node"):
        runtime.compile_review({"dispatch": {**audit["dispatch"], "before_state": state, "after_state": state}, "payload": payload})


def _runner_project(tmp_path: Path) -> Path:
    """Create a runner checkout with a working-tree change for the initial handoff."""
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(SKILL_ROOT.parents[2] / name, project / name)
    (project / "AGENTS.md").write_text("Use uv run --locked for all Python commands.\n")
    (project / ".venv").symlink_to(SKILL_ROOT.parents[2] / ".venv", target_is_directory=True)
    git = shutil.which("git")
    assert git is not None
    _run_test_git(git, "-C", str(project), "init", "--quiet", "--object-format=sha1")
    _run_test_git(git, "-C", str(project), "config", "user.name", "Review Graph Test")
    _run_test_git(git, "-C", str(project), "config", "user.email", "review-graph@example.invalid")
    (project / ".gitignore").write_text(".venv/\n")
    (project / "source.txt").write_text("original\n")
    _run_test_git(git, "-C", str(project), "add", ".")
    _run_test_git(git, "-C", str(project), "-c", "maintenance.auto=false", "-c", "gc.auto=0", "commit", "--quiet", "-m", "fixture")
    (project / "source.txt").write_text("changed\n")
    return project


def _publish_with_usage_ledger(audit: dict[str, Any], project: Path, environment: dict[str, str], path: Path) -> None:
    command = audit["dispatch"]["worker_payload_persistence"]["publish_command"]
    publish = shlex.join(command) + " < " + shlex.quote(str(path))
    payload = {**_compact_audit_payload(audit), "publication_inputs": [{"operation": "publish", "path": str(path)}], "commands_executed": [publish]}
    path.write_bytes(json.dumps(payload).encode())
    result = subprocess.run(command, cwd=project, env=environment, input=path.read_bytes(), capture_output=True, check=True)  # noqa: S603
    assert (path.parent / "usage.jsonl").stat().st_size
    assert bind_runtime_reads(audit["dispatch"], payload).commands == (publish,)
    for changed in (
        publish.replace("usage.jsonl", "other.jsonl"),
        publish.replace("REVIEW_GRAPH_USAGE_LEDGER", "OTHER"),
        publish + " && true",
        publish + " < other",
        publish.replace("payload.json", "other.json"),
        publish + "\ntrue",
    ):
        modified = {**payload, "commands_executed": [changed]}
        path.write_bytes(json.dumps(modified).encode())
        assert not bind_runtime_reads(audit["dispatch"], modified).commands
    path.write_bytes(json.dumps(payload).encode())
    assert json.loads(result.stdout)["status"] == "published"


def test_frozen_uv_runner_supplies_writable_cache_for_capture_and_publication(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    project = _runner_project(tmp_path)
    cache = tmp_path / "approved-cache"
    cache.mkdir()
    context = capture_execution_context(
        {
            "argv": [uv, "run", "--locked", "--no-sync", "python"],
            "working_directory": str(project),
            "environment": {"UV_CACHE_DIR": str(cache), "REVIEW_GRAPH_USAGE_LEDGER": str(tmp_path / "usage.jsonl")},
            "identity_files": [str(project / "pyproject.toml"), str(project / "uv.lock")],
        },
        project,
    )
    reference = freeze_runtime(SKILL_ROOT, tmp_path / "runtime", repository=project, execution_context=context)
    frozen = Path(reference["path"]).parent / "skills/review-graph/scripts"
    # The inherited default is unusable; the retained argv must override it.
    unavailable_cache = tmp_path / "not-a-cache"
    unavailable_cache.write_text("not a writable cache directory")
    environment = {**os.environ, "UV_CACHE_DIR": str(unavailable_cache), "UV_OFFLINE": "1"}
    plan = plan_from_document(_sparse_plan_document(), repository_root=project)
    document = _worker_input_document(tmp_path / "frozen-proof", plan, repository=project)
    request, output = tmp_path / "request.json", tmp_path / "dispatches.json"
    request.write_text(json.dumps(document))
    subprocess.run(  # noqa: S603 - pinned runtime and explicit fixture runner.
        [*command_prefix(context), str(frozen / "review_graph_runtime.py"), "materialize-dispatches", "--input", str(request), "--output", str(output)],
        cwd=project,
        env=environment,
        check=True,
        capture_output=True,
    )
    audit = next(entry for entry in json.loads(output.read_bytes())["dispatches"] if entry["dispatch"]["mode"] == "audit")
    command = audit["dispatch"]["worker_payload_persistence"]["publish_command"]
    assert command[: len(command_prefix(context))] == command_prefix(context)
    assert audit["dispatch"]["execution_context"] == context
    path = tmp_path / "payload.json"
    _publish_with_usage_ledger(audit, project, environment, path)
    # Exercise the exact capture helper through the same wrapper; source is read only.
    captured = subprocess.run(  # noqa: S603 - capture reads only the fixture repository.
        [*command_prefix(context), str(frozen / "capture_scope.py"), "--repo", str(project), "--mode", "worktree", "--path", "source.txt"],
        cwd=project,
        env=environment,
        check=True,
        capture_output=True,
    )
    snapshot = json.loads(captured.stdout)
    assert Path(snapshot["repository_root"]).samefile(project)
    assert snapshot["captured_scope_paths"] == ["source.txt"]
    expected_blob = hashlib.sha1(b"blob 8\0changed\n", usedforsecurity=False).hexdigest()
    assert snapshot["repository_path_fingerprints"]["source.txt"] == f"git:sha1:100644:{expected_blob}"
    validator = next(entry for entry in json.loads(output.read_bytes())["dispatches"] if entry["dispatch"]["mode"] == "validation")
    policy = Path(validator["dispatch"]["timing_prerequisite"]["prepare_command"][-1])
    policy.write_text(json.dumps({"shell_argv": ["/bin/sh", "-c"]}))
    prepared = subprocess.run(  # noqa: S603 - generated preparation command never executes validator commands.
        validator["dispatch"]["timing_prerequisite"]["prepare_command"], cwd=project, env=environment, check=True, capture_output=True
    )
    launch = json.loads(prepared.stdout)["launches"][0]
    assert "review_graph_session.py" in shlex.join(launch["execute_command"])
    (project / "uv.lock").write_text("changed lock identity\n")
    with pytest.raises(ValueError, match="prerequisite identity changed"):
        verify_snapshot(reference)
    attempted = subprocess.run(launch["execute_command"], cwd=project, env=environment, check=False, capture_output=True)  # noqa: S603
    assert attempted.returncode == 2
    assert b"prerequisite identity changed" in attempted.stderr
    assert not Path(launch["receipt_path"]).exists()


def test_captured_runner_owns_its_arguments_environment_and_file_selection(tmp_path: Path) -> None:
    prerequisite = tmp_path / "runner input"
    prerequisite.write_bytes(b"original")
    argv = [sys.executable]
    environment: dict[str, str] = {}
    files = [str(prerequisite)]
    context = capture_execution_context({"argv": argv, "working_directory": str(tmp_path), "environment": environment, "identity_files": files}, tmp_path)
    argv.append("-B")
    environment["RUNNER_SETTING"] = "changed"
    files.clear()
    assert command_prefix(context) == [sys.executable]
    assert context["identity_files"] == [str(prerequisite)]
    prerequisite.write_bytes(b"changed")
    with pytest.raises(ValueError, match="prerequisite identity changed"):
        command_prefix(context)


def test_runner_rejects_interpreter_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout='{"path":"different"}'))
    with pytest.raises(ValueError, match="different interpreter"):
        capture_execution_context({"argv": [sys.executable], "working_directory": str(tmp_path), "environment": {}, "identity_files": []}, tmp_path)


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--locked", "python"],
        ["run", "--locked", "python", "--no-sync"],
        ["run", "--locked", "--", "--no-sync", "python"],
        ["run", "--no-sync", "wrapper", "--locked"],
    ],
)
def test_uv_runner_rejects_sync_before_executing_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    for name in ("pyproject.toml", "uv.lock"):
        (tmp_path / name).write_text("fixture\n")

    def unexpected_probe(*_args: object, **_kwargs: object) -> None:
        pytest.fail("synchronizing runner reached the interpreter probe")

    monkeypatch.setattr(subprocess, "run", unexpected_probe)
    with pytest.raises(ValueError, match="requires run --locked" if "wrapper" in arguments else "requires --no-sync"):
        capture_execution_context(
            {
                "argv": [uv, *arguments],
                "working_directory": str(tmp_path),
                "environment": {},
                "identity_files": [str(tmp_path / name) for name in ("pyproject.toml", "uv.lock")],
            },
            tmp_path,
        )


@pytest.mark.parametrize("environment", [{"-REVIEW_PROBE": "value"}, {"A=B": "value"}, {"": "value"}, {"REVIEW_PROBE": "bad\0value"}])
def test_runner_rejects_unrepresentable_environment_before_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]) -> None:
    def unexpected_probe(*_args: object, **_kwargs: object) -> None:
        pytest.fail("invalid environment reached the interpreter probe")

    monkeypatch.setattr(subprocess, "run", unexpected_probe)
    with pytest.raises(ValueError, match="portable variable names"):
        capture_execution_context({"argv": [sys.executable], "working_directory": str(tmp_path), "environment": environment, "identity_files": []}, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "cat agents/.agents/skills/review-graph/references/schemas/*.json",
        "rg --files agents/.agents/skills/review-graph/references/schemas -g '*.json'",
        "rg -n '/' source.py",
        "rg -F '*' source.py",
        "rg -e '/' -g '*.py' source.py",
        "python - <<'CODE'\nprint(2 * 3)\nCODE",
        "python - <<'CODE'\nprint(6 / 2)\nCODE",
        "python -c 'print(2 * 3)'",
    ],
)
def test_source_patterns_and_program_text_do_not_consume_isolation_replacements(tmp_path: Path, command: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(_compact_audit_payload(audit, commands=(command,))).encode()
    assert runtime.publish_worker_payload_bytes(contract, content)["status"] == "published"
    assert Path(audit["worker_payload_path"]).read_bytes() == content
    assert not list(Path(audit["worker_payload_path"]).parent.glob("*.isolation-rejected.*.json"))


@pytest.mark.parametrize("alias", ["none", "hardlink", "symlink", "venv", "fresh", "archived"])
def test_timed_validator_writes_only_declared_outputs(tmp_path: Path, alias: str) -> None:
    """Exercise computed destinations, including an alias added after approval."""
    retained = tmp_path / "retained"
    retained.write_bytes(b"original")
    outputs = tmp_path / "outputs"
    if alias != "fresh":
        outputs.mkdir()
    if alias == "venv":
        (outputs / "bin").mkdir()
        (outputs / "bin" / "python").symlink_to(sys.executable)
        (outputs / "lib").mkdir()
        (outputs / "lib64").symlink_to("lib")
    product = tmp_path / "coverage" / "reports" / "current.xml"
    previous = tmp_path / "coverage" / "retained.xml"
    previous.parent.mkdir()
    previous.write_bytes(b"history")
    # The fixture reads its destination at runtime, outside the command text.
    program = tmp_path / "validator.py"
    shutil.copyfile(Path(__file__).with_name("confined_fixture.py"), program)
    command = shlex.join([sys.executable, str(program)])
    dispatch = {
        "mode": "validation",
        "node_id": "guarded",
        "repository_root": str(tmp_path),
        "source_state": ["scope", "worktree", "repository"],
        "skill_path": str(SKILL_ROOT / "review-validator/SKILL.md"),
        "timing_prerequisite": {
            "manifest_path": str(tmp_path / "timing.json"),
            "write_paths": {str(outputs): "directory", str(tmp_path / "ci.log"): "log", str(product): "file"},
        },
        "validation_unit": {
            "commands": [command],
            "working_directories": [str(tmp_path)],
            "requires_isolation": False,
            "isolation_root": None,
            "expected_workspace_effects": ["outputs"],
            "allowed_artifacts": [
                {"path": "ci.log", "kind": "log"},
                *([] if alias == "archived" else [{"path": "outputs", "kind": "cache"}]),
                {"path": "coverage/reports/current.xml", "kind": "coverage-product"},
            ],
        },
    }
    writes, manifest = timing_documents(dispatch, {"shell_argv": ["/bin/sh", "-c"]})
    for path, data in writes.items():
        path.write_bytes(data)
    if alias == "hardlink":
        (outputs / "report").hardlink_to(retained)
    if alias == "symlink":
        (outputs / "report").symlink_to(retained)
    (launch,) = manifest["launches"]
    result = subprocess.run(launch["execute_command"], check=False, capture_output=True, timeout=60)  # noqa: S603 - isolated fixture.
    receipt = Path(launch["receipt_path"])
    started, finished = map(json.loads, receipt.read_bytes().splitlines())
    assert retained.read_bytes() == b"original"
    assert previous.read_bytes() == b"history"
    assert started["write_paths"] == {str(outputs): "directory", str(tmp_path / "ci.log"): "log", str(product): "file"}
    if alias in {"hardlink", "symlink"}:
        assert result.returncode == 2
        assert finished["command_started"] is False
        return
    assert result.returncode == 0, result.stderr
    assert (outputs / "report").read_bytes() == b"result"
    assert product.read_bytes() == b"report"
    scratch = Path((tmp_path / "ci.log").read_text())
    assert scratch.name.startswith("validator-")
    assert not scratch.exists()
    if alias == "archived":
        outputs.rename(tmp_path / "archive")
    row = {"command": command, "working_directory": str(tmp_path), "result": "passed", "exit_code": 0, "elapsed": finished["elapsed_seconds"]}
    assert completed_timing(dispatch, [row])["receipts"][0]["path"] == str(receipt)
    started["write_paths"] = {str(tmp_path): "directory"}
    receipt.write_text(json.dumps(started) + "\n" + json.dumps(finished) + "\n")
    with pytest.raises(ValueError, match="differs from its launch"):
        completed_timing(dispatch, [row])


@pytest.mark.parametrize("alias", [False, True])
def test_log_destination_is_bound_before_timing_preparation(tmp_path: Path, *, alias: bool) -> None:
    log = tmp_path / "latest.log"
    if alias:
        log.symlink_to("ci.log")
    document = _sparse_plan_document()
    document["validation_requirements"][0].update(
        requires_isolation=True,
        isolation_root=str(tmp_path),
        working_directories=[str(tmp_path)],
        allowed_artifacts=[{"path": str(log), "kind": "log", "repository_status": "outside-repository"}],
    )
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    if alias:
        log.unlink()
        log.symlink_to("different.log")
        with pytest.raises(ValueError, match="bound log target"):
            runtime.materialize_dispatches(_worker_input_document(tmp_path / "unbound", plan))
        log.unlink()
        log.symlink_to("ci.log")
    entries = runtime.materialize_dispatches(_worker_input_document(tmp_path / "proof", plan))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "validation")
    dispatch = entry["dispatch"]
    policy = {"shell_argv": ["/bin/sh", "-c"]}
    writes, manifest = timing_documents(dispatch, policy)
    (launch,) = manifest["launches"]
    assert json.loads(writes[Path(launch["launch"]["path"])])["write_paths"] == {str(log.resolve()): "log"}
    retained = Path(entry["worker_payload_contract_path"])
    before = retained.read_bytes()
    log.unlink(missing_ok=True)
    log.symlink_to(retained)
    audit = next(item["dispatch"] for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    planned = runtime._dispatched_planned_validations(audit)["baseline-validation"]
    assert planned.outputs == (tmp_path / ("ci.log" if alias else "latest.log"),)
    with pytest.raises(ValueError, match="write paths"):
        timing_documents(dispatch, policy)
    assert retained.read_bytes() == before
    assert not Path(dispatch["timing_prerequisite"]["manifest_path"]).exists()


@pytest.mark.parametrize(
    "destination",
    [
        "validation-001.before.capture.json",
        "validation-001.after.capture.receipt.json",
        "validation-001.after.workspace.json",
        "validation-001.before.workspace.json.sha256",
        "validation-log-history/future.log",
        ".audit-001.stdin.lock",
        "write-review." + "a" * 64 + ".json",
        "audit-001.worker-payload." + "a" * 64 + ".sealed.json",
        "synthesis-publication-plan.json",
        "../result.launch.json",
    ],
)
def test_materialization_reserves_future_evidence_before_granting_outputs(tmp_path: Path, destination: str) -> None:
    store = tmp_path / "proof"
    document = _sparse_plan_document()
    document["validation_requirements"][0].update(
        requires_isolation=True,
        isolation_root=str(tmp_path),
        working_directories=[str(tmp_path)],
        allowed_artifacts=[{"path": str((store / destination).resolve()), "kind": "log", "repository_status": "outside-repository"}],
    )
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    with pytest.raises(ValueError, match="overwrite retained review evidence"):
        runtime.materialize_dispatches(_worker_input_document(store, plan), operation_output_path=tmp_path / "result.json")
    assert not store.exists()
