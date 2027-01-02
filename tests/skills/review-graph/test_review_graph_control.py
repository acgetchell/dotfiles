"""Shared control authority survives stale copies, racing publication, and extensions."""

import json
import sys
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
import review_graph_control as control
import review_graph_files as graph_files
import review_graph_runtime as runtime
import review_graph_usage as usage
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_control import control_marker_paths, issue_run_control, verify_run_control
from review_graph_integrity import digest_bytes
from review_graph_lifecycle import ControlReference, lifecycle_from_document
from review_graph_plan import graph_plan_digest, plan_from_document, plan_graph, validation_requirements_from_document
from test_support_review_graph import _materialize
from test_support_review_graph_handoffs import _commit_fixture
from test_support_review_graph_lifecycle import (
    _baseline_mutation_fixture,
    _baseline_planning_inputs,
    _compile_repair_fixture_entry,
    _control_args,
    _control_cli,
    _control_fixture,
    _two_repairs,
)

if sys.platform != "win32":
    import fcntl


def test_windows_rejects_locking_before_creating_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(graph_files, "sys", SimpleNamespace(platform="win32"))
    with (
        pytest.raises(graph_files.UnsupportedCoordinatorHostError, match="requires macOS or Linux"),
        runtime.exclusive_regular_lock(tmp_path / "admission.lock"),
    ):
        pytest.fail("entered a protected section on an unsupported host")
    ledger = tmp_path / "usage.jsonl"
    assert usage.main(["start", "--ledger", str(ledger), "--stage", "audit", "--provider", "local", "--scope-digest", "test"]) == 2
    assert "POSIX file locks" in capsys.readouterr().err
    assert (
        runtime.main(
            ["journal-append", "--input", str(tmp_path / "plan.json"), "--journal", str(tmp_path / "journal"), "--node-id", "audit", "--status", "in-flight"]
        )
        == 2
    )
    assert "POSIX file locks" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_shared_file_lock_allows_readers_and_excludes_writers_until_close(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("requires POSIX flock")
    path = tmp_path / "ledger"
    path.touch()
    with path.open("rb") as other:
        with graph_files.locked_file(path.open, shared=True):
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(other, fcntl.LOCK_UN)
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_control_replay_survives_first_publishers_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("requires POSIX flock")
    repository = tmp_path / "repository"
    repository.mkdir()
    issue = partial(issue_run_control, {"review_lifecycle": {}}, repository=repository, root=tmp_path / "control")
    syncing, waiting = Event(), Event()
    sync, flock = control.fsync_directory, fcntl.flock

    def fail_first_sync(path: Path) -> None:
        if not syncing.is_set():
            syncing.set()
            assert waiting.wait(5)
            msg = "first sync failed"
            raise OSError(msg)
        sync(path)

    def observe_contention(fd: int, operation: int) -> None:
        if syncing.is_set() and not waiting.is_set():
            with pytest.raises(BlockingIOError):
                flock(fd, operation | fcntl.LOCK_NB)
            waiting.set()
        flock(fd, operation)

    monkeypatch.setattr(control, "fsync_directory", fail_first_sync)
    monkeypatch.setattr(fcntl, "flock", observe_contention)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(issue)
        assert syncing.wait(5)
        replay = pool.submit(issue)
        with pytest.raises(OSError, match="first sync failed"):
            first.result(timeout=10)
        binding = replay.result(timeout=10)
    assert verify_run_control(binding)["ordinal"] == 0
    assert issue() == binding


def test_accounting_respects_bound_checkout_before_appending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git, repository, _template, _capture, plan = _baseline_mutation_fixture(tmp_path)
    nested = repository / "subdir"
    nested.mkdir()
    monkeypatch.chdir(nested)
    ledger = repository / "usage.jsonl"
    alias = tmp_path / "checkout-link"
    alias.symlink_to(repository, target_is_directory=True)
    monkeypatch.setenv("REVIEW_GRAPH_USAGE_LEDGER", str(alias / ledger.name))
    monkeypatch.setenv("REVIEW_GRAPH_REPOSITORY_ROOT", str(tmp_path / "unrelated"))
    source = tmp_path / "input.json"
    source.write_text(json.dumps({"plan": asdict(plan), "source_state": ["scope", "worktree", "repository"]}), encoding="utf-8")
    journal = tmp_path / "journal.jsonl"

    assert runtime.main(["journal-append", "--input", str(source), "--journal", str(journal), "--node-id", "audit-001", "--status", "in-flight"]) == 2
    assert "usage ledger must be outside the reviewed repository" in capsys.readouterr().err
    assert not ledger.exists()
    assert not journal.exists()


def _ready(result: dict[str, Any]) -> dict[str, Any]:
    """Replay the journal against the current source state to find runnable dispatches."""
    lifecycle = result["lifecycle_input"]
    plan = runtime._graph_plan(lifecycle["plan"])
    events, _state, _head = runtime.read_execution_journal(Path(result["journal_path"]), plan=plan, source_state=tuple(lifecycle["source_state"]))
    return runtime.next_ready_nodes(
        {**lifecycle, "current_source_state": result.get("current_source_state", lifecycle["source_state"])},
        journal_events=events,
        dispatch_set=result["dispatch_set"],
    )


@pytest.mark.parametrize(
    ("fields", "diagnostic"), [({"schema_version": True}, "versioned object"), ({"ordinal": 2}, "requires a parent"), ({"parent": {}}, "requires a parent")]
)
def test_restored_control_rejects_invalid_version_or_parent(tmp_path: Path, fields: dict[str, Any], diagnostic: str) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    binding = issue_run_control({"review_lifecycle": {}}, repository=repository, root=tmp_path / "control")
    path = Path(binding.generation.path).with_name("invalid.json")
    content = json.dumps({**json.loads(Path(binding.generation.path).read_bytes()), **fields}).encode()
    path.write_bytes(content)
    with pytest.raises(ValueError, match=diagnostic):
        verify_run_control(replace(binding, generation=ControlReference(str(path), digest_bytes(content))))


@pytest.mark.parametrize("alias", [False, True], ids=["same-path", "hard-link"])
def test_journal_lock_must_be_distinct_from_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: bool) -> None:
    if sys.platform == "win32":
        pytest.skip("run admission requires POSIX file locks")
    document, args, _repository = _control_fixture(tmp_path)
    root = Path(document["plan"]["review_lifecycle"]["run_control"]["identity"]["path"]).parent
    launch = runtime.JournalEventRequest(json.loads(args.journal.read_bytes())["node_id"], "in-flight")
    journal = root / ("aliased" if alias else "admission")
    if alias:
        admission = root / "admission.lock"
        journal.with_suffix(".lock").hardlink_to(admission)
    # Use nonblocking acquisition so a regression fails immediately.
    flock = fcntl.flock
    monkeypatch.setattr(fcntl, "flock", lambda fd, mode: flock(fd, mode | fcntl.LOCK_NB if mode == fcntl.LOCK_EX else mode))
    with pytest.raises(ValueError, match="distinct from the run admission lock"):
        runtime.append_journal_event(journal, document, launch)
    assert not journal.exists()
    journal_alias = tmp_path / "journal-alias.jsonl"
    journal_alias.symlink_to(tmp_path / "separate.jsonl")
    assert runtime.append_journal_event(journal_alias, document, launch)["sequence"] == 1
    assert (tmp_path / "separate.jsonl.lock").is_file()
    assert not (tmp_path / "journal-alias.jsonl.lock").exists()


def test_original_copy_stays_stopped_without_a_journal_path(tmp_path: Path) -> None:
    request, args, repository = _control_fixture(tmp_path)
    original = {key: request[key] for key in ("plan", "source_state")}
    stopped = runtime.review_control(request, args)
    assert "journal_path" not in original
    assert runtime._review_stop_reason(original) == "user-stop: Stop now"
    store = tmp_path / "replayed-materialization"
    with pytest.raises(ValueError, match="review stopped"):
        runtime.materialize_dispatches(
            {
                **original,
                "artifact_store": str(store),
                "repository_root": str(repository),
                "authorization": "review-only",
                "state_verification_command": "capture_scope.py --mode baseline",
            }
        )
    assert not store.exists()
    assert _ready(stopped)["ready_node_ids"] == []


@pytest.mark.parametrize("operation", ["commit", "repair"])
def test_stop_racing_publication_blocks_the_returned_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    request: dict[str, Any]
    if operation == "commit":
        request, _entries, _sources = _commit_fixture(tmp_path)
        invoke = runtime.resume_after_authorized_commit
    else:
        git, repository, template, capture, plan = _baseline_mutation_fixture(tmp_path)
        lifecycle, _entries, dispatches = _materialize(tmp_path, capture, plan)
        (repository / "tool.py").write_text("value = 2\n")
        request = {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "planning_template": template,
            "changed_paths": ["tool.py"],
            "authorization_before": "review-and-fix",
            "authorization_after": "review-and-fix",
            "repair_epoch": 1,
            "artifact_store": str(tmp_path / "repair"),
            "state_verification_command": "capture_scope.py --mode baseline",
            "dispatches_path": str(dispatches),
            "journal_path": str(tmp_path / "original.jsonl"),
        }
        invoke = runtime.advance_after_mutation
    capture_path = tmp_path / "current.json"
    capture_path.write_text(json.dumps(request["new_capture"]))
    args = Namespace(
        journal=Path(request["journal_path"]), dispatches=Path(request["dispatches_path"]), current_capture=capture_path, output=tmp_path / "stop-result.json"
    )
    stop = {key: request[key] for key in ("plan", "source_state")}
    stop.update(action="stop", reason="Stop during publication", artifact_store=str(tmp_path / "terminal"))
    publish = runtime._publish_materialized_writes
    stopped: list[dict[str, Any]] = []

    def stop_before_publish(store: Path, pending: dict[Path, tuple[bytes, int]]) -> runtime._StorePublication | None:
        """Apply the stop exactly once, immediately before allowing the pending files to publish."""
        if not stopped:
            stopped.append({})
            stopped[0] = runtime.review_control(stop, args)
        return publish(store, pending)

    monkeypatch.setattr(runtime, "_publish_materialized_writes", stop_before_publish)
    result = invoke(request)
    assert stopped[0]["status"] == "stopped"
    assert result["lifecycle_input"]["plan"]["review_lifecycle"]["run_control"] == request["plan"]["review_lifecycle"]["run_control"]
    assert Path(result["journal_path"]) != args.journal
    ready = _ready(result)
    assert ready["stop_reason"] == "user-stop: Stop during publication"
    assert ready["ready_dispatches"] == []
    assert not ready["complete"]
    node = result["dispatch_set"]["dispatches"][0]["node_id"]
    with pytest.raises(ValueError, match="review stopped"):
        runtime.append_journal_event(Path(result["journal_path"]), result["lifecycle_input"], runtime.JournalEventRequest(node, "in-flight"))


def test_extension_preserves_history_and_an_older_generation_can_stop_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result, args = _two_repairs(tmp_path)
    stopped = runtime.review_control(
        {**result["lifecycle_input"], "action": "begin-repair", "authorization": "review-and-fix", "artifact_store": str(tmp_path / "exhaustion")}, args
    )
    request = {
        **stopped["lifecycle_input"],
        "action": "extend-budget",
        "additional_epochs": 1,
        "user_authorization": "One more batch",
        "artifact_store": str(tmp_path / "extension"),
    }
    extension_args = _control_args(tmp_path, stopped)
    extended = runtime.review_control(request, extension_args)
    old = json.loads(json.dumps(stopped["review_lifecycle"]))
    new = json.loads(json.dumps(extended["review_lifecycle"]))
    assert new["repairs_completed"] == old["repairs_completed"] == 2
    assert new["budget_extensions"] == [*old["budget_extensions"], {"additional_epochs": 1, "user_authorization": "One more batch"}]
    assert new["run_control"]["identity"] == old["run_control"]["identity"]
    assert new["run_control"]["generation"] != old["run_control"]["generation"]
    reason = runtime._review_stop_reason(stopped["lifecycle_input"])
    assert reason is not None
    assert reason.startswith("repair-budget-exhausted")
    assert runtime._review_stop_reason(extended["lifecycle_input"]) is None
    with pytest.raises(ValueError, match="already extended"):
        runtime.review_control({**request, "additional_epochs": 2, "user_authorization": "A distinct grant"}, extension_args)
    extension_args.output = tmp_path / "extension-replay.json"
    assert _control_cli(request, extension_args, tmp_path) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["review_lifecycle"] == new
    stop_request = {**stopped["lifecycle_input"], "action": "stop", "reason": "Stop all generations", "artifact_store": str(tmp_path / "user-stop")}
    extension_args.output = tmp_path / "user-stop-result.json"
    assert _control_cli(stop_request, extension_args, tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["stop_reason"] == "user-stop: Stop all generations"
    assert _ready(extended)["ready_dispatches"] == []
    assert runtime._review_stop_reason(extended["lifecycle_input"]) == "user-stop: Stop all generations"


def _interrupt_stop(request: dict[str, Any], args: Namespace, monkeypatch: pytest.MonkeyPatch, phase: str) -> bytes | None:
    """Interrupt the shared marker write, retaining any output owned by an earlier attempt."""
    binding = lifecycle_from_document(request["plan"]["review_lifecycle"]).run_control
    assert binding is not None
    marker = control_marker_paths(binding)[0]
    root = Path(request["artifact_store"])
    publish = runtime._write_bytes_atomically_once
    sync = runtime._fsync_directory
    interruption = KeyboardInterrupt()
    previous: bytes | None = None

    def interrupt_marker(path: Path, content: bytes, *, mode: int, **kwargs: Any) -> bool:
        nonlocal previous
        if path == args.output and phase == "prior-output":
            # An identical output owned by a previous attempt is reused, never rolled back.
            publish(path, content, mode=mode)
            previous = path.read_bytes()
        if path == marker:
            if phase in {"after", "unreadable"}:
                publish(path, content, mode=mode)
            patch.setattr(runtime, "read_control_file", reread)
            raise interruption
        return publish(path, content, mode=mode, **kwargs)

    def failed_reread(path: Path) -> bytes:
        assert path == marker
        msg = "transient marker read failed"
        raise OSError(msg)

    reread = failed_reread if phase in {"unreadable", "unreadable-before"} else runtime.read_control_file

    def fail_rollback_sync(path: Path) -> None:
        if path == root and not any(root.iterdir()):
            msg = "cleanup sync failed"
            raise OSError(msg)
        sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_write_bytes_atomically_once", interrupt_marker)
        if phase == "cleanup":
            patch.setattr(runtime, "_fsync_directory", fail_rollback_sync)
        with pytest.raises(KeyboardInterrupt) as failure:
            runtime.review_control(request, args, operation_output_path=args.output)
    assert failure.value is interruption
    if phase == "cleanup":
        assert any("cleanup sync failed" in note for note in interruption.__notes__)
    return previous


@pytest.mark.parametrize("phase", ["before", "after", "unreadable", "cleanup", "prior-output"])
def test_interrupted_stop_matches_shared_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    """Only the shared marker commits a stop, even if publishing its receipt is interrupted."""
    request, args, _repository = _control_fixture(tmp_path)
    journal = args.journal.read_bytes()
    previous = _interrupt_stop(request, args, monkeypatch, phase)
    assert args.journal.read_bytes() == journal
    saved = None
    if phase in {"after", "unreadable"}:
        assert runtime._review_stop_reason(request) == "user-stop: Stop now"
        saved = args.output.read_bytes()
        assert Path(json.loads(saved)["control_result_path"]).is_file()
    else:
        assert runtime._review_stop_reason(request) is None
        assert not tuple(Path(request["artifact_store"]).glob("control-*"))
        if phase == "prior-output":
            assert previous is not None
            assert args.output.read_bytes() == previous
        else:
            assert not args.output.exists()
    retried = runtime.review_control(request, args, operation_output_path=args.output)
    assert retried["status"] == "stopped"
    assert retried["cancel_node_ids"]
    assert runtime._review_stop_reason(request) == "user-stop: Stop now"
    assert args.output.read_bytes() == (json.dumps(retried, indent=2, sort_keys=True) + "\n").encode()
    if phase in {"after", "unreadable"}:
        assert args.output.read_bytes() == saved


def test_absent_stop_marker_allows_retry_after_journal_advances(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    _interrupt_stop(request, args, monkeypatch, "unreadable-before")
    assert runtime._review_stop_reason(request) is None
    node_id = json.loads(args.journal.read_bytes())["node_id"]
    entries = json.loads(args.dispatches.read_bytes())["dispatches"]
    entry = next(item for item in entries if item["node_id"] == node_id)
    _compile_repair_fixture_entry(entry, request, args.journal)
    stopped = runtime.review_control(request, args, operation_output_path=args.output)
    assert stopped["status"] == "stopped"
    assert node_id not in stopped["incomplete_node_ids"]
    assert node_id not in stopped["cancel_node_ids"]
    saved = args.output.read_bytes()
    assert saved == (json.dumps(stopped, indent=2, sort_keys=True) + "\n").encode()
    replayed = runtime.review_control(request, args, operation_output_path=args.output)
    assert args.output.read_bytes() == saved == (json.dumps(replayed, indent=2, sort_keys=True) + "\n").encode()


def test_journal_marker_failure_keeps_shared_stop_and_replay_receipt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    journal_marker = args.journal.with_name(args.journal.name + ".stop.json")
    publish = runtime._write_bytes_atomically_once

    def fail_journal_copy(path: Path, content: bytes, **kwargs: Any) -> bool:
        """Reject the journal marker write while allowing the shared stop marker to publish."""
        if path == journal_marker:
            msg = "journal marker storage failed"
            raise OSError(msg)
        return publish(path, content, **kwargs)

    monkeypatch.setattr(runtime, "_write_bytes_atomically_once", fail_journal_copy)
    assert _control_cli(request, args, tmp_path) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["cancel_node_ids"]
    assert not journal_marker.exists()
    assert runtime._review_stop_reason({key: request[key] for key in ("plan", "source_state")}) == "user-stop: Stop now"
    args.output = tmp_path / "recovered.json"
    assert _control_cli(request, args, tmp_path) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["cancel_node_ids"] == first["cancel_node_ids"]
    assert second["control_result"] == first["control_result"]


@pytest.mark.parametrize("target", ["identity", "generation", "user-stop", "budget-stop", "extension", "lock"])
def test_dangling_control_symlinks_cannot_admit_work(tmp_path: Path, target: str) -> None:
    request, _args, _repository = _control_fixture(tmp_path)
    binding = lifecycle_from_document(request["plan"]["review_lifecycle"]).run_control
    assert binding is not None
    paths = {
        "identity": Path(binding.identity.path),
        "generation": Path(binding.generation.path),
        "user-stop": control_marker_paths(binding)[0],
        "budget-stop": control_marker_paths(binding)[1],
        "extension": Path(binding.generation.path).with_suffix(".extension.json"),
        "lock": Path(binding.identity.path).with_name("admission.lock"),
    }
    path = paths[target]
    path.unlink(missing_ok=True)
    path.symlink_to(tmp_path / "missing-control-target")
    journal = tmp_path / "new-journal.jsonl"
    node = request["plan"]["actual_worker_nodes"][0]["node_id"]
    with pytest.raises((ValueError, OSError)):
        runtime.append_journal_event(journal, {key: request[key] for key in ("plan", "source_state")}, runtime.JournalEventRequest(node, "in-flight"))
    assert not journal.exists()


def test_unbound_transport_remains_readable_and_cannot_execute(tmp_path: Path) -> None:
    request, _args, repository = _control_fixture(tmp_path)
    document = {key: deepcopy(request[key]) for key in ("plan", "source_state")}
    document["plan"]["review_lifecycle"]["run_control"] = None
    plan = runtime._graph_plan(document["plan"])
    assert plan.review_lifecycle.run_control is None
    with pytest.raises(ValueError, match="unbound review lifecycle"):
        runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "unbound"), "repository_root": str(repository)})
    assert not (tmp_path / "unbound").exists()


def test_control_references_are_immutable_and_bound_to_the_repository(tmp_path: Path) -> None:
    request, _args, repository = _control_fixture(tmp_path)
    original = deepcopy(request["plan"]["review_lifecycle"])
    lifecycle = lifecycle_from_document(original)
    binding = lifecycle.run_control
    assert binding is not None
    original["run_control"]["identity"]["path"] = str(tmp_path / "substituted")
    field = "path"
    with pytest.raises(FrozenInstanceError):
        setattr(binding.identity, field, str(tmp_path / "substituted"))
    plan = runtime._graph_plan(request["plan"])
    assert graph_plan_digest(runtime._graph_plan(json.loads(json.dumps(asdict(plan))))) == graph_plan_digest(plan)
    with pytest.raises(ValueError, match="repository_root differs"):
        verify_run_control(binding, repository=repository.parent)


@pytest.mark.parametrize("constructor", ["document", "graph"])
def test_initialization_does_not_infer_repository_from_validation_directory(tmp_path: Path, constructor: str) -> None:
    _git, repository, template, capture = _baseline_planning_inputs(tmp_path)
    document = bootstrap_document(capture, template)
    validation_directory = tmp_path / "validation-workspace"
    validation_directory.mkdir()
    document["validation_requirements"][0]["working_directories"] = [str(validation_directory)]
    store = tmp_path / "unissued-control"
    if constructor == "document":
        plan = plan_from_document(document, control_root=store)
    else:
        plan = plan_graph((), validation_requirements_from_document(document, repository), (), control_root=store)
    assert plan.review_lifecycle.run_control is None
    assert not store.exists()


@pytest.mark.parametrize("constructor", ["document", "graph"])
def test_initialization_binds_explicit_repository_with_external_validation_directory(tmp_path: Path, constructor: str) -> None:
    _git, repository, template, capture = _baseline_planning_inputs(tmp_path)
    document = bootstrap_document(capture, template)
    validation_directory = tmp_path / "validation-workspace"
    validation_directory.mkdir()
    document["validation_requirements"][0]["working_directories"] = [str(validation_directory)]
    store = tmp_path / "issued-control"
    if constructor == "document":
        plan = plan_from_document(document, repository_root=repository, control_root=store)
    else:
        plan = plan_graph((), validation_requirements_from_document(document, repository), (), repository_root=repository, control_root=store)
    binding = plan.review_lifecycle.run_control
    assert binding is not None
    verify_run_control(binding, repository=repository)
    with pytest.raises(ValueError, match="repository_root differs"):
        verify_run_control(binding, repository=validation_directory)


@pytest.mark.parametrize("constructor", ["document", "graph"])
def test_initialization_rejects_repository_control_store_before_writes(tmp_path: Path, constructor: str) -> None:
    _git, repository, template, capture = _baseline_planning_inputs(tmp_path)
    document = bootstrap_document(capture, template)
    inside = repository / "control-store"
    if constructor == "document":
        initialize = partial(plan_from_document, document, repository_root=repository, control_root=inside)
    else:
        initialize = partial(plan_graph, (), validation_requirements_from_document(document, repository), (), repository_root=repository, control_root=inside)
    with pytest.raises(ValueError, match=r"overlaps|external control store"):
        initialize()
    assert not inside.exists()
