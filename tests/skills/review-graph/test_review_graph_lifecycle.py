"""Repairs converge, pending CI does not fan out, and stopped work stays stopped."""

import json
import shutil
from argparse import Namespace
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_lifecycle import ReviewLifecycle, lifecycle_from_document
from review_graph_plan import graph_plan_digest, plan_from_document
from review_graph_reuse import snapshot_fingerprint, source_snapshot
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _materialize, _prepare_all_fixture_timing, _run_test_git, _sparse_plan
from test_support_review_graph_evidence import _payload, _save
from test_support_review_graph_handoffs import _commit_fixture
from test_support_review_graph_lifecycle import (
    _baseline_mutation_fixture,
    _control_args,
    _control_cli,
    _control_fixture,
    _mutation_with_audit_source,
    _two_repairs,
)


def _history_document() -> dict[str, Any]:
    """Build lifecycle history with completed repairs and an authorized budget extension."""
    return {
        "repair_budget": 3,
        "repairs_completed": 2,
        "budget_extensions": [{"additional_epochs": 1, "user_authorization": "One more repair batch."}],
        "comprehensive_restarts": [
            {
                "trigger": "explicit-user-request",
                "evidence": "Review the complete source again.",
                "targeted_verification_insufficient": "The user requests exhaustive reinspection.",
            }
        ],
        "stop_reason": None,
        "run_control": None,
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"repair_budget": 100},
        {"repairs_completed": -1},
        {"repairs_completed": True},
        {"repairs_completed": 3},
        {"budget_extensions": []},
        {"comprehensive_restarts": []},
        {"stop_reason": " "},
        {"run_control": {}},
        {"interleaved_repair_epochs": [1]},
        {"interleaved_repair_epochs": (True,)},
        {"repairs_completed": 2, "interleaved_repair_epochs": (2, 1)},
    ],
)
def test_direct_lifecycle_construction_preserves_parsed_invariants(fields: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError)):
        ReviewLifecycle(**fields)
    with pytest.raises((TypeError, ValueError)):
        replace(ReviewLifecycle(), **fields)


@pytest.mark.parametrize("invalid", [[], None, 42, "broken"])
def test_restart_document_rejects_non_fingerprints_consistently(invalid: object) -> None:
    raw = _history_document()
    raw["comprehensive_restarts"][0].update(previous_repository_state=invalid, replacement_repository_state="b" * 64)
    with pytest.raises(ValueError, match="comprehensive restart requires"):
        lifecycle_from_document(raw)


def test_parsed_history_is_detached_and_keeps_the_plan_identity() -> None:
    raw = _history_document()
    expected = {**deepcopy(raw), "interleaved_repair_epochs": []}
    lifecycle = lifecycle_from_document(raw)
    plan = replace(_sparse_plan(), review_lifecycle=lifecycle)
    original_digest = graph_plan_digest(plan)
    assert json.loads(json.dumps(asdict(lifecycle))) == expected

    raw["budget_extensions"][0].update(additional_epochs=100, user_authorization="")
    raw["budget_extensions"].append({"additional_epochs": 10, "user_authorization": "Unreviewed extension"})
    raw["comprehensive_restarts"][0].update(trigger="pending-ci", evidence="", targeted_verification_insufficient="")
    raw["comprehensive_restarts"].clear()
    serialized = asdict(lifecycle)
    serialized["budget_extensions"][0]["additional_epochs"] = 200
    serialized["comprehensive_restarts"][0]["trigger"] = "incomplete-proof"

    assert json.loads(json.dumps(asdict(lifecycle))) == expected
    assert lifecycle_from_document(asdict(lifecycle)) == lifecycle
    assert graph_plan_digest(plan) == original_digest


@pytest.mark.parametrize(
    ("history_field", "entry_field", "replacement"),
    [
        ("budget_extensions", "additional_epochs", 100),
        ("budget_extensions", "user_authorization", ""),
        ("comprehensive_restarts", "trigger", "pending-ci"),
        ("comprehensive_restarts", "evidence", ""),
        ("comprehensive_restarts", "targeted_verification_insufficient", ""),
    ],
)
def test_lifecycle_history_entries_reject_mutation(history_field: str, entry_field: str, replacement: int | str) -> None:
    lifecycle = lifecycle_from_document(_history_document())
    plan = replace(_sparse_plan(), review_lifecycle=lifecycle)
    original_digest = graph_plan_digest(plan)
    with pytest.raises(FrozenInstanceError):
        setattr(getattr(lifecycle, history_field)[0], entry_field, replacement)
    assert lifecycle_from_document(asdict(lifecycle)) == lifecycle
    assert graph_plan_digest(plan) == original_digest


def test_optional_finding_cascade_stops_before_third_source_batch(tmp_path: Path) -> None:
    result, args = _two_repairs(tmp_path)
    lifecycle = result["lifecycle_input"]
    audit = next(entry for entry in result["dispatch_set"]["dispatches"] if entry["dispatch"]["mode"] == "audit")
    payload = _payload(audit["dispatch"]["owned_paths"], dispatch=audit["dispatch"])
    payload.update(
        status="completed",
        findings=[
            {
                "severity": "P3",
                "location": audit["dispatch"]["owned_paths"][0] + ":1",
                "summary": "Additional optional cleanup",
                "evidence": "Verification discovered a low-priority naming improvement",
                "remediation": "Rename the local value",
            }
        ],
    )
    source = _save(audit, lifecycle, args.journal, payload)
    original = {path: Path(path).read_bytes() for path in source.values()}
    request = {**lifecycle, "action": "begin-repair", "authorization": "review-and-fix", "artifact_store": str(tmp_path / "control")}
    stopped = runtime.review_control(request, args)
    assert stopped["status"] == "stopped"
    assert stopped["stop_reason"].startswith("repair-budget-exhausted")
    assert stopped["remaining_findings"][0]["findings"][0]["severity"] == "P3"
    assert stopped["incomplete_node_ids"]
    assert stopped["graph_proof_status"] == "partial"
    assert all(Path(path).read_bytes() == content for path, content in original.items())
    assert args.journal.with_name(args.journal.name + ".stop.json").is_file()
    with pytest.raises(ValueError, match="review stopped"):
        runtime.review_control(request, args)
    plan = runtime._graph_plan(stopped["lifecycle_input"]["plan"])
    events, _state, _head = runtime.read_execution_journal(Path(stopped["journal_path"]), plan=plan, source_state=tuple(lifecycle["source_state"]))
    ready = runtime.next_ready_nodes(
        {**stopped["lifecycle_input"], "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=stopped["dispatch_set"]
    )
    assert ready["ready_dispatches"] == []
    assert not ready["complete"]
    extended = runtime.review_control(
        {
            **stopped["lifecycle_input"],
            "action": "extend-budget",
            "additional_epochs": 1,
            "user_authorization": "Fix that deferred optional finding; one more batch.",
            "artifact_store": str(tmp_path / "extension"),
        },
        _control_args(tmp_path, stopped),
    )
    for current in (result, extended):
        plan = current["lifecycle_input"]["plan"]
        assert plan["delivery_profile"] == "routine"
        assert plan["independent_review_after_audits"]
    assert extended["review_lifecycle"]["repairs_completed"] == 2
    assert extended["review_lifecycle"]["repair_budget"] == 3
    authorized = runtime.review_control(
        {**extended["lifecycle_input"], "action": "begin-repair", "authorization": "review-and-fix", "artifact_store": str(tmp_path / "next-control")},
        _control_args(tmp_path, extended),
    )
    assert authorized["repair_epoch"] == 3


@pytest.mark.parametrize("ordinal", [0, 1, 4, True])
def test_epoch_number_cannot_reset_skip_or_coerce_budget(ordinal: int) -> None:
    with pytest.raises(ValueError, match="consecutive"):
        ReviewLifecycle(repairs_completed=2).next_repair(ordinal)


def test_mutation_transition_cannot_bypass_exhausted_budget(tmp_path: Path) -> None:
    result, _args = _two_repairs(tmp_path)
    request: dict[str, Any] = {
        **result["lifecycle_input"],
        "previous_capture": result["capture"],
        "new_capture": {**result["capture"], "scope_fingerprint": "changed"},
        "planning_template": {},
        "authorization_before": "review-and-fix",
        "authorization_after": "review-and-fix",
        "repair_epoch": 3,
        "artifact_store": str(tmp_path / "exhausted"),
    }
    binding = runtime._graph_plan(request["plan"]).review_lifecycle.run_control
    assert binding is not None
    user, budget = runtime.control_marker_paths(binding)
    with pytest.raises(ValueError, match="shared control markers"):
        runtime.advance_after_mutation({**request, "artifact_store": str(user)})
    assert not user.exists()
    assert not budget.exists()
    stopped = runtime.advance_after_mutation(request)
    assert stopped["status"] == "stopped"
    assert stopped["graph_proof_status"] == "partial"
    assert Path(stopped["stop_path"]).is_file()
    assert not (tmp_path / "exhausted" / "repair-epoch-003").exists()


@pytest.mark.parametrize("conflict", ["sidecar", "output", "receipt", "precommit"])
def test_exhausted_mutation_recovers_committed_receipt(tmp_path: Path, capsys: pytest.CaptureFixture[str], conflict: str) -> None:
    result, args = _two_repairs(tmp_path)
    store = tmp_path / "stop"
    receipt = store / "repair-budget-exhausted.json"
    request: dict[str, Any] = {
        **result["lifecycle_input"],
        "previous_capture": result["capture"],
        "new_capture": {**result["capture"], "scope_fingerprint": "changed"},
        "planning_template": {},
        "changed_paths": ["tool.py"],
        "state_verification_command": "capture_scope.py --mode baseline",
        "authorization_before": "review-and-fix",
        "authorization_after": "review-and-fix",
        "repair_epoch": 3,
        "artifact_store": str(store),
    }
    output = tmp_path / "result.json"
    binding = lifecycle_from_document(request["plan"]["review_lifecycle"]).run_control
    assert binding is not None
    marker = runtime.control_marker_paths(binding)[1]
    if conflict == "sidecar":
        request.update(journal_path=str(args.journal), dispatches_path=str(args.dispatches))
        runtime._journal_stop_path(args.journal).write_bytes(b"unrelated")
    elif conflict == "receipt":
        output = receipt
    elif conflict == "output":
        output.write_bytes(b"unrelated")
    else:
        store.mkdir()
        receipt.write_bytes(b"unrelated")
        with pytest.raises(ValueError, match=r"different|overwrite|exist"):
            runtime.advance_after_mutation(request)
        assert receipt.read_bytes() == b"unrelated"
        assert not marker.exists()
        assert runtime._review_stop_reason(request) is None
        receipt.unlink()
    path = tmp_path / "mutation.json"
    path.write_text(json.dumps(request))
    command = ["advance-after-mutation", "--input", str(path), "--output"]
    if conflict in {"output", "receipt"}:
        assert runtime.main([*command, str(output)]) == 2
        assert str(receipt) in capsys.readouterr().err
        if conflict == "output":
            assert output.read_bytes() == b"unrelated"
        output = tmp_path / "recovered.json"
    assert runtime.main([*command, str(output)]) == 0
    stopped = json.loads(output.read_bytes())
    assert stopped == json.loads(receipt.read_bytes())["result"]
    assert json.loads(marker.read_bytes())["result_path"] == str(receipt)
    if conflict == "sidecar":
        assert runtime._journal_stop_path(args.journal).read_bytes() == b"unrelated"
    extended = runtime.review_control(
        {
            **stopped["lifecycle_input"],
            "action": "extend-budget",
            "additional_epochs": 1,
            "user_authorization": "One more batch",
            "artifact_store": str(tmp_path / "extension"),
        },
        args,
    )
    assert extended["review_lifecycle"]["repair_budget"] == 3
    assert runtime._review_stop_reason(extended["lifecycle_input"]) is None


def test_user_stop_returns_active_cancellations_and_never_restarts_workers(tmp_path: Path) -> None:
    _git, _repository, _template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, entries, dispatches = _materialize(tmp_path, capture, plan)
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(capture))
    args = Namespace(journal=tmp_path / "execution.jsonl", dispatches=dispatches, current_capture=capture_path, output=tmp_path / "stop.json")
    ready = runtime.next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=entries)
    active = ready["ready_node_ids"][:2]
    for node_id in active:
        runtime.append_journal_event(args.journal, lifecycle, runtime.JournalEventRequest(node_id, "in-flight"))
    stopped = runtime.review_control({**lifecycle, "action": "stop", "reason": "Stop spending tokens now.", "artifact_store": str(tmp_path / "stop")}, args)
    assert stopped["cancel_node_ids"] == sorted(active)
    assert stopped["graph_proof_status"] == "partial"
    for current, current_args in ((lifecycle, args), (stopped["lifecycle_input"], _control_args(tmp_path, stopped))):
        with pytest.raises(ValueError, match="review stopped"):
            runtime.append_journal_event(current_args.journal, current, runtime.JournalEventRequest(ready["ready_node_ids"][-1], "in-flight"))
        with pytest.raises(ValueError, match="review stopped"):
            runtime.fallback_to_coordinator(
                {**current, "worker_created": False, "node_id": ready["ready_node_ids"][-1], "artifact_store": str(tmp_path / "fallback")}, current_args
            )
        schedule = runtime.schedule_ready(
            {
                **current,
                "artifact_store": str(tmp_path / "schedule"),
                "worker_capacity": {"active_workers": 0, "concurrent_worker_limit": 4, "source": "fixture"},
            },
            current_args,
        )
        assert schedule["ready_dispatches"] == []
        assert not schedule["complete"]
    proof = runtime.finalize_proof({**stopped["lifecycle_input"], "current_source_state": lifecycle["source_state"], "sources": []})
    assert proof["graph_proof_status"] != "complete"
    assert any("user-stop" in blocker for blocker in proof["blockers"])
    with pytest.raises(ValueError, match="user-stop"):
        runtime.review_control(
            {
                **stopped["lifecycle_input"],
                "action": "extend-budget",
                "additional_epochs": 1,
                "user_authorization": "One more repair",
                "artifact_store": str(tmp_path / "extension"),
            },
            _control_args(tmp_path, stopped),
        )


def test_branch_handoff_waits_for_exact_commit_ci_without_audit_fanout(tmp_path: Path) -> None:
    request, _entries, _sources = _commit_fixture(tmp_path, mode="branch")
    result = runtime.resume_after_authorized_commit(request)
    assert request["previous_capture"]["merge_base"] != request["previous_capture"]["head"]
    lifecycle = {**result["lifecycle_input"], "current_source_state": result["current_source_state"]}
    plan = runtime._graph_plan(lifecycle["plan"])
    _prepare_all_fixture_timing(result["dispatch_set"])
    events, _state, _head = runtime.read_execution_journal(Path(result["journal_path"]), plan=plan, source_state=tuple(lifecycle["source_state"]))
    ready = runtime.next_ready_nodes(lifecycle, journal_events=events, dispatch_set=result["dispatch_set"])
    assert ready["ready_node_ids"] == list(request["native_ci"])
    assert all(entry["dispatch"]["mode"] == "validation" for entry in ready["ready_dispatches"])
    assert not ready["complete"]


@pytest.mark.parametrize("trigger", ["pending-ci", "incomplete-proof", "published-fixes"])
def test_bookkeeping_cannot_authorize_comprehensive_restart(tmp_path: Path, trigger: str) -> None:
    result, args = _two_repairs(tmp_path)
    request = {
        **result["lifecycle_input"],
        "action": "authorize-restart",
        "restart_trigger": {"trigger": trigger, "evidence": "No new confirmed defect", "targeted_verification_insufficient": "Finish bookkeeping"},
        "artifact_store": str(tmp_path / "restart"),
    }
    with pytest.raises(ValueError, match="schema"):
        runtime.review_control(request, args)
    assert not (tmp_path / "restart").exists()


def test_explicit_restart_and_extension_preserve_run_wide_limits(tmp_path: Path) -> None:
    result, args = _two_repairs(tmp_path)
    request = {
        **result["lifecycle_input"],
        "action": "authorize-restart",
        "restart_trigger": {
            "trigger": "explicit-user-request",
            "evidence": "Run another full review of this source.",
            "targeted_verification_insufficient": "User requests exhaustive reinspection.",
        },
        "artifact_store": str(tmp_path / "restart"),
    }
    authorized = runtime.review_control(request, args)
    assert authorized["review_lifecycle"]["repairs_completed"] == 2
    assert authorized["review_lifecycle"]["repair_budget"] == 2
    assert len(authorized["review_lifecycle"]["comprehensive_restarts"]) == 1
    assert "ready_dispatches" not in authorized
    damaged = deepcopy(authorized["review_lifecycle"])
    damaged["repair_budget"] = 20
    with pytest.raises(ValueError, match="extension history"):
        lifecycle_from_document(damaged)
    assert lifecycle_from_document(asdict(ReviewLifecycle())).repair_budget == 2


def test_planner_cannot_restart_an_existing_run_without_a_trigger() -> None:
    lifecycle = asdict(ReviewLifecycle(repairs_completed=1))
    with pytest.raises(ValueError, match="existing review lifecycle"):
        plan_from_document({"review_lifecycle": lifecycle})
    with pytest.raises(ValueError, match="recorded concrete trigger"):
        plan_from_document({"review_lifecycle": lifecycle, "planning_purpose": "comprehensive-restart"})
    lifecycle["stop_reason"] = "user-stop: enough"
    with pytest.raises(ValueError, match="review stopped"):
        plan_from_document({"review_lifecycle": lifecycle, "planning_purpose": "repair-verification"})


def test_review_control_cli_publishes_cancellation_receipt(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result, args = _two_repairs(tmp_path)
    request = {**result["lifecycle_input"], "action": "stop", "reason": "Stop now", "artifact_store": str(tmp_path / "control")}
    input_path = tmp_path / "request.json"
    input_path.write_text(json.dumps(request))
    assert (
        runtime.main(
            [
                "review-control",
                "--input",
                str(input_path),
                "--journal",
                str(args.journal),
                "--dispatches",
                str(args.dispatches),
                "--current-capture",
                str(args.current_capture),
                "--output",
                str(args.output),
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "stopped"
    assert receipt["graph_proof_status"] == "partial"
    assert receipt["stop_reason"] == "user-stop: Stop now"
    assert receipt["incomplete_node_ids"]
    assert Path(receipt["continuation"]["path"]).is_file()


@pytest.mark.parametrize("rehash", [False, True])
def test_control_rejects_substituted_capture_root_before_writes(tmp_path: Path, rehash: bool) -> None:
    request, args, repository = _control_fixture(tmp_path)
    capture = json.loads(args.current_capture.read_bytes())
    capture["repository_root"] = str(tmp_path / "unrelated-repository")
    if rehash:
        capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    args.current_capture.write_text(json.dumps(capture))
    request["artifact_store"] = str(repository / "control-artifacts")
    original_journal = args.journal.read_bytes()
    with pytest.raises(ValueError, match=r"snapshot|repository_root"):
        runtime.review_control(request, args)
    assert args.journal.read_bytes() == original_journal
    assert not (repository / "control-artifacts").exists()
    assert not args.journal.with_name(args.journal.name + ".stop.json").exists()


@pytest.mark.parametrize("destination", ["store", "journal", "result", "marker", "lock"])
def test_control_rejects_repository_write_destinations_before_mutation(tmp_path: Path, destination: str) -> None:
    request, args, repository = _control_fixture(tmp_path)
    target = repository / "unexpected-control-artifact"
    if destination == "store":
        request["artifact_store"] = str(target)
    elif destination in {"journal", "result"}:
        setattr(args, "journal" if destination == "journal" else "output", target)
    else:
        suffix = ".stop.json" if destination == "marker" else ".lock"
        alias = args.journal.with_name(args.journal.name + suffix)
        alias.unlink(missing_ok=True)
        alias.symlink_to(target)
    with pytest.raises(ValueError, match=r"outside .*repository|regular non-symlink"):
        runtime.review_control(request, args)
    assert not target.exists()
    assert not Path(request["artifact_store"]).exists()


@pytest.mark.parametrize("destination", ["user", "budget", "extension"])
def test_control_output_reserves_shared_markers(tmp_path: Path, destination: str) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    binding = runtime._graph_plan(request["plan"]).review_lifecycle.run_control
    assert binding is not None
    user, budget = runtime.control_marker_paths(binding)
    extension = Path(binding.generation.path).with_suffix(".extension.json")
    output = {"user": user, "budget": budget, "extension": extension}[destination]
    with pytest.raises(ValueError, match="control"):
        runtime.review_control(request, args, operation_output_path=output)
    assert not any(path.exists() for path in (user, budget, extension))
    assert runtime.review_control(request, args, operation_output_path=args.output)["status"] == "stopped"


@pytest.mark.parametrize("destination", ["materialize-store", "materialize-result", "schedule-store", "schedule-result", "schedule-replacement"])
def test_publication_rejects_control_collisions_before_writing(tmp_path: Path, destination: str) -> None:
    _git, repository, _template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, _entries, dispatches = _materialize(tmp_path, capture, plan)
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    binding = plan.review_lifecycle.run_control
    assert binding is not None
    user, _budget = runtime.control_marker_paths(binding)
    alias = tmp_path / "alias"
    alias.symlink_to(user.parent, target_is_directory=True)
    marker = alias / user.name
    store = marker if destination.endswith("-store") else tmp_path / "new"
    output = marker / "result.json" if destination.endswith("-result") else tmp_path / "result.json"
    if destination == "schedule-replacement":
        output = alias / runtime._audit_replacement_marker(plan).name
    args = Namespace(journal=tmp_path / "execution.jsonl", dispatches=dispatches, current_capture=capture_path, output=output)
    request = {**lifecycle, "artifact_store": str(store)}
    if destination.startswith("materialize"):
        request.update(repository_root=str(repository), authorization="review-only", state_verification_command="capture_scope.py --mode baseline")
        with pytest.raises(ValueError, match="shared control markers"):
            runtime.materialize_dispatches(request, operation_output_path=output)
    else:
        capacity = {"source": "test", "concurrent_worker_limit": 3, "active_workers": 0}
        with pytest.raises(ValueError, match="shared control markers"):
            runtime.schedule_ready({**request, "worker_capacity": capacity}, args)
    assert not user.exists()
    assert not output.exists()
    assert not store.exists()
    args.output = tmp_path / "stop.json"
    stop = {**lifecycle, "action": "stop", "reason": "Finish this review.", "artifact_store": str(tmp_path)}
    with pytest.raises(ValueError, match="outside the reviewed repository"):
        runtime.review_control(stop, args, operation_output_path=args.output)
    stop["artifact_store"] = str(tmp_path / "control")
    assert runtime.review_control(stop, args, operation_output_path=args.output)["status"] == "stopped"
    assert user.is_file()


def test_control_store_reserves_shared_stop_marker(tmp_path: Path) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    binding = runtime._graph_plan(request["plan"]).review_lifecycle.run_control
    assert binding is not None
    user, _budget = runtime.control_marker_paths(binding)
    with pytest.raises(ValueError, match="control"):
        runtime.review_control({**request, "artifact_store": str(user)}, args)
    assert not user.exists()
    assert runtime.review_control(request, args)["status"] == "stopped"


def test_control_stop_accepts_verified_changed_source_and_preserves_direct_api_output(tmp_path: Path) -> None:
    request, args, repository = _control_fixture(tmp_path)
    (repository / "tool.py").write_text("value = 99\n")
    git = shutil.which("git")
    assert git is not None
    capture = _scope_data(git, repository, "baseline", None, ())
    assert source_snapshot(capture).source_state != tuple(request["source_state"])
    args.current_capture.write_text(json.dumps(capture))
    args.output.write_text("Caller-owned direct API output.\n")
    result = runtime.review_control(request, args)
    assert result["status"] == "stopped"
    assert result["cancel_node_ids"]
    assert args.output.read_text() == "Caller-owned direct API output.\n"
    assert source_snapshot(json.loads(Path(result["current_capture_path"]).read_bytes())) == source_snapshot(capture)


@pytest.mark.parametrize("failure", ["existing-result", "missing-parent", "store-publication", "marker-publication"])
def test_control_cli_publication_failure_preserves_state_and_allows_corrected_retry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    binding = runtime._graph_plan(request["plan"]).review_lifecycle.run_control
    assert binding is not None
    marker = runtime.control_marker_paths(binding)[0]
    original_journal = args.journal.read_bytes()
    if failure == "existing-result":
        args.output.write_text("Keep the earlier result.\n")
    elif failure == "missing-parent":
        args.output = tmp_path / "missing" / "result.json"
    elif failure == "store-publication":

        def refuse_store(*_args: Any, **_kwargs: Any) -> bool:
            msg = "store publication failed"
            raise OSError(msg)

        monkeypatch.setattr(runtime, "_publish_materialized_writes", refuse_store)
    else:
        write = runtime._write_bytes_atomically_once

        def refuse_marker(path: Path, content: bytes, **kwargs: Any) -> bool:
            """Fail just the control marker write while preserving ordinary writes for the retry scenario."""
            if path == marker:
                msg = "marker publication failed"
                raise OSError(msg)
            return write(path, content, **kwargs)

        monkeypatch.setattr(runtime, "_write_bytes_atomically_once", refuse_marker)
    assert _control_cli(request, args, tmp_path) == 2
    failed = capsys.readouterr()
    assert failed.err
    assert not failed.out
    assert args.journal.read_bytes() == original_journal
    assert not marker.exists()
    assert not tuple(Path(request["artifact_store"]).glob("control-*"))
    if failure == "existing-result":
        assert args.output.read_text() == "Keep the earlier result.\n"
    else:
        assert not args.output.exists()
    monkeypatch.undo()
    args.output = tmp_path / "corrected-result.json"
    assert _control_cli(request, args, tmp_path) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "stopped"
    assert receipt["cancel_node_ids"]
    assert receipt["control_result"]["path"].endswith("/result.json")


def test_identical_cli_stop_retrieves_original_cancellations_with_new_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request, args, _repository = _control_fixture(tmp_path)
    assert _control_cli(request, args, tmp_path) == 0
    first = json.loads(capsys.readouterr().out)
    result_bytes = args.output.read_bytes()
    marker = args.journal.with_name(args.journal.name + ".stop.json")
    marker_bytes = marker.read_bytes()
    args.output = tmp_path / "recovered-result.json"
    assert _control_cli(request, args, tmp_path) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["cancel_node_ids"] == first["cancel_node_ids"]
    assert second["control_result"] == first["control_result"]
    assert args.output.read_bytes() == result_bytes
    assert marker.read_bytes() == marker_bytes
    assert _control_cli({**request, "reason": "Different stop request"}, args, tmp_path) == 2
    assert "review stopped" in capsys.readouterr().err
    assert args.output.read_bytes() == result_bytes


def test_requested_restart_binds_superseded_and_fresh_source(tmp_path: Path) -> None:
    result, args = _two_repairs(tmp_path)
    capture = json.loads(args.current_capture.read_bytes())
    root = Path(capture["repository_root"])
    git = shutil.which("git")
    assert git is not None
    (root / "LICENSE").unlink()
    _run_test_git(git, "-C", str(root), "add", "LICENSE")
    (root / "tool.py").write_text("value = 99\n")
    replacement = _scope_data(git, root, "baseline", None, ())
    args.current_capture = tmp_path / "fresh.json"
    args.current_capture.write_text(json.dumps(replacement))
    request = {
        **result["lifecycle_input"],
        "action": "authorize-restart",
        "artifact_store": str(tmp_path / "restart"),
        "restart_trigger": {
            "trigger": "explicit-user-request",
            "evidence": "Inspect the corrected source afresh.",
            "targeted_verification_insufficient": "Full reinspection requested.",
        },
    }
    authorized = runtime.review_control(request, args)
    policy = authorized["review_lifecycle"]
    assert policy["repairs_completed"] == policy["repair_budget"] == 2
    restart = policy["comprehensive_restarts"][-1]
    assert restart["previous_repository_state"] == capture["repository_state_fingerprint"]
    assert restart["replacement_repository_state"] == replacement["repository_state_fingerprint"]
    assert policy == asdict(lifecycle_from_document(policy))
    assert json.loads(Path(authorized["current_capture_path"]).read_bytes()) == replacement
    template = {**result["fixture_planning_template"], **authorized["restart_planning"]}
    fresh = plan_from_document(bootstrap_document(replacement, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)
    assert fresh.dispatch_allowed, fresh.blockers
    destination = tmp_path / "fresh"
    destination.mkdir()
    _, dispatches, _ = _materialize(destination, replacement, fresh)
    assert dispatches["dispatches"]
    for entry in dispatches["dispatches"]:
        assert entry["dispatch"]["source_state"] == list(source_snapshot(replacement).source_state)
        assert not entry["dispatch"].get("coverage_reuse")
    with pytest.raises(ValueError, match="authorized replacement capture"):
        plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=root)


def test_source_restart_loads_reused_evidence_after_instruction_change(tmp_path: Path) -> None:
    mutation, _, source = _mutation_with_audit_source(tmp_path, instructions=True)
    result = runtime.advance_after_mutation(mutation)
    assert result["new_plan"]["audit_reuse_transitions"]
    args = _control_args(tmp_path, result)
    root = Path(mutation["new_capture"]["repository_root"])
    git = shutil.which("git")
    assert git is not None
    (root / "AGENTS.md").write_text("Review the replacement using these new instructions.\n")
    replacement = _scope_data(git, root, "baseline", None, ())
    args.current_capture = tmp_path / "changed-instructions.json"
    args.current_capture.write_text(json.dumps(replacement))
    historical = Path(source["metadata_path"]).read_bytes()
    authorized = runtime.review_control(
        {
            **result["lifecycle_input"],
            "action": "authorize-restart",
            "artifact_store": str(tmp_path / "restart"),
            "restart_trigger": {
                "trigger": "explicit-user-request",
                "evidence": "Review these changes afresh.",
                "targeted_verification_insufficient": "The instructions changed.",
            },
        },
        args,
    )
    assert authorized["restart_planning"]["planning_purpose"] == "comprehensive-restart"
    assert json.loads(Path(authorized["current_capture_path"]).read_bytes()) == replacement
    assert Path(source["metadata_path"]).read_bytes() == historical
