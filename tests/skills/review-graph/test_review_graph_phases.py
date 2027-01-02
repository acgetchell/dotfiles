"""Repair validation barriers exercise real checks and ordinary evidence gates."""

import json
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_bootstrap import _planning_warnings
from review_graph_integrity import digest_bytes
from review_graph_metrics import projected_waves
from review_graph_phases import phase_accounting
from review_graph_plan import graph_plan_digest, plan_from_document
from review_graph_repair_followup import verify_followup_finding
from review_graph_runtime import (
    JournalEventRequest,
    _graph_plan,
    advance_after_mutation,
    append_journal_event,
    capture_workspace_snapshot,
    compile_validation,
    main,
    materialize_dispatches,
    next_ready_nodes,
    preflight_validation,
    read_execution_journal,
    resume_after_external_metadata,
    review_control,
)
from review_graph_scheduling import select_execution_lanes
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    _compile_timed_fixture,
    _fixture_launches,
    _fixture_observations,
    _json_plan,
    _materialize,
    _prepare_all_fixture_timing,
    _run_fixture_launch,
    _run_test_git,
    _sparse_plan_document,
)
from test_support_review_graph_evidence import _publish_worker_bytes
from test_support_review_graph_lifecycle import _compile_repair_fixture_entry, _control_args, _mutation_request, _mutation_with_audit_source
from test_support_review_graph_scheduling import _capacity, _run_schedule


def _phase_plan(profile: str = "grouped") -> dict[str, Any]:
    """Build a plan with pre-review validation requirements under the requested execution profile."""
    planning = _sparse_plan_document()
    planning["execution_profile"] = profile
    first = planning["validation_requirements"][0]
    planning["validation_requirements"].extend(
        [
            {**first, "requirement_id": "static-alias", "baseline": False},
            {**first, "requirement_id": "remaining-check", "canonical_recipe": "just tests", "commands": ["just tests"]},
        ]
    )
    planning["pre_review_validation_requirement_ids"] = ["static-alias", "baseline-validation"]
    return planning


@pytest.mark.parametrize("profile", ["grouped", "mixed", "isolated", "isolated-only"])
def test_phase_moves_whole_coalesced_unit_without_duplicate_execution_or_semantic_edges(profile: str) -> None:
    plan = plan_from_document(_phase_plan(profile), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    assert len(plan.pre_review_validation_nodes) == 1
    early = plan.pre_review_validation_nodes[0]
    assert plan.actual_worker_nodes[0].node_id == early
    assert len(plan.coalesced_validation_units) == 2
    assert {item.validation_unit_id for item in plan.validation_evidence_mapping if item.requirement_id != "remaining-check"} == {early}
    assert all(not node.predecessors for node in plan.actual_worker_nodes if node.mode == "audit")
    waves = projected_waves([asdict(node) for node in plan.actual_worker_nodes], 4, early_validation=plan.pre_review_validation_nodes)
    assert waves[0] == [early]
    assert sum(early in wave for wave in waves) == 1
    assert _graph_plan(_json_plan(plan)) == plan
    assert _graph_plan({**_json_plan(plan), "pre_review_validation_nodes": plan.pre_review_validation_nodes}) == plan
    assert graph_plan_digest(plan) != graph_plan_digest(replace(plan, pre_review_validation_nodes=()))


@pytest.mark.parametrize("defect", ["missing", "duplicate", "optional", "parallel", "continue", "empty"])
def test_invalid_phase_selection_fails_before_dispatch(defect: str) -> None:
    planning = _sparse_plan_document()
    planning["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    unit = planning["validation_requirements"][0]
    if defect == "missing":
        planning["pre_review_validation_requirement_ids"] = ["missing"]
    elif defect == "duplicate":
        planning["pre_review_validation_requirement_ids"] *= 2
    elif defect == "optional":
        planning["validation_requirements"].append({**unit, "requirement_id": "real-baseline", "commands": ["true baseline"]})
        unit.update(required=False, baseline=False)
    elif defect == "parallel":
        unit["execution_strategy"] = "parallel-independent"
    elif defect == "continue":
        unit["dependency_policy"] = "continue-independent"
    else:
        unit.update(commands=[], working_directories=[])
    with pytest.raises(ValueError, match="pre-review validation"):
        plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))


@pytest.mark.parametrize("status", ["passed", "failed", "blocked"])
def test_multiple_early_units_require_verified_success_in_declared_order(tmp_path: Path, status: str) -> None:
    planning = _phase_plan()
    planning["pre_review_validation_requirement_ids"].append("remaining-check")
    # A combined canonical command stays intact, including its ordinary gate.
    for requirement in planning["validation_requirements"][:2]:
        requirement.update(commands=["just check ci"], canonical_recipe="just check ci")
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    lifecycle = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    dispatches = materialize_dispatches(
        {
            **lifecycle,
            "authorization": "review-only",
            "repository_root": str(SKILL_ROOT.parents[2]),
            "state_verification_command": "capture_scope.py --mode baseline",
            "artifact_store": str(tmp_path / "proof"),
        }
    )
    entries = {entry["node_id"]: entry for entry in dispatches["dispatches"]}
    first, second = plan.pre_review_validation_nodes
    assert entries[first]["dispatch"]["validation_unit"]["commands"] == ["just check ci"]
    ready_input = {**lifecycle, "current_source_state": lifecycle["source_state"]}
    _prepare_all_fixture_timing(dispatches)
    ready = next_ready_nodes(ready_input, journal_events=(), dispatch_set=dispatches)
    assert ready["ready_node_ids"] == [first]
    lanes = select_execution_lanes(
        {"preflight_blocked_nodes": [{"node_id": first, "reason": "Executor unavailable"}]},
        modes={node.node_id: node.mode for node in plan.actual_worker_nodes},
        entries=entries,
        ready=ready,
    )
    assert not lanes["worker_node_ids"]
    assert lanes["coordinator_node_id"] is None
    entry = entries[first]
    payload = {
        "schema_version": 4,
        "status": status,
        "limitations": ["Executor unavailable"] if status == "blocked" else [],
        "executions": []
        if status == "blocked"
        else [
            {
                "command": "just check ci",
                "working_directory": str(SKILL_ROOT.parents[2]),
                "executor": first,
                "result": status,
                "exit_code": 0 if status == "passed" else 1,
                "elapsed": "0.01s",
                "artifact_paths": [],
                "evidence": "Fixture outcome",
            }
        ],
    }
    content, metadata = _compile_timed_fixture(
        {"dispatch": {**entry["dispatch"], "before_state": lifecycle["source_state"], "after_state": lifecycle["source_state"]}, "payload": payload}
    )
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    journal = tmp_path / "execution.jsonl"
    append_journal_event(
        journal,
        lifecycle,
        JournalEventRequest(
            first,
            "blocked" if status == "blocked" else "accepted",
            source={key: entry[key] for key in ("artifact_path", "metadata_path")},
            reason="Executor unavailable" if status == "blocked" else None,
        ),
    )
    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    ready = next_ready_nodes(ready_input, journal_events=events, dispatch_set=dispatches)
    assert ready["ready_node_ids"] == ([second] if status == "passed" else [])
    if status == "passed":
        Path(entry["artifact_path"]).write_bytes(b"tampered success")
        with pytest.raises(ValueError, match="digest"):
            next_ready_nodes(ready_input, journal_events=events, dispatch_set=dispatches)
    else:
        with pytest.raises(ValueError, match="pre-review validation"):
            append_journal_event(journal, lifecycle, JournalEventRequest(second, "in-flight"))


def _cache_plan(first: Path, second: Path) -> dict[str, Any]:
    planning = _phase_plan()
    planning["pre_review_validation_requirement_ids"].append("remaining-check")
    for requirement in planning["validation_requirements"]:
        cache = second if requirement["requirement_id"] == "remaining-check" else first
        requirement.update(
            isolation_root=str(first.parent), allowed_artifacts=[{"path": str(cache), "kind": "cache", "repository_status": "outside-repository"}]
        )
    return planning


@pytest.mark.parametrize("layout", ["nested", "siblings"])
def test_planning_distinguishes_overlapping_cache_roots(tmp_path: Path, layout: str) -> None:
    first = tmp_path / "cache"
    second = first / "uv" if layout == "nested" else tmp_path / "cache-other"
    root = SKILL_ROOT.parents[2]
    plan = plan_from_document(_cache_plan(first, second), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)
    warnings = _planning_warnings(plan, root)
    for node in plan.pre_review_validation_nodes:
        assert any("separate private" in note and str(first) in note for note in warnings[node]) == (layout == "nested")


def _finish_cache_writer(entry: dict[str, Any], lifecycle: dict[str, Any], journal: Path, cache: Path) -> dict[Path, bytes]:
    """Model the first command's internal hard links and retain its accepted evidence."""
    dispatch = entry["dispatch"].copy()
    dispatch["workspace_before"] = capture_workspace_snapshot(dispatch)["records"]
    member = cache / "archive-v0" / "file"
    member.parent.mkdir()
    member.write_bytes(b"retained")
    (cache / "copy").hardlink_to(member)
    dispatch["workspace_after"] = capture_workspace_snapshot(dispatch)["records"]
    source = _compile_repair_fixture_entry({**entry, "dispatch": dispatch}, lifecycle, journal)
    receipt = Path(_fixture_launches(entry)[0]["receipt_path"])
    return {path: path.read_bytes() for path in (journal, receipt, *map(Path, source.values()))}


def test_second_validator_holds_newly_linked_cache_before_reservation(tmp_path: Path) -> None:
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    root = SKILL_ROOT.parents[2]
    plan = plan_from_document(_cache_plan(cache, cache), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)
    first, second = plan.pre_review_validation_nodes
    capture = {
        "repository_root": str(root),
        "scope_fingerprint": "scope",
        "captured_worktree_fingerprint": "worktree",
        "repository_state_fingerprint": "repository",
    }
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    request = {
        "plan": lifecycle["plan"],
        "repository_root": str(root),
        "cache_paths": [str(cache)],
        "command_policy": [{"command": command, "disposition": "allowed", "reason": "fixture"} for command in ("true", "just tests")],
        "execution_prerequisites": [
            {"node_id": node, "executables": [sys.executable], "native_available": True, "reason": "fixture"} for node in (first, second)
        ],
    }
    report = preflight_validation(request)
    assert report["status"] == "ready", report["units"]
    _prepare_all_fixture_timing(dispatches)
    entries = {entry["node_id"]: entry for entry in dispatches["dispatches"]}
    paths = {"dispatches": dispatch_file, "journal": tmp_path / "journal.jsonl", "current-capture": tmp_path / "capture.json"}
    paths["current-capture"].write_text(json.dumps(capture))
    initial = _run_schedule(tmp_path, paths, {**lifecycle, "worker_capacity": _capacity(0)}, "initial")
    assert initial["ready_node_ids"] == [first]
    saved = _finish_cache_writer(entries[first], lifecycle, paths["journal"], cache)
    continuation = json.loads(Path(initial["schedule_input_path"]).read_bytes())
    paths["dispatches"] = Path(initial["dispatches_path"])
    held = _run_schedule(tmp_path, paths, {**continuation, "worker_capacity": _capacity(0)}, "held")
    assert held["ready_node_ids"] == held["reserved_node_ids"] == []
    assert held["lifecycle"]["accepted_node_ids"] == [first]
    (hold,) = held["preflight_blocked_nodes"]
    assert hold["node_id"] == second
    assert "multiple hard links" in hold["reason"]
    assert str(cache) in hold["reason"]
    assert "Never move or clear user or shared caches" in hold["reason"]
    assert all(any("separate private" in note and str(cache) in note for note in unit["warnings"]) for unit in report["units"])
    member = cache / "archive-v0" / "file"
    assert (cache / "copy").samefile(member)
    assert member.read_bytes() == b"retained"
    assert not Path(_fixture_launches(entries[second])[0]["receipt_path"]).exists()
    assert all(path.read_bytes() == content for path, content in saved.items())

    retry = json.loads(Path(held["schedule_input_path"]).read_bytes())
    assert retry["preflight_blocked_nodes"] == [hold]
    paths["dispatches"] = Path(held["dispatches_path"])
    retry["preflight_blocked_nodes"] = []
    assert not _run_schedule(tmp_path, paths, retry, "unsafe")["ready_node_ids"]
    cache.rename(tmp_path / "archived")
    cache.mkdir()
    assert preflight_validation(request)["status"] == "ready"
    assert _run_schedule(tmp_path, paths, retry, "resumed")["ready_node_ids"] == [second]
    assert all(path.read_bytes() == content for path, content in saved.items())


def _ready(result: dict[str, Any]) -> dict[str, Any]:
    """Prepare worker timing and calculate phase eligibility from the persisted journal."""
    _prepare_all_fixture_timing(result["dispatch_set"])
    lifecycle = result["lifecycle_input"]
    events, _state, _head = read_execution_journal(
        Path(result["journal_path"]), plan=_graph_plan(lifecycle["plan"]), source_state=tuple(lifecycle["source_state"])
    )
    return next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=result["dispatch_set"])


@pytest.mark.parametrize("early", [False, True])
def test_returned_repair_lifecycle_supports_direct_python_continuation(tmp_path: Path, early: bool) -> None:
    request = _mutation_request(tmp_path)
    if early:
        request["planning_template"]["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    result = advance_after_mutation(request)
    lifecycle = result["lifecycle_input"]
    assert lifecycle == json.loads(Path(result["lifecycle_input_path"]).read_text())
    ready = _ready(result)
    node_id = ready["ready_node_ids"][0]
    append_journal_event(Path(result["journal_path"]), lifecycle, JournalEventRequest(node_id, "in-flight"))
    assert _ready(result)["lifecycle"]["in_flight_node_ids"] == [node_id]


@pytest.mark.parametrize(
    ("statuses", "known"),
    [
        ([], True),
        (["in-flight", "accepted"], True),
        (["accepted"], False),
        (["in-flight", "accepted", "invalidated", "accepted"], False),
        (["accepted", "invalidated", "in-flight", "accepted"], False),
        (["in-flight", "invalidated", "accepted"], False),
        (["in-flight", "accepted", "invalidated", "in-flight", "accepted"], False),
    ],
)
@pytest.mark.parametrize("lane", ["worker", "coordinator"])
def test_accounting_requires_complete_attempts_and_proven_executor_history(statuses: list[str], known: bool, lane: str) -> None:
    plan = plan_from_document(_phase_plan(), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    node_id = plan.pre_review_validation_nodes[0]
    events = tuple({"node_id": node_id, "status": status, "affected_node_ids": [node_id], "sequence": index + 1} for index, status in enumerate(statuses))
    accounting = phase_accounting(plan, events, {node_id: {"dispatch": {"execution_location": lane}}})[0]
    observed_starts = statuses.count("in-flight")
    assert accounting["journal_start_count"] == observed_starts
    assert accounting["result_record_count"] == statuses.count("accepted")
    assert accounting["worker_launch_count"] == (observed_starts * (lane == "worker") if known else None)
    assert accounting["coordinator_start_count"] == (observed_starts * (lane == "coordinator") if known else None)
    assert accounting["first_start_unix_ns"] is None
    assert accounting["last_result_unix_ns"] is None


def _run_early_check(result: dict[str, Any], tmp_path: Path) -> dict[str, str]:
    """Run and compile the first eligible validation and return its evidence paths."""
    lifecycle = result["lifecycle_input"]
    entry = _ready(result)["ready_dispatches"][0]
    dispatch = entry["dispatch"]
    journal = Path(result["journal_path"])
    append_journal_event(journal, lifecycle, JournalEventRequest(entry["node_id"], "in-flight"))
    before = capture_workspace_snapshot(dispatch)
    unit = dispatch["validation_unit"]
    command, elapsed = _run_fixture_launch(entry, 0)
    after = capture_workspace_snapshot(dispatch)
    status = "passed" if command.returncode == 0 else "failed"
    payload = {
        "schema_version": 4,
        "status": status,
        "limitations": [],
        "executions": [
            {
                "command": unit["commands"][0],
                "working_directory": unit["working_directories"][0],
                "executor": entry["node_id"],
                "result": status,
                "exit_code": command.returncode,
                "elapsed": elapsed,
                "artifact_paths": [],
                "evidence": " | ".join((command.stdout.decode() + command.stderr.decode()).splitlines()),
            }
        ],
    }
    if status == "failed":
        assert "E501" in payload["executions"][0]["evidence"]
        payload["failure_kind"] = "source"
    _publish_worker_bytes(entry, json.dumps(payload).encode())
    git = shutil.which("git")
    assert git is not None
    capture = _scope_data(git, Path(dispatch["repository_root"]), "baseline", None, ())
    assert capture == result["capture"]
    observations = _fixture_observations(entry, capture, {"before": before, "after": after})
    assert (
        main(
            [
                "compile-node",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--node-id",
                entry["node_id"],
                "--before-capture",
                observations["before"]["capture_path"],
                "--after-capture",
                observations["after"]["capture_path"],
                "--workspace-before",
                observations["before"]["workspace_path"],
                "--workspace-after",
                observations["after"]["workspace_path"],
                "--output",
                str(tmp_path / "compiled.json"),
            ]
        )
        == 0
    )
    return {key: entry[key] for key in ("artifact_path", "metadata_path")}


def _assert_blocked_by_lint(first: dict[str, Any]) -> None:
    assert not _ready(first)["ready_node_ids"]
    accounting = {item["stage"]: item for item in _ready(first)["phase_accounting"]}
    assert accounting["semantic-review"]["worker_launch_count"] == 0
    assert accounting["pre-review-validation"]["worker_launch_count"] == 1
    assert accounting["pre-review-validation"]["first_start_unix_ns"] <= accounting["pre-review-validation"]["last_result_unix_ns"]
    assert accounting["pre-review-validation"]["provider_cost_usd"] is None


def _source_followup(tmp_path: Path, request: dict[str, Any], first: dict[str, Any], source: dict[str, str]) -> None:
    record = json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"]
    retained = tmp_path / "repair.json"
    retained.write_text(json.dumps(first))
    request["verification_followup"] = {
        "previous_repair": {"path": str(retained), "digest": digest_bytes(retained.read_bytes())},
        "finding_evidence_id": record["evidence_id"],
        "reason": "Correct the lint diagnostic before review",
    }
    request.update(journal_path=first["journal_path"], dispatches_path=first["dispatches_path"])
    authorized = review_control(
        {
            **first["lifecycle_input"],
            "action": "begin-repair",
            "authorization": "review-and-fix",
            "verification_followup": request["verification_followup"],
            "artifact_store": str(tmp_path / "control"),
        },
        _control_args(tmp_path, first),
    )
    assert authorized["repair_epoch"] == 2
    assert authorized["permitted_paths"] == ["tool.py"]
    execution = record["executions"][-1]
    nested = {**execution, "working_directory": "src", "evidence": "tool.py:1: wrong file"}
    with pytest.raises(ValueError, match="early source diagnostic"):
        verify_followup_finding(first, request["verification_followup"], [{**record, "executions": [nested]}])
    nested["evidence"] = "../tool.py:1: repaired file"
    assert verify_followup_finding(first, request["verification_followup"], [{**record, "executions": [nested]}]) == ["tool.py"]
    for change in (
        {"failure_kind": "infrastructure"},
        {"observed_source_state": []},
        {"node_id": "later-check"},
        {"executions": [{**execution, "evidence": "state.rs:1: unrelated"}]},
        {"executions": [{**execution, "evidence": "tool.py:999: beyond source"}]},
    ):
        with pytest.raises(ValueError, match="early source diagnostic"):
            verify_followup_finding(first, request["verification_followup"], [{**record, **change}])


@pytest.mark.parametrize("followup", [False, True])
def test_repair_lint_failure_stops_fanout_then_new_source_reruns_once(tmp_path: Path, followup: bool) -> None:
    request = _mutation_request(tmp_path)
    if followup:
        original = advance_after_mutation(request)
        request.update(**original["lifecycle_input"], previous_capture=original["capture"], repair_epoch=2, authorization_before="review-and-fix")
    repository = Path(request["new_capture"]["repository_root"])
    source = repository / "tool.py"
    source.write_text("values = dict(" + ", ".join(f"key_{i}={i}" for i in range(20)) + ")\n")
    git = shutil.which("git")
    assert git is not None
    request["new_capture"] = _scope_data(git, repository, "baseline", None, ())
    request["changed_paths"] = ["tool.py"] if followup else ["state.rs", "tool.py"]
    command = shlex.join(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache", "--select", "E501", "--line-length", "88", "--output-format", "concise", "tool.py"]
    )
    template = request["planning_template"]
    template["validation_requirements"][0].update(commands=[command], canonical_recipe=command)
    template["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    template.update(concrete_change_target=True, change_target="repaired source")
    first = advance_after_mutation(request)
    ready = _ready(first)
    assert len(ready["ready_node_ids"]) == 1
    entries = {entry["node_id"]: entry for entry in first["dispatch_set"]["dispatches"]}
    modes = {node["node_id"]: node["mode"] for node in first["new_plan"]["actual_worker_nodes"]}
    assert "independent-review" in modes.values()
    lanes = select_execution_lanes({}, modes=modes, entries=entries, ready=ready)
    assert lanes["worker_node_ids"] == ready["ready_node_ids"]
    semantic = next(node_id for node_id, mode in modes.items() if mode == "audit")
    with pytest.raises(ValueError, match="pre-review validation"):
        append_journal_event(Path(first["journal_path"]), first["lifecycle_input"], JournalEventRequest(semantic, "in-flight"))
    failed_source = _run_early_check(first, tmp_path)
    _assert_blocked_by_lint(first)
    failed_bytes = Path(failed_source["artifact_path"]).read_bytes()
    if followup:
        _source_followup(tmp_path, request, first, failed_source)

    subprocess.run(  # noqa: S603 - formatter targets only this test's temporary source.
        [sys.executable, "-m", "ruff", "format", "--isolated", "--no-cache", "--line-length", "88", str(source)], check=True, capture_output=True
    )
    correction = {
        **request,
        **first["lifecycle_input"],
        "previous_capture": first["capture"],
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "repair_epoch": 2,
        "changed_paths": ["tool.py"],
        "sources": [failed_source],
    }
    if followup:
        with pytest.raises(ValueError, match="rerun the original pre-review validation"):
            advance_after_mutation({**correction, "planning_template": {**template, "pre_review_validation_requirement_ids": []}})
    second = advance_after_mutation(correction)
    assert not set(first["new_plan"]["pre_review_validation_nodes"]) & set(second["new_plan"]["pre_review_validation_nodes"])
    assert _ready(second)["ready_dispatches"][0]["result_contract"] == "compact-validation"
    passing_directory = tmp_path / "passing"
    passing_directory.mkdir()
    _run_early_check(second, passing_directory)
    assert _ready(second)["ready_node_ids"]
    assert all(entry["result_contract"] != "compact-validation" for entry in _ready(second)["ready_dispatches"])
    assert Path(failed_source["artifact_path"]).read_bytes() == failed_bytes
    # This fixture exercises the real lint and compile gates; semantic fixture
    # judgments are supplied separately and never execute validator commands.
    independent = next(entry for entry in second["dispatch_set"]["dispatches"] if entry["result_contract"] == "compact-independent-review")
    assert independent["node_id"] in _ready(second)["ready_node_ids"]


def test_early_success_is_final_evidence_and_unchanged_audit_reuse_survives(tmp_path: Path) -> None:
    request, unchanged, _source = _mutation_with_audit_source(tmp_path)
    request["planning_template"]["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    result = advance_after_mutation(request)
    assert unchanged["dispatch"]["evidence_id"] in result["reused_evidence_ids"]
    executions: list[str] = []
    for _ in range(result["new_plan"]["complete_node_count"] + 1):
        ready = _ready(result)
        if ready["complete"]:
            break
        assert ready["ready_dispatches"]
        for entry in ready["ready_dispatches"]:
            _compile_repair_fixture_entry(entry, result["lifecycle_input"], Path(result["journal_path"]))
            executions.append(entry["node_id"])
    assert _ready(result)["complete"]
    early = result["new_plan"]["pre_review_validation_nodes"][0]
    assert executions.count(early) == 1
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                result["lifecycle_input_path"],
                "--journal",
                result["journal_path"],
                "--dispatches",
                result["dispatches_path"],
                "--current-capture",
                result["capture_path"],
                "--output",
                str(tmp_path / "final.json"),
            ]
        )
        == 0
    )
    final = json.loads((tmp_path / "final.json").read_bytes())
    assert final["graph_proof_status"] == "complete"
    assert final["repository_validation_status"] == "passed"


def test_early_validation_unexpected_effects_do_not_release_barrier(tmp_path: Path) -> None:
    planning = _phase_plan()
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    effect = tmp_path / "unexpected.txt"
    units = tuple(
        replace(unit, expected_workspace_effects=(str(tmp_path / "approved.txt"),)) if unit.node_id in plan.pre_review_validation_nodes else unit
        for unit in plan.coalesced_validation_units
    )
    plan = replace(plan, coalesced_validation_units=units)
    lifecycle = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    dispatches = materialize_dispatches(
        {
            **lifecycle,
            "authorization": "review-only",
            "repository_root": str(SKILL_ROOT.parents[2]),
            "state_verification_command": "capture_scope.py --mode baseline",
            "artifact_store": str(tmp_path / "proof"),
        }
    )
    entry = dispatches["dispatches"][0]
    before = capture_workspace_snapshot(entry["dispatch"])
    effect.write_text("unapproved output")
    after = capture_workspace_snapshot(
        {**entry["dispatch"], "validation_unit": {**entry["dispatch"]["validation_unit"], "expected_workspace_effects": [str(effect)]}}
    )
    dispatch = {
        **entry["dispatch"],
        "before_state": lifecycle["source_state"],
        "after_state": lifecycle["source_state"],
        "workspace_before": before["records"],
        "workspace_after": after["records"],
    }
    with pytest.raises(ValueError, match="unexpected"):
        compile_validation(
            {"dispatch": dispatch, "payload": {"schema_version": 4, "status": "blocked", "limitations": ["unapproved output"], "executions": []}}
        )
    _prepare_all_fixture_timing(dispatches)
    ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=dispatches)
    assert ready["ready_node_ids"] == list(plan.pre_review_validation_nodes)


@pytest.mark.parametrize("in_flight", [False, True])
def test_metadata_resume_retains_audits_and_restarts_only_current_validation(tmp_path: Path, in_flight: bool) -> None:
    request = _mutation_request(tmp_path)
    request["planning_template"]["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    result = advance_after_mutation(request)
    lifecycle = json.loads(Path(result["lifecycle_input_path"]).read_text())
    journal = Path(result["journal_path"])
    validator = _ready(result)["ready_dispatches"][0]
    append_journal_event(journal, lifecycle, JournalEventRequest(validator["node_id"], "in-flight"))
    _compile_repair_fixture_entry(validator, lifecycle, journal)
    audit = next(entry for entry in _ready(result)["ready_dispatches"] if entry["dispatch"].get("mode") == "audit")
    if in_flight:
        append_journal_event(journal, lifecycle, JournalEventRequest(audit["node_id"], "in-flight"))
    else:
        _compile_repair_fixture_entry(audit, lifecycle, journal)
    git = shutil.which("git")
    assert git is not None
    repository = Path(result["capture"]["repository_root"])
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    resumed = resume_after_external_metadata(
        {
            **lifecycle,
            "previous_capture": result["capture"],
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": str(journal),
            "dispatches_path": result["dispatches_path"],
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    assert audit["node_id"] in resumed["preserved_node_ids"]
    resumed_lifecycle = json.loads(Path(resumed["lifecycle_input_path"]).read_text())
    events, _state, _head = read_execution_journal(
        Path(resumed["journal_path"]), plan=_graph_plan(resumed_lifecycle["plan"]), source_state=tuple(lifecycle["source_state"])
    )
    _prepare_all_fixture_timing(resumed["dispatch_set"])
    ready = next_ready_nodes(
        {**resumed_lifecycle, "current_source_state": resumed["current_source_state"]}, journal_events=events, dispatch_set=resumed["dispatch_set"]
    )
    assert ready["ready_node_ids"] == [validator["node_id"]]
    accounting = ready["phase_accounting"][0]
    assert accounting["journal_start_count"] == 1
    assert accounting["worker_launch_count"] is None
    assert accounting["coordinator_start_count"] is None
    _run_test_git(git, "-C", str(repository), "restore", "--staged", "state.rs")
    resumed_again = resume_after_external_metadata(
        {
            **resumed_lifecycle,
            "previous_capture": json.loads(Path(resumed["capture_path"]).read_text()),
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": resumed["journal_path"],
            "dispatches_path": resumed["dispatches_path"],
            "artifact_store": str(tmp_path / "resumed-again"),
        }
    )
    assert audit["node_id"] in resumed_again["preserved_node_ids"]
    if in_flight:
        current = {**resumed_again["lifecycle_input"], "current_source_state": resumed_again["current_source_state"]}
        current_audit = next(entry for entry in resumed_again["dispatch_set"]["dispatches"] if entry["node_id"] == audit["node_id"])
        _compile_repair_fixture_entry(current_audit, current, Path(resumed_again["journal_path"]))


def test_successful_early_evidence_is_stale_after_content_mutation(tmp_path: Path) -> None:
    request = _mutation_request(tmp_path)
    request["planning_template"]["pre_review_validation_requirement_ids"] = ["baseline-validation"]
    result = advance_after_mutation(request)
    lifecycle = json.loads(Path(result["lifecycle_input_path"]).read_text())
    early = _ready(result)["ready_dispatches"][0]
    source = _compile_repair_fixture_entry(early, lifecycle, Path(result["journal_path"]))
    assert early["node_id"] not in _ready(result)["ready_node_ids"]
    git = shutil.which("git")
    assert git is not None
    repository = Path(result["capture"]["repository_root"])
    (repository / "tool.py").write_text("value = 3\n")
    capture = _scope_data(git, repository, "baseline", None, ())
    with pytest.raises(ValueError, match="current recapture differs"):
        next_ready_nodes(
            {
                **lifecycle,
                "current_source_state": [capture[field] for field in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")],
            },
            journal_events=(),
            dispatch_set=result["dispatch_set"],
        )
    second = advance_after_mutation(
        {
            **request,
            **lifecycle,
            "previous_capture": result["capture"],
            "new_capture": capture,
            "sources": [source],
            "repair_epoch": 2,
            "changed_paths": ["tool.py"],
        }
    )
    assert early["dispatch"]["evidence_id"] in second["stale_evidence_ids"]
    assert _ready(second)["ready_node_ids"] == list(second["new_plan"]["pre_review_validation_nodes"])


def test_followup_uses_inspected_location_and_excludes_inherited_findings(tmp_path: Path) -> None:
    capture = {"repository_root": str(tmp_path), "scope_fingerprint": "s", "captured_worktree_fingerprint": "w", "repository_state_fingerprint": "r"}
    request = {"finding_evidence_id": "review:one"}
    record = {"mode": "audit", "evidence_id": "review:one", "status": "completed", "observed_source_state": ["s", "w", "r"]}
    for path, location in (("state.rs", "`state.rs:1`"), ("state.rs", f"{tmp_path}/state.rs:2-4"), ("a:b.rs", "a:b.rs:3")):
        previous = {"capture": capture, "repair_epoch": {"changed_paths": [path]}}
        current = {**record, "files_inspected": [path], "findings": [{"location": location}]}
        assert verify_followup_finding(previous, request, [current]) == [path]
        command_only = {**current, "files_inspected": [], "commands_executed": [f"cat -- {path}"]}
        assert verify_followup_finding(previous, request, [command_only]) == [path]
        with pytest.raises(ValueError, match="current completed review"):
            verify_followup_finding(previous, request, [{**command_only, "scope_limitations": [{"path": path}]}])
        inherited = {**current, "findings": [{"location": location, "source_findings": ["prior"]}]}
        with pytest.raises(ValueError, match="current completed review"):
            verify_followup_finding(previous, request, [inherited])
