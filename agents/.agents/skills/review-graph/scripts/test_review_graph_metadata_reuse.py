"""Metadata invalidation across whole-audit reuse and subsequent content repairs."""

import json
import shutil
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _run_git, _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_isolation import artifact_selectors
from review_graph_plan import plan_from_document
from review_graph_runtime import (
    JournalEventRequest,
    _compact_reuse_overrides,
    _graph_plan,
    _sealed_worker_metadata,
    advance_after_mutation,
    append_journal_event,
    compile_independent_payload,
    compile_review,
    finalize_proof,
    materialize_dispatches,
    next_ready_nodes,
    read_execution_journal,
    replace_invalidated_audit,
    resume_after_authorized_commit,
    resume_after_external_metadata,
)
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _json_plan, _materialize, _prepare_all_fixture_timing, _run_test_git
from test_support_review_graph_evidence import _compact_independent_payload, _discovery_payload, _payload
from test_support_review_graph_handoffs import _delivery_report
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _compile_repair_fixture_entry, _mutation_with_audit_source


def _git_payload(entry: dict[str, Any], kind: str) -> dict[str, Any]:
    """Construct audit evidence with the requested dependency on Git state."""
    if kind == "source-discovery":
        return _discovery_payload(entry)
    return {
        **_payload(entry["dispatch"]["owned_paths"], dispatch=entry["dispatch"]),
        "git_dependencies": [{"kind": kind, "reason": "Staging is part of the reviewed contract."}],
    }


@pytest.mark.parametrize("reviewed", [False, True])
@pytest.mark.parametrize("kind", ["index", "source-discovery"])
def test_staging_after_whole_audit_reuse_completes_with_current_evidence(tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch, *, reviewed: bool) -> None:
    request, original_entry, original_source = _mutation_with_audit_source(tmp_path)
    if reviewed:
        request["plan"]["delivery_profile"] = "routine"
    content, metadata = compile_review(
        {
            "dispatch": {**original_entry["dispatch"], "before_state": request["source_state"], "after_state": request["source_state"]},
            "payload": _git_payload(original_entry, kind),
        }
    )
    Path(original_source["artifact_path"]).write_bytes(content)
    Path(original_source["metadata_path"]).write_text(json.dumps(metadata))
    original_bytes = {key: Path(path).read_bytes() for key, path in original_source.items()}
    advanced = advance_after_mutation(request)
    old_id = original_entry["dispatch"]["evidence_id"]
    assert advanced["reused_evidence_ids"] == [old_id]
    finished = {}
    if reviewed:
        assert advanced["lifecycle_input"]["plan"]["independent_review_after_audits"]
        for entry in advanced["dispatch_set"]["dispatches"]:
            if entry["dispatch"]["mode"] in {"audit", "independent-review"}:
                finished[entry["node_id"]] = _compile_repair_fixture_entry(entry, advanced["lifecycle_input"], Path(advanced["journal_path"]))
    git = shutil.which("git")
    assert git is not None
    repository = Path(request["new_capture"]["repository_root"])
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    monkeypatch.setattr("review_graph_runtime.DEFAULT_SKILL_ROOT", tmp_path / "unavailable-current-installation")
    resumed = resume_after_external_metadata(
        {
            **json.loads(Path(advanced["lifecycle_input_path"]).read_text()),
            "previous_capture": advanced["capture"],
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "dispatches_path": advanced["dispatches_path"],
            "journal_path": advanced["journal_path"],
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    replacement = [item for item in resumed["dispatch_set"]["dispatches"] if item["dispatch"].get("skill_id") == original_entry["dispatch"]["skill_id"]]
    if kind == "index":
        assert len(replacement) == 1
        assert replacement[0]["dispatch"]["owned_paths"] == ["tool.py"]
        assert replacement[0]["dispatch"]["evidence_id"] != old_id
        decision = next(item for item in resumed["node_decisions"] if item["node_id"] == replacement[0]["node_id"])
        assert decision["replaced_evidence_ids"] == [old_id]
        assert decision["reasons"][0]["evidence_id"] == old_id
    else:
        assert not replacement

    _verify_resumed_evidence(resumed, finished, replacement, old_id, kind)
    for key, path in original_source.items():
        assert Path(path).read_bytes() == original_bytes[key]


def _finish_resumed(resumed: dict[str, Any], finished: dict[str, dict[str, str]]) -> tuple[list[str], list[str], list[str]]:
    """Complete the continuation and enforce the barrier before each dispatch."""
    lifecycle = json.loads(Path(resumed["lifecycle_input_path"]).read_text())
    lifecycle["current_source_state"] = resumed.get("current_source_state", lifecycle["source_state"])
    plan = _graph_plan(lifecycle["plan"])
    dispatch_set = json.loads(Path(resumed["dispatches_path"]).read_text())
    _prepare_all_fixture_timing(dispatch_set)
    sources = [finished[node] for node in (resumed["preserved_node_ids"] if "preserved_node_ids" in resumed else resumed["retained_node_ids"])]
    executed: list[str] = []
    journal = Path(resumed["journal_path"])
    for _ in range(plan.complete_node_count + 1):
        events, states, _head = read_execution_journal(journal, plan=plan, source_state=tuple(lifecycle["source_state"]))
        ready = next_ready_nodes(lifecycle, journal_events=events, dispatch_set=dispatch_set)
        if ready["complete"]:
            break
        assert ready["ready_dispatches"], ready
        if plan.independent_review_after_audits and any(node.mode == "audit" and states.get(node.node_id) != "accepted" for node in plan.actual_worker_nodes):
            assert all(entry["dispatch"]["mode"] != "independent-review" for entry in ready["ready_dispatches"])
        for entry in ready["ready_dispatches"]:
            sources.append(_compile_repair_fixture_entry(entry, lifecycle, journal))
            executed.append(entry["node_id"])
    else:
        pytest.fail("metadata continuation did not complete within its node bound")
    proof = finalize_proof({**lifecycle, "sources": sources})
    assert proof["graph_proof_status"] == "complete", proof["blockers"]
    return executed, list(proof["proof"]["accepted_review_evidence_ids"]), list(ready["reused_evidence_ids"])


def _verify_resumed_evidence(resumed: dict[str, Any], finished: dict[str, dict[str, str]], replacement: list[dict[str, Any]], old_id: str, kind: str) -> None:
    """Verify both the replacement order and the accepted evidence."""
    executed, accepted, reused = _finish_resumed(resumed, finished)
    plan = _graph_plan(resumed["lifecycle_input"]["plan"])
    if plan.independent_review_after_audits:
        (independent,) = (node for node in plan.actual_worker_nodes if node.mode == "independent-review")
        assert independent.node_id in finished
        assert not independent.predecessors
        if kind == "index":
            assert executed.index(replacement[0]["node_id"]) < executed.index(independent.node_id)
            assert executed.count(independent.node_id) == 1
        else:
            assert independent.node_id in resumed["preserved_node_ids"]
            assert independent.node_id not in executed
    if kind == "index":
        assert old_id not in accepted
        assert replacement[0]["dispatch"]["evidence_id"] in accepted
        assert replacement[0]["node_id"] in executed
    else:
        assert old_id in accepted
        assert old_id in reused


def _review_source(entry: dict[str, Any], state: list[str], *, finding: bool = False) -> dict[str, str]:
    dispatch = {**entry["dispatch"], "before_state": state, "after_state": state}
    if dispatch["mode"] == "audit":
        content, metadata = compile_review({"dispatch": dispatch, "payload": _git_payload(entry, "index")})
    else:
        payload = _compact_independent_payload(dispatch)
        if finding:
            payload.update(
                status="completed",
                findings=[
                    {
                        "severity": "P2",
                        "location": "tool.py:1",
                        "summary": "Default changed",
                        "evidence": "The default value changed from 1 to 2.",
                        "impact": "Existing callers receive a different value.",
                        "remediation": "Document the new default.",
                        "owner": "python.parse",
                    }
                ],
            )
        content, metadata = compile_independent_payload({"dispatch": dispatch, "payload": payload})
        payload_bytes = json.dumps(payload).encode()
        sealed, metadata = _sealed_worker_metadata(metadata, Path(entry["worker_payload_path"]), payload_bytes)
        sealed.write_bytes(payload_bytes)
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    return {key: entry[key] for key in ("artifact_path", "metadata_path")}


def _independent_reuse_fixture(
    tmp_path: Path, *, reuse_audit: bool, target: str = "captured fixture", finding: bool = False
) -> tuple[str, Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Bind exact independent evidence to a plan with or without a live source audit."""
    git, repo, template, _ = _baseline_planning_inputs(tmp_path)
    (repo / "tool.py").write_text("value = 2\n")
    capture = _scope_data(git, repo, "baseline", None, ())
    template.update(concrete_change_target=True, change_target=target, independent_review_after_audits=True)
    document = bootstrap_document(capture, template)
    original = plan_from_document(document, repository_root=repo)
    lifecycle, entries, path = _materialize(tmp_path, capture, original)
    independent = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    audit = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit" and item["dispatch"]["owned_paths"] == ["tool.py"])
    saved = [audit, independent] if reuse_audit else [independent]
    exact = {key: item["dispatch"]["evidence_id"] for item in saved for key in item["dispatch"]["requirement_ids"]}
    document["routing_overrides"] = _compact_reuse_overrides(original, exact)
    plan = plan_from_document(document, repository_root=repo)
    lifecycle["plan"] = _json_plan(plan)
    dispatches = materialize_dispatches(
        {
            **lifecycle,
            "repository_root": str(repo),
            "artifact_store": str(tmp_path / "reuse"),
            "authorization": "review-only",
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": [_review_source(item, lifecycle["source_state"], finding=finding) for item in saved],
        }
    )
    path.write_text(json.dumps(dispatches))
    journal = tmp_path / "journal.jsonl"
    assert not any(node.mode == "independent-review" for node in plan.actual_worker_nodes)
    if not reuse_audit:
        current = next(item for item in dispatches["dispatches"] if item["node_id"] == audit["node_id"])
        source = _review_source(current, lifecycle["source_state"])
        append_journal_event(journal, lifecycle, JournalEventRequest(current["node_id"], "accepted", source=source))
    request = {
        **lifecycle,
        "artifact_store": str(tmp_path / "resumed"),
        "previous_capture": capture,
        "dispatches_path": str(path),
        "journal_path": str(journal),
    }
    return git, repo, request, audit, independent


def _replace_fixture_audit(tmp_path: Path, request: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    request = request.copy()
    journal = Path(request.pop("journal_path"))
    path = Path(request.pop("dispatches_path"))
    snapshot = tmp_path / "current.json"
    snapshot.write_text(json.dumps(request.pop("previous_capture")))
    append_journal_event(journal, request, JournalEventRequest(audit["node_id"], "invalidated", reason="Incorrect checklist."))
    return replace_invalidated_audit(
        {**request, "node_id": audit["node_id"], "reason": "Redo the dispatched contract."},
        Namespace(journal=journal, dispatches=path, current_capture=snapshot),
    )


def _check_fresh_isolation(resumed: dict[str, Any], independent: dict[str, Any]) -> None:
    entries = json.loads(Path(resumed["dispatches_path"]).read_bytes())["dispatches"]
    (fresh,) = (item["dispatch"] for item in entries if item["dispatch"]["mode"] == "independent-review")
    metadata = json.loads(Path(independent["metadata_path"]).read_bytes())
    forbidden = {
        independent["artifact_path"],
        independent["metadata_path"],
        metadata["worker_payload_path"],
        resumed["lifecycle_input"]["plan"]["delivery_history"][-1]["path"],
    }
    assert forbidden <= set(artifact_selectors(fresh))
    state = resumed.get("current_source_state", resumed["lifecycle_input"]["source_state"])
    dispatch = {**fresh, "before_state": state, "after_state": state}
    for path in forbidden:
        payload = _compact_independent_payload(dispatch)
        payload.update(before_state=state, after_state=state)
        payload["nearby_contract_owners"].append(path)
        with pytest.raises(ValueError, match="fresh-context review read another node"):
            compile_independent_payload({"dispatch": dispatch, "payload": payload})


@pytest.mark.parametrize("restart", ["staged-reused", "staged-active", "replaced"])
def test_audit_restarts_exact_independent_reuse(tmp_path: Path, restart: str) -> None:
    git, repo, request, audit, independent = _independent_reuse_fixture(tmp_path, reuse_audit=restart == "staged-reused")
    if restart == "replaced":
        resumed = _replace_fixture_audit(tmp_path, request, audit)
    else:
        _run_test_git(git, "-C", str(repo), "add", "tool.py")
        resumed = resume_after_external_metadata({**request, "new_capture": _scope_data(git, repo, "baseline", None, ())})
    updated = _graph_plan(resumed["lifecycle_input"]["plan"])
    assert not updated.exact_reused_review_evidence
    (fresh,) = (node for node in updated.actual_worker_nodes if node.mode == "independent-review")
    assert fresh.node_id != independent["node_id"]
    assert fresh.change_target == independent["dispatch"]["change_target"]
    assert not fresh.predecessors
    if restart != "replaced":
        assert fresh.node_id in resumed["recheck_node_ids"]
    _check_fresh_isolation(resumed, independent)
    executed, accepted, reused = _finish_resumed(resumed, {})
    assert executed.count(fresh.node_id) == 1
    assert f"review:{fresh.node_id}" in accepted
    assert independent["dispatch"]["evidence_id"] not in accepted + reused


def test_staging_retains_an_invalidated_independent_finding_for_recheck(tmp_path: Path) -> None:
    git, repo, template, _ = _baseline_planning_inputs(tmp_path)
    (repo / "tool.py").write_text("value = 2\n")
    capture = _scope_data(git, repo, "baseline", None, ())
    template.update(concrete_change_target=True, change_target="captured fixture", independent_review_after_audits=True)
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=repo)
    lifecycle, entries, path = _materialize(tmp_path, capture, plan)
    journal = tmp_path / "journal.jsonl"
    audits = [item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit"]
    (independent,) = (item for item in entries["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    finished = {item["node_id"]: _compile_repair_fixture_entry(item, lifecycle, journal) for item in audits}
    source = _review_source(independent, lifecycle["source_state"], finding=True)
    append_journal_event(journal, lifecycle, JournalEventRequest(independent["node_id"], "accepted", source=source))
    append_journal_event(journal, lifecycle, JournalEventRequest(audits[0]["node_id"], "invalidated", reason="Incorrect checklist."))
    _run_test_git(git, "-C", str(repo), "add", "tool.py")
    resumed = resume_after_external_metadata(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repo, "baseline", None, ()),
            "dispatches_path": str(path),
            "journal_path": str(journal),
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    assert independent["node_id"] in resumed["recheck_node_ids"]
    (old,) = _delivery_report(resumed, tmp_path / "pending.json")["source_history"]
    assert old["evidence_source"] == source
    assert old["current_disposition"] == "awaiting-verification"
    assert old["findings"][0]["summary"] == "Default changed"
    _check_fresh_isolation(resumed, independent)
    executed, _, _ = _finish_resumed(resumed, finished)
    assert executed.count(independent["node_id"]) == 1
    (rechecked,) = _delivery_report(resumed, tmp_path / "report.json")["source_history"]
    assert rechecked["current_disposition"] == "rechecked"
    assert rechecked["current_status"] == "no-findings"
    assert rechecked["current_artifact_digest"] != old["artifact_digest"]


def test_replacement_preserves_reused_independent_finding_in_delivery_history(tmp_path: Path) -> None:
    _, _, request, audit, independent = _independent_reuse_fixture(tmp_path, reuse_audit=False, finding=True)
    resumed = _replace_fixture_audit(tmp_path, request, audit)
    result = {**resumed, "capture_path": resumed["current_capture_path"]}
    pending = _delivery_report(result, tmp_path / "pending.json")
    (old,) = pending["source_history"]
    assert old["evidence_id"] == independent["dispatch"]["evidence_id"]
    assert old["current_disposition"] == "awaiting-verification"
    assert old["findings"][0]["summary"] == "Default changed"
    assert old["evidence_source"]["artifact_path"] == independent["artifact_path"]
    forbidden = resumed["audit_replacement"]["forbidden_artifacts"]
    assert independent["artifact_path"] in forbidden
    assert independent["metadata_path"] in forbidden
    assert resumed["lifecycle_input"]["plan"]["delivery_history"][-1]["path"] in forbidden
    _finish_resumed(resumed, {})
    report = _delivery_report(result, tmp_path / "complete.json")
    (rechecked,) = report["source_history"]
    assert rechecked["findings"] == old["findings"]
    assert rechecked["current_disposition"] == "rechecked"
    assert rechecked["current_status"] == "no-findings"
    assert rechecked["current_evidence_id"] == "review:" + old["replacement_node_ids"][0]


def test_commit_pins_restored_independent_review_to_original_head(tmp_path: Path) -> None:
    git, repo, request, _, independent = _independent_reuse_fixture(tmp_path, reuse_audit=False, target="git diff HEAD -- tool.py")
    _run_test_git(git, "-C", str(repo), "add", "tool.py")
    _run_test_git(git, "-C", str(repo), "commit", "-m", "Reviewed source")
    current = _scope_data(git, repo, "baseline", None, ())
    native = _graph_plan(request["plan"]).coalesced_validation_units[0]
    resumed = resume_after_authorized_commit(
        {
            **request,
            "new_capture": current,
            "authorization": {
                "operation": "branch-commit",
                "repository_root": str(repo),
                "branch": current["branch"],
                "source_state": request["source_state"],
                "user_authorization": "Commit the reviewed source.",
            },
            "native_ci": {native.node_id: {"commands": [f"native-ci --commit {current['head']}"], "checks": [{"name": "CI", "target": "linux"}]}},
        }
    )
    (fresh,) = (item for item in resumed["dispatch_set"]["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    assert fresh["node_id"] != independent["node_id"]
    comparison = request["previous_capture"]["head"]
    assert fresh["dispatch"]["change_target"] == f"git diff {comparison} -- tool.py"
    assert b"+value = 2" in _run_git(git, repo, ("diff", comparison, "--", "tool.py"))


@pytest.mark.parametrize(("kind", "fresh"), [("index", False), ("source-discovery", False), ("index", True)])
def test_repair_after_staging_reuses_only_valid_metadata_judgments(tmp_path: Path, kind: str, fresh: bool) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    (repository / "tool.py").write_text("value = 2\n")
    capture = _scope_data(git, repository, "baseline", None, ())
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    lifecycle, entries, _dispatches = _materialize(tmp_path, capture, plan)
    entry = next(item for item in entries["dispatches"] if item["dispatch"].get("mode") == "audit" and item["dispatch"]["owned_paths"] == ["tool.py"])
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    staged = _scope_data(git, repository, "baseline", None, ())
    transitions = [{"before": capture, "after": staged}]
    state = (
        [staged[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")] if fresh else lifecycle["source_state"]
    )
    content, metadata = compile_review(
        {
            "dispatch": {**entry["dispatch"], "before_state": state, "after_state": state, "external_metadata_transitions": transitions if fresh else []},
            "payload": _git_payload(entry, kind),
        }
    )
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
    (repository / "state.rs").write_text("pub fn state() { assert!(true); }\n")
    advanced = advance_after_mutation(
        {
            **lifecycle,
            "artifact_store": str(tmp_path / "repair"),
            "planning_template": template,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "repair_epoch": 1,
            "changed_paths": ["state.rs"],
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": [source],
            "previous_capture": staged,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "external_metadata_transitions": transitions,
        }
    )
    old_id = entry["dispatch"]["evidence_id"]
    assert (old_id in advanced["reused_evidence_ids"]) is (fresh or kind == "source-discovery")
    if not fresh and kind == "index":
        decision = next(item for item in advanced["reuse_decisions"] if item["node_id"] == entry["node_id"])
        assert decision["reason_code"] == "metadata-dependencies-changed"
    else:
        # Reloading the persisted plan must accept valid old artifacts too.
        lifecycle = json.loads(Path(advanced["lifecycle_input_path"]).read_text())
        ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=(), dispatch_set=advanced["dispatch_set"])
        assert old_id in ready["reused_evidence_ids"]
