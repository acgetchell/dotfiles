"""Lifecycle regressions for adaptive coordinator and worker lanes."""

import json
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from review_graph_runtime import JournalEventRequest, _graph_plan, advance_after_mutation, append_journal_event, main, materialize_dispatches, next_ready_nodes
from review_graph_scheduling import select_execution_lanes
from test_support_review_graph import SKILL_ROOT
from test_support_review_graph_evidence import _compact_audit_payload, _publish_worker_bytes, _typed_synthesis_payload
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import _compile_repair_fixture_entry, _mutation_request, _mutation_with_audit_source
from test_support_review_graph_scheduling import _audits, _capacity, _fixture, _run_schedule


def test_schedule_rejects_duplicate_model_in_worker_requirements_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    paths["input"].write_text(json.dumps({**lifecycle, "worker_capacity": _capacity(0)}), encoding="utf-8")
    requirement = {"node_id": _audits(dispatches)[0]["node_id"], "model": "first", "reason": "Explicit selection."}
    requirements = tmp_path / "requirements.json"
    requirements.write_text("[" + json.dumps(requirement)[:-1] + ', "model": "second"}]', encoding="utf-8")
    output = tmp_path / "schedule.json"
    assert (
        main(
            [
                "schedule-ready",
                *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))),
                "--worker-requirements",
                str(requirements),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert "duplicate field 'model'" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize("active", [0, 3])
def test_explicit_model_requirement_survives_scheduling_and_never_uses_coordinator(tmp_path: Path, capsys: pytest.CaptureFixture[str], active: int) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    audit = _audits(dispatches)[0]
    requirements = [{"node_id": audit["node_id"], "model": "gpt-6-astra", "reason": "The maintainer requested Astra for this judgment."}]
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(active), "worker_requirements": requirements})
    receipt = json.loads(capsys.readouterr().out)
    assert result["coordinator_node_id"] != audit["node_id"]
    assert (audit["node_id"] in result["worker_node_ids"]) == (active == 0)
    continuation = json.loads(Path(result["schedule_input_path"]).read_bytes())
    assert continuation["worker_requirements"] == requirements
    assert "worker_requirements" not in json.loads(Path(result["lifecycle_input_path"]).read_bytes())
    manifest = json.loads(Path(receipt["launch_manifest_reference"]["path"]).read_bytes())
    if active == 0:
        launch = next(node for node in manifest["nodes"] if node["node_id"] == audit["node_id"])
        assert launch["worker_requirement"] == requirements[0]
        assert launch["execution_location"] == "worker"
    assert manifest["next_operation_inputs"]["schedule_input_path"] == result["schedule_input_path"]


def test_model_requirement_blocks_exhausted_creation_fallback(tmp_path: Path) -> None:
    lifecycle, dispatches, _paths = _fixture(tmp_path)
    audit = _audits(dispatches)[0]
    ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=dispatches)
    result = select_execution_lanes(
        {
            "worker_capacity": _capacity(3),
            "worker_requirements": [{"node_id": audit["node_id"], "model": "gpt-6-astra", "reason": "Explicit scientific model preference."}],
            "creation_failure": {
                "node_id": audit["node_id"],
                "failure_kind": "unexpected",
                "attempts": 1,
                "reason": "Worker executor failed.",
                "worker_created": False,
            },
        },
        modes={node["node_id"]: node["mode"] for node in lifecycle["plan"]["actual_worker_nodes"]},
        entries={entry["node_id"]: entry for entry in dispatches["dispatches"]},
        ready=ready,
    )
    assert result["creation_failure_action"] == "fresh-worker-blocked"
    assert audit["node_id"] != result["coordinator_node_id"]
    assert result["creation_failure_blockers"]


def test_blocked_creation_continuation_requires_explicit_recovery(tmp_path: Path) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    node_id = _audits(dispatches)[0]["node_id"]
    requirement = {"node_id": node_id, "model": "requested-model", "reason": "Use the explicitly selected model."}
    failure = {"node_id": node_id, "failure_kind": "capacity", "attempts": 1, "reason": "Worker pool is full.", "worker_created": False}
    blocked = _run_schedule(
        tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(3), "worker_requirements": [requirement], "creation_failure": failure}, "blocked"
    )
    assert blocked["creation_failure_action"] == "fresh-worker-blocked"
    assert blocked["creation_failure"] == failure
    paths.update(input=Path(blocked["schedule_input_path"]), dispatches=Path(blocked["dispatches_path"]))
    output = tmp_path / "replayed.json"
    args = [arg for key, path in paths.items() for arg in (f"--{key}", str(path))]
    assert main(["schedule-ready", *args, "--output", str(output)]) == 0
    replayed = json.loads(output.read_bytes())
    assert replayed["creation_failure_action"] == "fresh-worker-blocked"
    assert node_id not in replayed["ready_node_ids"]
    assert replayed["retry_after_seconds"] == 0

    recovery = json.loads(Path(replayed["schedule_input_path"]).read_bytes())
    recovery["worker_capacity"] = _capacity(0)
    paths["dispatches"] = Path(replayed["dispatches_path"])
    still_blocked = _run_schedule(tmp_path, paths, recovery, "capacity-only")
    assert still_blocked["creation_failure_action"] == "fresh-worker-blocked"
    assert node_id not in still_blocked["ready_node_ids"]

    del recovery["creation_failure"]
    resumed = _run_schedule(tmp_path, paths, recovery, "recovered")
    assert node_id in resumed["worker_node_ids"]
    assert node_id != resumed["coordinator_node_id"]


@pytest.mark.parametrize("active", [0, 3])
def test_explicit_model_can_use_a_serial_validator_worker(tmp_path: Path, active: int) -> None:
    _lifecycle, dispatches, _paths = _fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "validation")
    node_id = entry["node_id"]
    selected = select_execution_lanes(
        {
            "worker_capacity": _capacity(active),
            "worker_requirements": [{"node_id": node_id, "model": "requested-model", "reason": "The operator explicitly selected this validator's model."}],
        },
        modes={node_id: "validation"},
        entries={node_id: entry},
        ready={"ready_node_ids": [node_id], "lifecycle": {"in_flight_node_ids": []}},
    )
    assert selected["coordinator_node_id"] is None
    assert selected["worker_node_ids"] == ([node_id] if active == 0 else [])


def test_known_full_capacity_schedules_coordinator_without_creation_and_preserves_evidence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    validation = next(entry for entry in dispatches["dispatches"] if entry["result_contract"] == "compact-validation")
    source = _compile_repair_fixture_entry(validation, lifecycle, paths["journal"])
    old_files = {path: path.read_bytes() for path in (paths["dispatches"], paths["journal"], *(Path(path) for path in source.values()))}
    for entry in _audits(dispatches)[:3]:
        append_journal_event(paths["journal"], lifecycle, JournalEventRequest(entry["node_id"], "in-flight"))
    old_files[paths["journal"]] = paths["journal"].read_bytes()
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(3)})
    receipt = json.loads(capsys.readouterr().out)

    assert result["capacity_state"] == "known-exhausted"
    assert result["worker_node_ids"] == []
    assert result["creation_failure"] is None
    assert result["retry_after_seconds"] == 0
    assert len(result["ready_dispatches"]) == 1
    entry = result["ready_dispatches"][0]
    assert entry["dispatch"]["execution_location"] == "coordinator"
    assert entry["dispatch"]["worker_created"] is False
    assert entry["dispatch"]["fresh_context"] is False
    assert result["lineage"]["previous_dispatch_set_digest"] == dispatches["dispatch_set_digest"]
    updated = json.loads(Path(result["dispatches_path"]).read_text())
    for old, new in zip(dispatches["dispatches"], updated["dispatches"], strict=True):
        if old["node_id"] != entry["node_id"]:
            assert old == new
        else:
            assert old["dispatch"]["command_policy"] == new["dispatch"]["command_policy"]
            assert old["dispatch"]["owned_paths"] == new["dispatch"]["owned_paths"]
    assert all(path.read_bytes() == content for path, content in old_files.items())
    assert receipt["continuation"]["path"] == result["continuation_path"]
    assert "ready_dispatches" not in receipt
    assert "launch_manifest" not in receipt
    launch = json.loads(Path(receipt["launch_manifest_reference"]["path"]).read_bytes())["nodes"][0]
    assert launch["execution_view"]["digest"] == fixture_digest(Path(entry["worker_execution_path"]).read_bytes())
    assert "dispatch" not in launch
    # Publication preflight must use the new coordinator input rather than the
    # ancestral worker input. Compile through the ordinary lifecycle gate.
    _publish_worker_bytes(entry, json.dumps(_compact_audit_payload(entry)).encode())
    paths["dispatches"] = Path(result["dispatches_path"])
    paths["input"] = Path(result["lifecycle_input_path"])
    compile_output = tmp_path / "compiled.json"
    compile_args = [arg for key, path in paths.items() if key != "current-capture" for arg in (f"--{key}", str(path))]
    assert (
        main(
            [
                "compile-node",
                *compile_args,
                "--before-capture",
                str(paths["current-capture"]),
                "--after-capture",
                str(paths["current-capture"]),
                "--node-id",
                entry["node_id"],
                "--output",
                str(compile_output),
            ]
        )
        == 0
    )
    evidence = json.loads(Path(entry["metadata_path"]).read_text())["evidence"]
    assert evidence["execution_location"] == "coordinator"
    assert evidence["worker_created"] is False
    assert evidence["fresh_context"] is False


@pytest.mark.parametrize("profile", ["grouped", "mixed"])
def test_three_worker_lanes_plus_one_coordinator_and_unstarted_reservations(tmp_path: Path, profile: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path, profile=profile)
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0)})
    assert len(result["worker_node_ids"]) == 3
    assert result["coordinator_node_id"] is not None
    assert len(result["reserved_node_ids"]) == 4
    assert not paths["journal"].exists()
    assert all(entry["dispatch"].get("mode") == "audit" for entry in result["ready_dispatches"])
    paths["dispatches"] = Path(result["dispatches_path"])
    next_request = json.loads(Path(result["schedule_input_path"]).read_text())
    assert "worker_capacity" not in next_request
    repeated = _run_schedule(tmp_path, paths, {**next_request, "worker_capacity": _capacity(0)}, "reserved")
    assert repeated["ready_node_ids"] == []
    assert repeated["reserved_node_ids"] == result["reserved_node_ids"]
    assert len(dispatches["dispatches"]) == len(json.loads(Path(repeated["dispatches_path"]).read_text())["dispatches"])


def test_completed_worker_retains_slot_until_authoritative_release(tmp_path: Path) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    accepted = _audits(dispatches)[0]
    source = _compile_repair_fixture_entry(accepted, lifecycle, paths["journal"])
    evidence_bytes = {path: Path(path).read_bytes() for path in source.values()}
    full = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(3)}, "occupied")
    assert full["worker_node_ids"] == []
    paths["dispatches"] = Path(full["dispatches_path"])
    released = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(2), "reserved_node_ids": full["reserved_node_ids"]}, "released")
    assert len(released["worker_node_ids"]) == 1
    assert released["coordinator_node_id"] is None
    assert accepted["node_id"] not in released["ready_node_ids"]
    assert all(Path(path).read_bytes() == content for path, content in evidence_bytes.items())


def test_known_full_capacity_completes_all_nodes_without_worker_failures_or_replay(tmp_path: Path) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    accepted: list[str] = []
    for ordinal in range(len(dispatches["dispatches"]) + 1):
        result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(3)}, f"step-{ordinal}")
        assert result["worker_node_ids"] == []
        assert result["creation_failure"] is None
        paths["input"] = Path(result["lifecycle_input_path"])
        paths["dispatches"] = Path(result["dispatches_path"])
        if result["complete"]:
            break
        assert len(result["ready_dispatches"]) == 1
        entry = result["ready_dispatches"][0]
        assert entry["node_id"] not in accepted
        assert entry["dispatch"]["execution_location"] == "coordinator"
        _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
        accepted.append(entry["node_id"])
    assert set(accepted) == {entry["node_id"] for entry in dispatches["dispatches"]}
    output = tmp_path / "final.json"
    assert main(["finalize-proof", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]) == 0
    assert json.loads(output.read_text())["status"] == "complete"


def _publish_compile_synthesis(entry: dict[str, Any], lifecycle: dict[str, Any], paths: dict[str, Path], tmp_path: Path) -> None:
    # Public compile-node binds the actual accepted predecessor bundle.
    """Publish the synthesis payload and compile it against the current capture."""
    payload = _typed_synthesis_payload(entry["dispatch"], _compact_audit_payload(entry), _graph_plan(lifecycle["plan"]))
    _publish_worker_bytes(entry, json.dumps(payload).encode())
    assert (
        main(
            [
                "compile-node",
                *(arg for key, path in paths.items() if key != "current-capture" for arg in (f"--{key}", str(path))),
                "--node-id",
                entry["node_id"],
                "--before-capture",
                str(paths["current-capture"]),
                "--after-capture",
                str(paths["current-capture"]),
                "--output",
                str(tmp_path / f"{entry['node_id']}.compiled.json"),
            ]
        )
        == 0
    )


@pytest.mark.parametrize("profile", ["grouped", "mixed"])
def test_surface_syntheses_share_slots_and_repository_waits_for_both(tmp_path: Path, profile: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path, profile=profile, mixed_surfaces=True)
    for entry in dispatches["dispatches"]:
        if entry["dispatch"].get("mode") != "synthesis":
            _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0)})
    surface_ids = {"rust-synthesis", "python-synthesis"}
    assert set(result["worker_node_ids"]) == surface_ids
    assert set(result["reserved_node_ids"]) == surface_ids
    assert result["coordinator_node_id"] is None
    assert result["deferred_node_ids"] == []
    waiting = next(item for item in result["waiting"] if item["node_id"] == "repository-synthesis")
    assert set(waiting["missing_predecessors"]) == surface_ids
    paths["dispatches"] = Path(result["dispatches_path"])
    paths["input"] = Path(result["lifecycle_input_path"])
    for node_id in surface_ids:
        append_journal_event(paths["journal"], lifecycle, JournalEventRequest(node_id, "in-flight"))
    first, second = result["ready_dispatches"]
    _publish_compile_synthesis(first, lifecycle, paths, tmp_path)
    partial = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(1)}, "partial")
    assert partial["ready_node_ids"] == []
    waiting = next(item for item in partial["waiting"] if item["node_id"] == "repository-synthesis")
    assert waiting["missing_predecessors"] == [second["node_id"]]
    paths["input"] = Path(partial["lifecycle_input_path"])
    paths["dispatches"] = Path(partial["dispatches_path"])
    _publish_compile_synthesis(second, lifecycle, paths, tmp_path)
    final = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0)}, "final")
    assert final["worker_node_ids"] == ["repository-synthesis"]
    paths["dispatches"] = Path(final["dispatches_path"])
    paths["input"] = Path(final["lifecycle_input_path"])
    _publish_compile_synthesis(final["ready_dispatches"][0], lifecycle, paths, tmp_path)
    output = tmp_path / "proof.json"
    assert main(["finalize-proof", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]) == 0
    assert json.loads(output.read_text())["status"] == "complete"


def test_synthesis_reservations_and_in_flight_work_respect_capacity(tmp_path: Path) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path, mixed_surfaces=True)
    for entry in dispatches["dispatches"]:
        if entry["dispatch"].get("mode") != "synthesis":
            _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(2)})
    assert len(result["worker_node_ids"]) == 1
    first = result["worker_node_ids"][0]
    request = json.loads(Path(result["schedule_input_path"]).read_text())
    reserved = _run_schedule(tmp_path, paths, {**request, "worker_capacity": _capacity(2)}, "reserved-synthesis")
    assert reserved["ready_node_ids"] == []
    assert reserved["reserved_node_ids"] == [first]
    append_journal_event(paths["journal"], lifecycle, JournalEventRequest(first, "in-flight"))
    running = _run_schedule(tmp_path, paths, {**request, "worker_capacity": _capacity(1)}, "running-synthesis")
    assert len(running["worker_node_ids"]) == 1
    assert set(running["worker_node_ids"]) | {first} == {"rust-synthesis", "python-synthesis"}


def test_preflight_hold_persists_without_reserving_capacity_or_blocking_audits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    validator = next(entry for entry in dispatches["dispatches"] if entry["result_contract"] == "compact-validation")
    holds = [{"node_id": validator["node_id"], "reason": "Command policy blocks execution pending permission."}]
    result = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0), "preflight_blocked_nodes": holds})
    assert json.loads(capsys.readouterr().out)["preflight_blocked_nodes"] == holds
    assert len(result["worker_node_ids"]) == 3
    assert result["coordinator_node_id"] is not None
    assert validator["node_id"] not in result["reserved_node_ids"]
    assert validator["node_id"] in result["deferred_node_ids"]
    continuation = json.loads(Path(result["schedule_input_path"]).read_text())
    assert continuation["preflight_blocked_nodes"] == holds
    paths["dispatches"] = Path(result["dispatches_path"])
    updated = json.loads(paths["dispatches"].read_text())
    for entry in _audits(updated):
        _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
    held = _run_schedule(tmp_path, paths, {**continuation, "worker_capacity": _capacity(0)}, "held")
    assert held["ready_node_ids"] == []
    assert held["complete"] is False
    assert held["waiting"]
    continuation = json.loads(Path(held["schedule_input_path"]).read_text())
    continuation["preflight_blocked_nodes"] = []
    resumed = _run_schedule(tmp_path, paths, {**continuation, "worker_capacity": _capacity(0)}, "resumed")
    assert resumed["worker_node_ids"] == [validator["node_id"]]


@pytest.mark.parametrize("damage", ["unknown", "audit", "duplicate", "blank", "reserved", "in-flight", "accepted"])
def test_preflight_hold_rejects_invalid_or_started_nodes(tmp_path: Path, damage: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    validator = next(entry for entry in dispatches["dispatches"] if entry["result_contract"] == "compact-validation")
    node_id = validator["node_id"]
    holds = [{"node_id": node_id, "reason": "Policy blocks execution."}]
    request = {**lifecycle, "worker_capacity": _capacity(1), "preflight_blocked_nodes": holds}
    if damage == "unknown":
        holds[0]["node_id"] = "not-planned"
    elif damage == "audit":
        holds[0]["node_id"] = _audits(dispatches)[0]["node_id"]
    elif damage == "duplicate":
        holds.append(holds[0])
    elif damage == "blank":
        holds[0]["reason"] = " "
    elif damage == "reserved":
        request["reserved_node_ids"] = [node_id]
    elif damage == "in-flight":
        append_journal_event(paths["journal"], lifecycle, JournalEventRequest(node_id, "in-flight"))
    else:
        _compile_repair_fixture_entry(validator, lifecycle, paths["journal"])
    paths["input"].write_text(json.dumps({**request, "artifact_store": str(tmp_path / "schedules")}))
    assert main(["schedule-ready", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(tmp_path / "rejected.json")]) == 2
    assert not (tmp_path / "schedules").exists()


@pytest.mark.parametrize(
    ("failure_kind", "attempts", "active", "action"),
    [
        ("capacity", 1, None, "bounded-retry"),
        ("capacity", 1, 2, "bounded-retry"),
        ("capacity", 1, 3, "coordinator-fallback"),
        ("capacity", 2, None, "coordinator-fallback"),
        ("unexpected", 1, None, "coordinator-fallback"),
    ],
)
def test_creation_failures_preserve_diagnostics_and_only_retry_uncertain_capacity(
    tmp_path: Path, failure_kind: str, attempts: int, active: int | None, action: str
) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    failed = _audits(dispatches)[0]
    failure = {
        "node_id": failed["node_id"],
        "failure_kind": failure_kind,
        "attempts": attempts,
        "reason": "observed creation diagnostic",
        "worker_created": False,
    }
    request = {**lifecycle, "creation_failure": failure, "reserved_node_ids": [failed["node_id"]]}
    if active is not None:
        request["worker_capacity"] = _capacity(active)
    result = _run_schedule(tmp_path, paths, request)
    assert result["creation_failure"] == failure
    assert result["creation_failure_action"] == action
    if action == "bounded-retry":
        assert result["retry_after_seconds"] == 30
        retried = next(entry for entry in result["ready_dispatches"] if entry["node_id"] == failed["node_id"])
        assert retried == failed
        assert result["coordinator_node_id"] != failed["node_id"]
    else:
        assert result["retry_after_seconds"] == 0
        assert result["coordinator_node_id"] == failed["node_id"]
        assert failed["node_id"] not in result["worker_node_ids"]
    assert not paths["journal"].exists()


def test_creation_failure_waits_for_busy_coordinator_without_losing_reservation_history(tmp_path: Path) -> None:
    lifecycle, _dispatches, paths = _fixture(tmp_path)
    initial = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0)}, "initial")
    failed_id = initial["worker_node_ids"][0]
    coordinator_id = initial["coordinator_node_id"]
    paths["dispatches"] = Path(initial["dispatches_path"])
    append_journal_event(paths["journal"], lifecycle, JournalEventRequest(coordinator_id, "in-flight"))
    failure = {"node_id": failed_id, "failure_kind": "unexpected", "attempts": 1, "reason": "unexpected host error", "worker_created": False}
    waiting = _run_schedule(
        tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(3), "reserved_node_ids": initial["reserved_node_ids"], "creation_failure": failure}, "busy"
    )
    assert waiting["ready_node_ids"] == []
    assert waiting["retry_after_seconds"] == 0
    continuation_input = json.loads(Path(waiting["schedule_input_path"]).read_text())
    assert continuation_input["creation_failure"] == failure
    coordinator = next(entry for entry in initial["ready_dispatches"] if entry["node_id"] == coordinator_id)
    _compile_repair_fixture_entry(coordinator, lifecycle, paths["journal"])
    paths["dispatches"] = Path(waiting["dispatches_path"])
    resumed = _run_schedule(tmp_path, paths, {**continuation_input, "worker_capacity": _capacity(3)}, "resumed")
    assert resumed["coordinator_node_id"] == failed_id
    assert coordinator_id not in resumed["reserved_node_ids"]
    assert "creation_failure" not in json.loads(Path(resumed["schedule_input_path"]).read_text())


def test_repair_receipt_schedules_epoch_directly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request, _, _ = _mutation_with_audit_source(tmp_path, "cat tool.py")
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    assert main(["advance-after-mutation", "--input", str(path), "--output", str(tmp_path / "result.json")]) == 0
    receipt = json.loads(capsys.readouterr().out)
    paths = receipt["next_operation_inputs"]
    capacity = tmp_path / "fresh.json"
    capacity.write_text(json.dumps(_capacity(0)))
    lifecycle = json.loads(Path(paths["lifecycle_input_path"]).read_bytes())
    assert "artifact_store" not in lifecycle
    epoch = Path(paths["lifecycle_input_path"]).parent
    schedule = json.loads(Path(paths["schedule_input_path"]).read_bytes())
    assert schedule == {**lifecycle, "artifact_store": str(epoch)}
    assert all(Path(paths[key]).parent == epoch for key in ("schedule_input_path", "dispatches_path", "capture_path", "journal_path"))
    assert (
        main(
            [
                "schedule-ready",
                "--input",
                paths["schedule_input_path"],
                "--dispatches",
                paths["dispatches_path"],
                "--journal",
                paths["journal_path"],
                "--current-capture",
                paths["capture_path"],
                "--worker-capacity",
                str(capacity),
                "--output",
                str(tmp_path / "scheduled.json"),
            ]
        )
        == 0
    )
    launched = json.loads(capsys.readouterr().out)
    assert launched["status"] == "scheduled"
    continued = json.loads(Path(launched["next_operation_inputs"]["lifecycle_input_path"]).read_bytes())
    assert continued == lifecycle
    assert continued["plan"]["review_lifecycle"]["repairs_completed"] == 1
    assert continued["plan"]["exact_reused_review_evidence"]


@pytest.mark.parametrize("stage", ["repair", "schedule"])
def test_repair_scheduling_requires_an_external_store(tmp_path: Path, stage: str, capsys: pytest.CaptureFixture[str]) -> None:
    request = _mutation_request(tmp_path)
    repository = Path(request["previous_capture"]["repository_root"])
    unsafe = repository / "inside"
    if stage == "repair":
        with pytest.raises(ValueError, match="external proof store"):
            advance_after_mutation({**request, "artifact_store": str(unsafe)})
    else:
        result = advance_after_mutation(request)
        capacity = tmp_path / "capacity.json"
        capacity.write_text(json.dumps(_capacity(0)))
        args = [
            "schedule-ready",
            "--input",
            result["schedule_input_path"],
            "--dispatches",
            result["dispatches_path"],
            "--journal",
            result["journal_path"],
            "--current-capture",
            result["capture_path"],
            "--worker-capacity",
            str(capacity),
            "--artifact-store",
            str(unsafe),
            "--output",
            str(tmp_path / "result.json"),
        ]
        assert main(args) == 2
        assert "external proof store" in capsys.readouterr().err
    assert not unsafe.exists()


def test_repair_schedule_resumes_after_timing_preparation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request = _mutation_request(tmp_path)
    request["planning_template"]["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    repair = advance_after_mutation(request)
    (validator,) = repair["new_plan"]["pre_review_validation_nodes"]
    capacity = tmp_path / "capacity.json"
    capacity.write_text(json.dumps(_capacity(0)))

    def schedule(inputs: dict[str, str], name: str) -> dict[str, Any]:
        args = [
            "schedule-ready",
            "--input",
            inputs["schedule_input_path"],
            "--dispatches",
            inputs["dispatches_path"],
            "--current-capture",
            inputs["current_capture_path"],
            "--journal",
            inputs["journal_path"],
            "--artifact-store",
            request["artifact_store"],
            "--worker-capacity",
            str(capacity),
            "--output",
            str(tmp_path / f"{name}.json"),
        ]
        assert main(args) == 0
        return json.loads(capsys.readouterr().out)

    initial = schedule({**repair, "schedule_input_path": repair["lifecycle_input_path"], "current_capture_path": repair["capture_path"]}, "initial")
    waiting_inputs = initial["next_operation_inputs"]
    waiting = schedule(waiting_inputs, "waiting")
    assert waiting["status"] == "waiting"
    assert waiting["node_counts"]["reserved"] == 0
    assert schedule(waiting_inputs, "waiting") == waiting
    prepare = next(item["timing_prerequisite"]["prepare_command"] for item in waiting["waiting"] if item["node_id"] == validator)
    Path(prepare[prepare.index("--shell-policy") + 1]).write_text(json.dumps({"shell_argv": ["/bin/sh", "-c"]}))
    subprocess.run(prepare, check=True, capture_output=True)  # noqa: S603 - use the repair validator's generated timing command.

    resumed_inputs = waiting["next_operation_inputs"]
    scheduled = schedule(resumed_inputs, "scheduled")
    assert scheduled["status"] == "scheduled"
    assert scheduled["continuation"]["path"] != waiting["continuation"]["path"]
    assert schedule(resumed_inputs, "scheduled") == scheduled
    for receipt in (scheduled, schedule(waiting_inputs, "same-input-after-timing")):
        result = json.loads(Path(receipt["output"]["path"]).read_bytes())
        next_input = json.loads(Path(result["schedule_input_path"]).read_bytes())
        assert result["ready_node_ids"] == next_input["reserved_node_ids"] == [validator]
    assert json.loads(Path(resumed_inputs["schedule_input_path"]).read_bytes())["reserved_node_ids"] == []


@pytest.mark.parametrize("target", ["manifest", "alias", "result", "lock", "terminal"])
def test_schedule_protects_journal_before_publication(tmp_path: Path, target: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    request = {**lifecycle, "worker_capacity": _capacity(3), "artifact_store": str(tmp_path / "schedules")}
    paths["input"].write_text(json.dumps(request))
    output = tmp_path / ("journal.lock" if target == "lock" else "result.json")
    manifest = output.with_suffix(".launch.json")
    journal = manifest
    if target == "alias":
        (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
        journal = tmp_path / "alias" / manifest.name
    elif target == "result":
        journal = output
    elif target == "lock":
        journal = tmp_path / "journal"
    elif target == "terminal":
        binding = _graph_plan(lifecycle["plan"]).review_lifecycle.run_control
        assert binding is not None
        runtime.control_marker_paths(binding)[0].write_text(json.dumps({"stop_reason": "user-stop: done"}))
    paths["journal"] = journal
    args = ["schedule-ready", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]
    assert main(args) == 2
    assert not any(path.exists() for path in (output, manifest, journal, runtime.journal_lock_path(journal), tmp_path / "schedules"))
    paths["journal"] = tmp_path / "safe.jsonl"
    result = _run_schedule(tmp_path, paths, request)
    if target == "terminal":
        assert result["status"] == "stopped"
    else:
        ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=dispatches)
        append_journal_event(paths["journal"], lifecycle, JournalEventRequest(ready["ready_node_ids"][0], "in-flight"))
        assert paths["journal"].stat().st_size > 0


def test_schedule_replay_is_idempotent_and_output_conflict_leaves_store_retryable(tmp_path: Path) -> None:
    lifecycle, _dispatches, paths = _fixture(tmp_path)
    request = {**lifecycle, "worker_capacity": _capacity(3)}
    paths["input"].write_text(json.dumps({**request, "artifact_store": str(tmp_path / "schedules")}))
    output = tmp_path / "result.json"
    output.write_text("immutable prior output")
    args = ["schedule-ready", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]
    assert main(args) == 2
    assert output.read_text() == "immutable prior output"
    assert not (tmp_path / "schedules").exists()
    output.unlink()
    manifest = output.with_suffix(".launch.json")
    manifest.write_text("retained manifest")
    assert main(args) == 2
    assert manifest.read_text() == "retained manifest"
    assert not output.exists()
    assert not (tmp_path / "schedules").exists()
    manifest.unlink()
    assert main(args) == 0
    first = output.read_bytes()
    assert main(args) == 0
    assert output.read_bytes() == first


@pytest.mark.parametrize("profile", ["isolated", "isolated-only"])
def test_isolated_profiles_reject_scheduling_and_explicit_coordinator_materialization(tmp_path: Path, profile: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path, profile=profile)
    request = {**lifecycle, "artifact_store": str(tmp_path / "schedules"), "worker_capacity": _capacity(3)}
    paths["input"].write_text(json.dumps(request))
    output = tmp_path / "schedule.json"
    assert main(["schedule-ready", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]) == 2
    assert not output.exists()
    assert not (tmp_path / "schedules").exists()
    with pytest.raises(ValueError, match="isolated dispatches require worker"):
        materialize_dispatches(
            {
                **lifecycle,
                "artifact_store": str(tmp_path / "invalid"),
                "authorization": "review-only",
                "repository_root": str(SKILL_ROOT.parents[2]),
                "state_verification_command": "capture_scope.py",
                "execution_locations": {dispatches["dispatches"][0]["node_id"]: "coordinator"},
            }
        )


@pytest.mark.parametrize(
    "case", ["stale", "output", "dangling-output", "bad-capacity", "unknown-reservation", "created", "started-failure", "too-many-attempts"]
)
def test_invalid_schedule_publishes_no_continuation(tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str) -> None:
    lifecycle, dispatches, paths = _fixture(tmp_path)
    request = {**lifecycle, "artifact_store": str(tmp_path / "schedules"), "worker_capacity": _capacity(3)}
    audit = _audits(dispatches)[0]
    if case == "stale":
        paths["current-capture"].write_text(
            json.dumps({"scope_fingerprint": "changed", "captured_worktree_fingerprint": "worktree", "repository_state_fingerprint": "repository"})
        )
    elif case == "output":
        Path(audit["worker_payload_path"]).write_text("uncompiled output")
    elif case == "dangling-output":
        Path(audit["worker_payload_path"]).symlink_to(tmp_path / "absent-output")
    elif case == "bad-capacity":
        request["worker_capacity"] = _capacity(4)
    elif case == "unknown-reservation":
        request["reserved_node_ids"] = ["not-planned"]
    else:
        request["creation_failure"] = {
            "node_id": audit["node_id"],
            "failure_kind": "unexpected",
            "attempts": 3 if case == "too-many-attempts" else 1,
            "reason": "creation error",
            "worker_created": case == "created",
        }
        if case == "started-failure":
            append_journal_event(paths["journal"], lifecycle, JournalEventRequest(audit["node_id"], "in-flight"))
    paths["input"].write_text(json.dumps(request))
    output = tmp_path / "invalid.json"
    assert main(["schedule-ready", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]) == 2
    assert not output.exists()
    assert not (tmp_path / "schedules").exists()
    if case == "dangling-output":
        assert Path(audit["worker_payload_path"]).is_symlink()
        assert not (tmp_path / "absent-output").exists()
    if case == "too-many-attempts":
        (diagnostic,) = json.loads(capsys.readouterr().err)["diagnostics"]
        assert diagnostic["path"] == "$.creation_failure.attempts"
        assert diagnostic["code"] == "maximum"
        assert diagnostic["accepted_shape"] == "number <= 2"


def test_independent_review_and_serial_work_do_not_use_parallel_coordinator_lane(tmp_path: Path) -> None:
    lifecycle, dispatches, _paths = _fixture(tmp_path)
    ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=dispatches)
    entries = {entry["node_id"]: entry for entry in dispatches["dispatches"]}
    modes = {node["node_id"]: node["mode"] for node in lifecycle["plan"]["actual_worker_nodes"]}
    independent = _audits(dispatches)[0]["node_id"]
    modes[independent] = "independent-review"
    only_independent = deepcopy(ready)
    only_independent["ready_node_ids"] = [independent]
    selected = select_execution_lanes({"worker_capacity": _capacity(3)}, modes=modes, entries=entries, ready=only_independent)
    assert selected["coordinator_node_id"] is None
    assert selected["worker_node_ids"] == []
    assert any(independent in reason and "fresh worker" in reason for reason in selected["capacity_blockers"])
    assert selected["creation_failure"] is None
    available = select_execution_lanes({"worker_capacity": _capacity(2)}, modes=modes, entries=entries, ready=only_independent)
    assert available["worker_node_ids"] == [independent]
    assert not available["capacity_blockers"]
    validation = next(node_id for node_id, mode in modes.items() if mode == "validation")
    ready["lifecycle"]["in_flight_node_ids"] = [validation]
    ready["ready_node_ids"].remove(validation)
    selected = select_execution_lanes({"worker_capacity": _capacity(1)}, modes=modes, entries=entries, ready=ready)
    assert selected["coordinator_node_id"] is None
    assert selected["worker_node_ids"] == []


def test_independent_creation_failure_keeps_worker_requirement(tmp_path: Path) -> None:
    lifecycle, dispatches, _paths = _fixture(tmp_path)
    entries = {entry["node_id"]: entry for entry in dispatches["dispatches"]}
    modes = {node["node_id"]: node["mode"] for node in lifecycle["plan"]["actual_worker_nodes"]}
    node = _audits(dispatches)[0]["node_id"]
    modes[node] = "independent-review"
    failure = {"node_id": node, "failure_kind": "capacity", "attempts": 2, "worker_created": False, "reason": "No free slots."}
    result = select_execution_lanes(
        {"worker_capacity": _capacity(3), "creation_failure": failure},
        modes=modes,
        entries=entries,
        ready={"ready_node_ids": [node], "lifecycle": {"in_flight_node_ids": []}},
    )
    assert result["creation_failure_action"] == "fresh-worker-blocked"
    assert result["coordinator_node_id"] is None
    assert result["worker_node_ids"] == []
    assert any(failure["reason"] in reason for reason in result["creation_failure_blockers"])


@pytest.mark.parametrize("serial_mode", ["validation", "fix"])
@pytest.mark.parametrize("occupied_mode", ["serial", "synthesis"])
@pytest.mark.parametrize("occupancy", ["in-flight", "reserved"])
def test_serial_work_and_synthesis_exclude_each_other(tmp_path: Path, serial_mode: str, occupied_mode: str, occupancy: str) -> None:
    lifecycle, dispatches, _paths = _fixture(tmp_path)
    entries = {entry["node_id"]: entry for entry in dispatches["dispatches"]}
    modes = {node["node_id"]: node["mode"] for node in lifecycle["plan"]["actual_worker_nodes"]}
    serial = next(node_id for node_id, mode in modes.items() if mode == "validation")
    modes[serial] = serial_mode
    synthesis = "rust-synthesis"
    occupied, candidate = (serial, synthesis) if occupied_mode == "serial" else (synthesis, serial)
    request = {"worker_capacity": _capacity(1 if occupancy == "in-flight" else 0)}
    ready = {"ready_node_ids": [candidate], "lifecycle": {"in_flight_node_ids": []}}
    if occupancy == "reserved":
        request["reserved_node_ids"] = [occupied]
        ready["ready_node_ids"].append(occupied)
    else:
        ready["lifecycle"]["in_flight_node_ids"] = [occupied]
    selected = select_execution_lanes(request, modes=modes, entries=entries, ready=ready)
    assert selected["coordinator_node_id"] is None
    assert selected["worker_node_ids"] == []
