"""Exercise source-bound handoff history across repairs and subsequent verification."""

import json
import shlex
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from test_support_review_graph import _finalize_fixture_proof, _materialize, _run_test_git
from test_support_review_graph_evidence import _execution_payload, _payload, _save, _synthesis_payload
from test_support_review_graph_handoffs import _delivery_report
from test_support_review_graph_lifecycle import _baseline_mutation_fixture, _baseline_planning_inputs, _compile_repair_fixture_entry


def _continuation(result: dict[str, Any], store: Path) -> dict[str, Any]:
    """Load the saved capture and carry the prior journal and dispatches into the next store."""
    return {
        **result["lifecycle_input"],
        "previous_capture": json.loads(Path(result["capture_path"]).read_bytes()),
        "dispatches_path": result["dispatches_path"],
        "journal_path": result["journal_path"],
        "artifact_store": str(store),
    }


def _stage_and_report(result: dict[str, Any], store: Path, git: str, path: str) -> dict[str, Any]:
    """Stage the fixture path, recapture the repository, and read its delivery report."""
    request = _continuation(result, store)
    repository = Path(request["previous_capture"]["repository_root"])
    _run_test_git(git, "-C", str(repository), "add", path)
    staged = runtime.resume_after_external_metadata({**request, "new_capture": _scope_data(git, repository, "baseline", None, ())})
    return _delivery_report(staged, store / "report.json")


def _assert_rechecked_audit(report: dict[str, Any], original: dict[str, Any], owner: dict[str, Any]) -> None:
    """Check that the original findings survive and point to their current reviewer's evidence."""
    (historical,) = report["source_history"]
    for field in ("findings", "evidence_source", "observed_source_state"):
        assert historical[field] == original[field]
    assert historical["current_disposition"] == "rechecked"
    assert historical["current_evidence_id"] == owner["dispatch"]["evidence_id"]


def _build_finding(audit: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(["state.rs"], dispatch=audit["dispatch"])
    payload.update(
        status="completed",
        findings=[
            {
                "severity": "P2",
                "location": "state.rs:1",
                "summary": "Build regression",
                "evidence": "Build assumes one target.",
                "remediation": "Check both targets.",
            }
        ],
    )
    return payload


def _complete_with_build_finding(entries: dict[str, Any], lifecycle: dict[str, Any], journal: Path) -> dict[str, dict[str, Any]]:
    syntheses = {}
    for entry in entries["dispatches"]:
        dispatch = entry["dispatch"]
        if dispatch["mode"] == "synthesis":
            bundle = runtime._synthesis_publication_bundle(dispatch)
            payload = _synthesis_payload(dispatch, bundle)
            _save(entry, lifecycle, journal, payload)
            if payload["findings"]:
                syntheses[dispatch["skill_id"]] = dispatch
        elif dispatch["requirement_ids"] == ["rust.build"]:
            _save(entry, lifecycle, journal, _build_finding(entry))
        else:
            _compile_repair_fixture_entry(entry, lifecycle, journal)
    return syntheses


def test_delivery_rechecks_synthesis_findings_across_repair_epochs(tmp_path: Path) -> None:
    git, repository, template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    journal = tmp_path / "original.jsonl"
    previous = _complete_with_build_finding(dispatches, {**lifecycle, "capture": capture}, journal)
    assert "repository-production-review" in previous
    (repository / "state.rs").write_bytes(b"pub fn repaired() {}\n")
    repair = runtime.advance_after_mutation(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": str(journal),
            "dispatches_path": str(dispatch_file),
            "artifact_store": str(tmp_path / "repair"),
            "changed_paths": ["state.rs"],
            "repair_epoch": 1,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "state_verification_command": "capture_scope.py --mode baseline",
            "planning_template": template,
        }
    )
    pending = _delivery_report(repair, tmp_path / "pending.json")
    current = _complete_with_build_finding(repair["dispatch_set"], repair["lifecycle_input"], Path(repair["journal_path"]))
    report = _delivery_report(repair, tmp_path / "report.json")
    assert not report["incomplete_node_ids"]
    assert report["remaining_findings"]
    assert report["repository_readiness"] == "blocked"
    for skill, original in previous.items():
        prior = next(item for item in pending["source_history"] if item["node_id"] == original["node_id"])
        assert prior["current_disposition"] == "awaiting-verification"
        history = next(item for item in report["source_history"] if item["node_id"] == original["node_id"])
        assert current[skill]["node_id"] != original["node_id"]
        assert history["findings"] == prior["findings"]
        assert history["current_disposition"] == "rechecked"
        assert history["current_evidence_id"] == current[skill]["evidence_id"]
    assert not any("awaiting verification" in blocker for blocker in report["blockers"])
    proof = _finalize_fixture_proof(repair, output=tmp_path / "proof.json")
    assert proof["source_history"] == report["source_history"]
    assert any("needs reconciliation" in blocker for blocker in proof["readiness_blockers"])


def test_synthesis_history_requires_a_unique_planned_replacement(tmp_path: Path) -> None:
    _, _, _, _, original = _baseline_mutation_fixture(tmp_path)
    plan = runtime._epoch_scoped_plan(original, 3)
    prior = next(node for node in runtime._epoch_scoped_plan(original, 2).actual_worker_nodes if node.mode == "synthesis")
    owner = next(node for node in plan.actual_worker_nodes if node.skill_id == prior.skill_id)
    observation = {
        "mode": prior.mode,
        "skill_id": prior.skill_id,
        "node_id": prior.node_id,
        "requirement_ids": [],
        "evidence_id": "old",
        "artifact_digest": "before",
        "observed_source_state": ["old", "worktree", "repository"],
        "findings": [{"summary": "still outstanding"}],
        "status": "completed",
    }
    reference, content = runtime._delivery_history_artifact(tmp_path, {"observations": [observation]})
    Path(reference.path).write_bytes(content)
    plan = replace(plan, delivery_history=(reference,))
    current: dict[str, Any] = {
        **observation,
        "node_id": owner.node_id,
        "artifact_digest": "after",
        "evidence_id": "new",
        "status": "no-findings",
        "findings": [],
    }
    state = ("new", "worktree", "repository")
    history, _, blockers = runtime._delivery_history_status(plan, {owner.node_id: current}, state)
    assert not blockers
    assert history[0]["current_evidence_id"] == "new"
    assert history[0]["findings"] == observation["findings"]
    duplicate = replace(owner, node_id="another-synthesis")
    ambiguous = replace(plan, actual_worker_nodes=(*plan.actual_worker_nodes, duplicate), synthesis_nodes=(*plan.synthesis_nodes, duplicate.node_id))
    for selected, record in (
        (ambiguous, current),
        (plan, {**current, "node_id": "unplanned"}),
        (plan, {**current, "status": "blocked"}),
        (plan, {**current, "skill_id": "unrelated"}),
        (plan, {**current, "mode": "audit"}),
    ):
        history, _, blockers = runtime._delivery_history_status(selected, {record["node_id"]: record}, state)
        assert blockers
        assert history[0]["current_disposition"] == "awaiting-verification"


@pytest.mark.parametrize("routing", ["not-applicable", "user-excluded"])
def test_delivery_of_a_finding_without_a_current_specialist(tmp_path: Path, routing: str) -> None:
    git, repository, template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["requirement_ids"] == ["rust.build"])
    payload = _build_finding(audit)
    journal = tmp_path / "original.jsonl"
    _save(audit, {**lifecycle, "capture": capture}, journal, payload)
    route = next(item for item in template["routing_overrides"] if item["catalog_id"] == "rust.build")
    route.update(disposition=routing, reason="Maintainer explicitly excluded the build review." if routing == "user-excluded" else "No new build changes.")
    (repository / "state.rs").write_bytes(b"pub fn repaired() {}\n")
    repair = runtime.advance_after_mutation(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": str(journal),
            "dispatches_path": str(dispatch_file),
            "artifact_store": str(tmp_path / "repair"),
            "changed_paths": ["state.rs"],
            "repair_epoch": 1,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "state_verification_command": audit["dispatch"]["state_verification_command"],
            "planning_template": template,
        }
    )
    for entry in repair["dispatch_set"]["dispatches"]:
        if entry["dispatch"]["mode"] != "synthesis":
            _compile_repair_fixture_entry(entry, repair["lifecycle_input"], Path(repair["journal_path"]))
    report = _delivery_report(repair, tmp_path / "report.json")
    assert not report["pending_semantic_node_ids"]
    assert not report["remaining_findings"]
    (history,) = report["source_history"]
    assert history["findings"][0]["summary"] == "Build regression"
    for entry in repair["dispatch_set"]["dispatches"]:
        if entry["dispatch"]["mode"] == "synthesis":
            bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
            synthesis = _synthesis_payload(entry["dispatch"], bundle)
            synthesis["routing_closure"]["user_excluded_catalog_ids"] = bundle["plan_context"]["user_excluded_catalog_ids"]
            _save(entry, repair["lifecycle_input"], Path(repair["journal_path"]), synthesis)
    proof = _finalize_fixture_proof(repair, output=tmp_path / "proof.json")
    assert proof["graph_proof_status"] == "complete", proof["blockers"]
    assert proof["repository_validation_status"] == "passed"
    assert proof["readiness_blockers"] == report["blockers"]
    if routing == "user-excluded":
        assert history["current_disposition"] == "user-excluded"
        assert history["user_excluded_requirements"] == {"rust.build": route["reason"]}
        assert report["repository_readiness"] == "verification-complete"
        assert proof["repository_readiness"] == "ready"
    else:
        assert history["current_disposition"] == "awaiting-verification"
        assert report["repository_readiness"] == "blocked"
        assert proof["repository_readiness"] == "blocked"
        assert any(history["evidence_id"] in blocker for blocker in report["blockers"])


def _assert_bound_finding_paths(repair: dict[str, Any], node_id: str) -> None:
    """Require delivery history to retain the inspected repository paths for its findings."""
    history_file = Path(repair["lifecycle_input"]["plan"]["delivery_history"][-1]["path"])
    original = next(item for item in json.loads(history_file.read_bytes())["observations"] if item["node_id"] == node_id)
    paths = ["state.rs", "build_helper.rs", "tool.py", "LICENSE", "cliff.toml", ".codecov.yml"]
    assert original["repository_finding_paths"] == paths
    assert set(runtime._history_finding_groups(original)) == set(paths)
    del original["repository_finding_paths"]
    with pytest.raises(ValueError, match="requires repository_finding_paths"):
        runtime._history_finding_groups(original)


def test_narrowed_specialist_rechecks_only_findings_on_inspected_paths(tmp_path: Path) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    (repository / "build_helper.rs").write_bytes(b"fn build() {}\n")
    capture = _scope_data(git, repository, "baseline", None, ())
    route = next(item for item in template["routing_overrides"] if item["catalog_id"] == "rust.build")
    route["review_surface"].extend(["build_helper.rs", "tool.py"])
    plan = runtime.plan_from_document(runtime.bootstrap_document(capture, template), repository_root=repository)
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    audit = next(entry for entry in dispatches["dispatches"] if "rust.build" in entry["dispatch"]["requirement_ids"])
    paths = ["state.rs", "build_helper.rs", "tool.py"]
    absolute_state = (repository / "state.rs").as_posix()
    absolute_license = (repository / "LICENSE").as_posix()
    absolute_cliff = (repository / "cliff.toml").as_posix()
    payload = _payload(paths, dispatch=audit["dispatch"])
    payload["nearby_contract_owners"].append(absolute_license)
    payload.update(
        status="completed",
        commands_executed=["cat -- cliff.toml .codecov.yml"],
        findings=[
            {"severity": "P2", "location": f"`{path}:1:3`", "summary": f"Check {path}", "evidence": "Untested target.", "remediation": "Add a target check."}
            for path in [absolute_state, "build_helper.rs", "tool.py", "LICENSE", absolute_cliff, ".codecov.yml"]
        ],
    )
    journal = tmp_path / "original.jsonl"
    _save(audit, {**lifecycle, "capture": capture}, journal, payload)
    exclusion = {
        "catalog_id": "rust.build",
        "path": "state.rs",
        "reason": "Policy limits this audit to build sources.",
        "policy_source": audit["dispatch"]["skill_path"],
    }
    template["review_scope_exclusions"] = [exclusion]
    route["review_surface"].remove("tool.py")
    (repository / "build_helper.rs").write_bytes(b"fn build_all_targets() {}\n")
    repair = runtime.advance_after_mutation(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": str(journal),
            "dispatches_path": str(dispatch_file),
            "artifact_store": str(tmp_path / "repair"),
            "changed_paths": ["build_helper.rs"],
            "repair_epoch": 1,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "state_verification_command": audit["dispatch"]["state_verification_command"],
            "planning_template": template,
        }
    )
    for entry in repair["dispatch_set"]["dispatches"]:
        dispatch = entry["dispatch"]
        if "rust.build" in dispatch["requirement_ids"]:
            assert dispatch["owned_paths"] == ["build_helper.rs"]
            fresh = _payload(dispatch["owned_paths"], dispatch=dispatch)
            fresh["commands_executed"] = [shlex.join(["cat", "--", absolute_license, absolute_state])]
            fresh["nearby_contract_owners"].append("cliff.toml")
            source = _save(entry, {**repair["lifecycle_input"], "capture": repair["capture"]}, Path(repair["journal_path"]), fresh)
            reads = json.loads(Path(source["metadata_path"]).read_bytes())["expectation"]["audit_input_identity"]
            assert set(reads["command_read_paths"]) == {absolute_license, absolute_state}
            assert "cliff.toml" in reads["nearby_contract_owners"]
        elif dispatch["mode"] != "synthesis":
            _compile_repair_fixture_entry(entry, repair["lifecycle_input"], Path(repair["journal_path"]))
    _assert_bound_finding_paths(repair, audit["node_id"])
    report = _delivery_report(repair, tmp_path / "report.json")
    assert not report["pending_semantic_node_ids"]
    assert report["repository_readiness"] == "blocked"
    by_path = {item["findings"][0]["location"]: item for item in report["source_history"]}
    for finding, path in zip(payload["findings"], [*paths, "LICENSE", "cliff.toml", ".codecov.yml"], strict=True):
        assert by_path[finding["location"]]["repository_finding_paths"] == [path]
    assert by_path["`build_helper.rs:1:3`"]["current_disposition"] == "rechecked"
    assert by_path["`LICENSE:1:3`"]["current_disposition"] == "rechecked"
    assert by_path[f"`{absolute_cliff}:1:3`"]["current_disposition"] == "rechecked"
    assert by_path["`.codecov.yml:1:3`"]["current_disposition"] == "awaiting-verification"
    untouched = by_path[f"`{absolute_state}:1:3`"]
    assert untouched["current_disposition"] == "awaiting-verification"
    assert untouched["review_scope_exclusions"] == [exclusion]
    assert untouched["current_evidence_id"] is None
    assert by_path["`tool.py:1:3`"]["current_disposition"] == "awaiting-verification"
    assert sum(untouched["evidence_id"] in blocker for blocker in report["blockers"]) == 1


@pytest.mark.parametrize("inherited_role", ["owned_paths", "dependency_paths"])
def test_literal_paths_and_inherited_coverage_retain_the_prior_finding(inherited_role: str) -> None:
    root = PurePosixPath("/work/repository")
    contract = ("audit", "specialist", "build")
    original = {
        "node_id": "original",
        "mode": "audit",
        "skill_id": "specialist",
        "requirement_ids": ["build"],
        "artifact_digest": "original-digest",
        "files_inspected": [str(root / "name:1"), "name"],
        "findings": [{"location": "`name:1`", "summary": "Literal filename"}],
    }
    original["repository_finding_paths"] = runtime._historical_finding_paths(original, root)
    owner = {"node_id": "new", "evidence_id": "new-evidence", "artifact_digest": "new-digest", "status": "completed", "files_inspected": ["name"]}
    (pending,) = runtime._history_finding_resolutions(original, {contract: owner}, {}, {}, repository_root=root)
    assert pending["current_disposition"] == "awaiting-verification"
    unit = {"disposition": "reused", "owned_paths": ["unchanged.rs"], "dependency_paths": [], inherited_role: [str(root / "name:1")]}
    owner["coverage_reuse"] = {"units": [unit]}
    (retained,) = runtime._history_finding_resolutions(original, {contract: owner}, {}, {}, repository_root=root)
    assert retained["current_disposition"] == "retained"
    assert retained["current_evidence_id"] == "new-evidence"
    assert retained["findings"] == original["findings"]


@pytest.mark.parametrize("other", ["/work/repository-copy/src/a.rs", "/work/repository/../repository/src/a.rs"])
def test_unbound_dependency_paths_cannot_recheck_a_repository_file(other: str) -> None:
    root = PurePosixPath("/work/repository")
    contract = ("audit", "specialist", "build")
    original = {
        "node_id": "original",
        "evidence_id": "old-evidence",
        "mode": "audit",
        "skill_id": "specialist",
        "requirement_ids": ["build"],
        "status": "completed",
        "artifact_digest": "original-digest",
        "files_inspected": [str(root / "src/a.rs")],
        "findings": [{"location": "src/a.rs:1", "summary": "Unchecked target."}],
    }
    original["repository_finding_paths"] = runtime._historical_finding_paths(original, root)
    (same,) = runtime._history_finding_resolutions(original, {contract: original}, {}, {}, repository_root=root)
    assert same["current_disposition"] == "retained"
    owner = {**original, "artifact_digest": "new-digest", "files_inspected": [], "nearby_contract_owners": [other], "findings": []}
    (pending,) = runtime._history_finding_resolutions(original, {contract: owner}, {}, {}, repository_root=root)
    assert pending["current_disposition"] == "awaiting-verification"
    assert pending["current_evidence_id"] is None

    # A later audit reading a literal filename cannot bind a diagnostic the original audit never located.
    unread = {**original, "files_inspected": []}
    unread["repository_finding_paths"] = runtime._historical_finding_paths(unread, root)
    literal = {**owner, "files_inspected": ["src/a.rs:1"]}
    (pending,) = runtime._history_finding_resolutions(unread, {contract: literal}, {}, {}, repository_root=root)
    assert pending["current_disposition"] == "awaiting-verification"
    assert pending["repository_finding_paths"] == [None]


def test_historical_positions_and_ranges_use_the_longest_observed_filename() -> None:
    known = {"src/a.rs", "src/a.rs:12"}
    assert runtime._finding_source_path("src/a.rs:12", known) == "src/a.rs:12"
    assert runtime._finding_source_path("`src/a.rs:12:3`", known) == "src/a.rs:12"
    assert runtime._finding_source_path("src/a.rs:12:3-15:8", known) == "src/a.rs:12"
    assert runtime._finding_source_path("src/a.rs:9:3-15:8", known) == "src/a.rs"
    assert runtime._finding_source_path("src/a.rs:9-15", known) == "src/a.rs"
    assert runtime._finding_source_path("`src/a.rs`:12:3", known) == "src/a.rs"
    assert runtime._finding_source_path("`src/a.rs:12`:3", known) == "src/a.rs:12"
    assert runtime._finding_source_path("`literal`:3", {"`literal`", "literal"}) == "`literal`"
    assert runtime._finding_source_path("`literal`", {"`literal`", "literal"}) == "`literal`"
    assert runtime._finding_source_path("src/a.rs:unrecognized:3", known) is None


@pytest.mark.parametrize("prior_status", ["failed", "blocked"])
def test_first_repair_retains_prior_validation_without_accepting_it(tmp_path: Path, prior_status: str) -> None:
    git, repository, template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    validation = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "validation")
    journal = tmp_path / "original.jsonl"
    payload = _execution_payload(validation, prior_status, 1 if prior_status == "failed" else None, "1s")
    if prior_status == "failed":
        payload["failure_kind"] = "source"
    source = _save(validation, {**lifecycle, "capture": capture}, journal, payload)
    (repository / "state.rs").write_bytes(b"pub fn repaired() {}\n")
    repair = runtime.advance_after_mutation(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "journal_path": str(journal),
            "dispatches_path": str(dispatch_file),
            "artifact_store": str(tmp_path / "repair"),
            "changed_paths": ["state.rs"],
            "repair_epoch": 1,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "state_verification_command": validation["dispatch"]["state_verification_command"],
            "planning_template": template,
        }
    )
    (reference,) = repair["lifecycle_input"]["plan"]["delivery_history"]
    content = Path(reference["path"]).read_bytes()
    assert runtime.digest_bytes(content) == reference["digest"]
    entry = json.loads(content)
    assert entry["before_state"] == lifecycle["source_state"]
    assert entry["after_state"] == repair["new_source_state"]
    report = _delivery_report(repair, tmp_path / "pending.json")
    (historical,) = report["source_history"]
    assert historical["status"] == prior_status
    assert historical["observed_source_state"] == lifecycle["source_state"]
    assert historical["evidence_source"] == source
    assert historical["current_disposition"] == "awaiting-verification"
    assert report["summary"]["accepted_evidence"] == 0
    fresh = next(entry for entry in repair["dispatch_set"]["dispatches"] if entry["dispatch"]["mode"] == "validation")
    _save(fresh, {**repair["lifecycle_input"], "capture": repair["capture"]}, Path(repair["journal_path"]), _execution_payload(fresh, "passed", 0, "1s"))
    (rechecked,) = _delivery_report(repair, tmp_path / "rechecked.json")["source_history"]
    assert (rechecked["status"], rechecked["current_status"], rechecked["current_disposition"]) == (prior_status, "passed", "rechecked")
    assert rechecked["current_evidence_id"] == fresh["dispatch"]["evidence_id"]
    report = _stage_and_report(repair, tmp_path / "staged", git, "state.rs")
    observed = {item["status"]: item for item in report["source_history"]}
    assert set(observed) == {prior_status, "passed"}
    assert observed[prior_status]["evidence_source"] == source
    assert observed[prior_status]["observed_source_state"] == lifecycle["source_state"]
    assert observed["passed"]["observed_source_state"] == repair["new_source_state"]
    assert all(item["current_disposition"] == "awaiting-verification" for item in observed.values())
    assert report["summary"]["accepted_evidence"] == 0


def test_fresh_finding_on_unchanged_file_leaves_previous_finding_for_reconciliation(tmp_path: Path) -> None:
    _, _, _, capture, plan = _baseline_mutation_fixture(tmp_path)
    owner = next(node for node in plan.actual_worker_nodes if node.mode == "audit" and node.coverage == ("tool.py",))
    prior = {
        "node_id": owner.node_id,
        "skill_id": owner.skill_id,
        "mode": "audit",
        "requirement_ids": list(owner.requirement_ids),
        "status": "completed",
        "evidence_id": "previous",
        "artifact_digest": "prior-artifact",
        "observed_source_state": runtime.source_snapshot(capture).source_state,
        "repository_finding_paths": ["tool.py"],
        "findings": [{"location": "tool.py:1:1", "summary": "Previous issue"}],
    }
    reference, content = runtime._delivery_history_artifact(tmp_path, {"observations": [prior]})
    Path(reference.path).write_bytes(content)
    lifecycle, entries, _ = _materialize(tmp_path, capture, replace(plan, delivery_history=(reference,)))
    entry = next(item for item in entries["dispatches"] if item["node_id"] == owner.node_id)
    assert "Previous issue" not in Path(entry["worker_execution_path"]).read_text()
    payload = _payload(["tool.py"], dispatch=entry["dispatch"])
    finding = {"severity": "P2", "location": "tool.py:1:3", "summary": "Other issue", "evidence": "Different defect", "remediation": "Change the other value"}
    payload.update(status="completed", findings=[finding])
    source = _save(entry, {**lifecycle, "capture": capture}, tmp_path / "journal.jsonl", payload)
    request = {**lifecycle, "current_source_state": lifecycle["source_state"], "sources": [source]}
    report = runtime.report_delivery(request)
    assert report["remaining_findings"][0]["findings"][0]["summary"] == "Other issue"
    (previous,) = report["source_history"]
    assert previous["current_disposition"] == "rechecked"
    assert previous["source_content"] == "unchanged"
    (decision,) = previous["finding_dispositions"]
    assert decision["disposition"] == "needs-reconciliation"
    assert any("needs reconciliation" in reason for reason in report["blockers"])
    for disposition in ("still-open", "dismissed"):
        judgment = {decision["id"]: {"disposition": disposition, "reason": "Checked the previous expression against the current specification."}}
        reviewed = runtime.report_delivery({**request, "finding_reconciliations": judgment})
        assert reviewed["source_history"][0]["finding_dispositions"] == [{"id": decision["id"], **judgment[decision["id"]]}]
        assert not any("needs reconciliation" in reason for reason in reviewed["blockers"])
        assert any("has an open finding" in reason for reason in reviewed["blockers"]) == (disposition == "still-open")
        assert reviewed["remaining_findings"] == report["remaining_findings"]
    for separator in ("\r", "\n", "\u2028", "\u2029"):
        judgment = {decision["id"]: {"disposition": "resolved", "reason": f"Verified fix{separator}Additional evidence"}}
        with pytest.raises(ValueError, match="single-line reason"):
            runtime.report_delivery({**request, "finding_reconciliations": judgment})
    with pytest.raises(ValueError, match="stale"):
        runtime.report_delivery({**request, "finding_reconciliations": {"wrong": {"disposition": "resolved", "reason": "Unrelated fix"}}})


def test_repair_and_later_recheck_preserve_original_audit_and_handoff_attribution(tmp_path: Path) -> None:
    git, repository, template, capture, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, dispatches, dispatch_file = _materialize(tmp_path, capture, plan)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("owned_paths") == ["tool.py"])
    original = _payload(["tool.py"], dispatch=audit["dispatch"])
    original.update(
        status="completed",
        findings=[
            {
                "severity": "P3",
                "location": "tool.py:1",
                "summary": "Ambiguous name",
                "evidence": "The public example uses an ambiguous name.",
                "remediation": "Rename the variable.",
            }
        ],
    )
    journal = tmp_path / "original.jsonl"
    source = _save(audit, {**lifecycle, "capture": capture}, journal, original)
    (repository / "state.rs").write_bytes(b"pub fn renamed() {}\n")
    first = runtime.verify_post_handoff(
        {
            **lifecycle,
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "verification_request": "Verify the Rust example edit.",
            "post_handoff_changes": "Maintainer renamed the Rust example.",
            "maintainer_reported_ci": "Maintainer observed passing CI.",
            "dispatches_path": str(dispatch_file),
            "journal_path": str(journal),
            "artifact_store": str(tmp_path / "first"),
        }
    )
    assert audit["node_id"] in first["preserved_node_ids"]
    attribution = _delivery_report(first, tmp_path / "first-report.json")["post_handoff_verifications"]
    assert attribution[0]["changed_paths"] == ["state.rs"]
    (repository / "state.rs").write_bytes(b"pub fn repaired() {}\n")
    repair = runtime.advance_after_mutation(
        {
            **_continuation(first, tmp_path / "repair"),
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "changed_paths": ["state.rs"],
            "repair_epoch": 1,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "state_verification_command": audit["dispatch"]["state_verification_command"],
            "planning_template": template,
        }
    )
    assert audit["dispatch"]["evidence_id"] in repair["reused_evidence_ids"]
    assert _delivery_report(repair, tmp_path / "repair-report.json")["post_handoff_verifications"] == attribution
    (repository / "tool.py").write_bytes(b"example_value = 1\n")
    second_capture = _scope_data(git, repository, "baseline", None, ())
    second = runtime.verify_post_handoff(
        {
            **_continuation(repair, tmp_path / "second"),
            "new_capture": second_capture,
            "verification_request": "Check the Python naming fix.",
            "post_handoff_changes": "Maintainer renamed the Python variable.",
        }
    )
    report = _delivery_report(second, tmp_path / "second-report.json")
    assert report["post_handoff_verifications"][:1] == attribution
    (item,) = report["source_history"]
    assert item["findings"][0]["summary"] == "Ambiguous name"
    assert item["evidence_source"] == source
    assert item["observed_source_state"] == lifecycle["source_state"]
    fresh = next(entry for entry in second["dispatch_set"]["dispatches"] if entry["node_id"] in item["replacement_node_ids"])
    assert fresh["node_id"] != audit["node_id"]
    blocked = _payload(["tool.py"], dispatch=fresh["dispatch"])
    blocked.update(status="blocked", limitations=["The naming check could not finish."])
    _save(
        fresh,
        {**second["lifecycle_input"], "current_source_state": second["current_source_state"], "capture": second_capture},
        Path(second["journal_path"]),
        blocked,
    )
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    after_staging = runtime.resume_after_external_metadata(
        {**_continuation(second, tmp_path / "staging"), "new_capture": _scope_data(git, repository, "baseline", None, ())}
    )
    (pending,) = _delivery_report(after_staging, tmp_path / "staging-report.json")["source_history"]
    assert pending["findings"] == item["findings"]
    assert pending["blocked_rechecks"][0]["status"] == "blocked"
    assert pending["current_disposition"] == "awaiting-verification"
    (repository / "tool.py").write_bytes(b"final_example_value = 1\n")
    last_capture = _scope_data(git, repository, "baseline", None, ())
    last = runtime.verify_post_handoff(
        {
            **_continuation(after_staging, tmp_path / "last"),
            "new_capture": last_capture,
            "verification_request": "Verify the revised public name.",
            "post_handoff_changes": "Maintainer updated the public example.",
        }
    )
    owner = next(entry for entry in last["dispatch_set"]["dispatches"] if entry["node_id"] == fresh["node_id"])
    _save(
        owner,
        {**last["lifecycle_input"], "current_source_state": last["current_source_state"], "capture": last_capture},
        Path(last["journal_path"]),
        _payload(["tool.py"], dispatch=owner["dispatch"]),
    )
    report = _delivery_report(last, tmp_path / "resolved.json")
    _assert_rechecked_audit(report, item, owner)
    _resolve_renamed_finding(tmp_path, last, report)
    staged_report = _stage_and_report(last, tmp_path / "final-stage", git, "tool.py")
    _assert_rechecked_audit(staged_report, item, owner)
    assert staged_report["post_handoff_verifications"] == report["post_handoff_verifications"]
    assert staged_report["remaining_findings"] == []


def _resolve_renamed_finding(tmp_path: Path, last: dict[str, Any], report: dict[str, Any]) -> None:
    (decision,) = report["source_history"][0]["finding_dispositions"]
    reason = "The caller replaced the ambiguous name with final_example_value in tool.py."
    reconciliation = tmp_path / "reconciliation.json"
    reconciliation.write_text(json.dumps({decision["id"]: {"disposition": "resolved", "reason": reason}}))
    reconciled = tmp_path / "reconciled.json"
    assert (
        runtime.main(
            [
                "report-delivery",
                "--input",
                last["lifecycle_input_path"],
                "--current-capture",
                last["capture_path"],
                "--dispatches",
                last["dispatches_path"],
                "--journal",
                last["journal_path"],
                "--output",
                str(reconciled),
                "--finding-reconciliations",
                str(reconciliation),
            ]
        )
        == 0
    )
    checked = json.loads(reconciled.read_bytes())
    assert checked["source_history"][0]["finding_dispositions"] == [{"id": decision["id"], "disposition": "resolved", "reason": reason}]
    assert not any("needs reconciliation" in blocker for blocker in checked["blockers"])


def test_replacement_requirement_owners_must_all_finish_before_a_finding_is_rechecked(tmp_path: Path) -> None:
    state = ("scope", "worktree", "repository")
    original = {
        "artifact_digest": "original",
        "mode": "audit",
        "skill_id": "specialist",
        "node_id": "coalesced",
        "requirement_ids": ["a", "b"],
        "files_inspected": ["src/a.rs"],
        "status": "completed",
        "observed_source_state": state,
        "findings": [{"summary": "Original finding", "location": "src/a.rs:1-2"}, {"summary": "Second finding", "location": "src/a.rs:3"}],
    }
    original["repository_finding_paths"] = runtime._historical_finding_paths(original, tmp_path)
    first = {
        **original,
        "node_id": "epoch-a",
        "requirement_ids": ["a"],
        "evidence_id": "a",
        "artifact_digest": "fresh-a",
        "findings": [],
        "files_inspected": ["src/a.rs"],
        "status": "no-findings",
    }
    second = {**first, "node_id": "epoch-b", "requirement_ids": ["b"], "evidence_id": "b", "artifact_digest": "fresh-b"}
    history = []
    for record in (original, first):
        reference, content = runtime._delivery_history_artifact(tmp_path, {"observations": [record]})
        Path(reference.path).write_bytes(content)
        history.append(reference)

    def reported(owners: list[dict[str, Any]]) -> dict[str, Any]:
        records, _ = runtime._historical_delivery(tuple(history), {owner["node_id"]: owner for owner in owners}, state)
        (finding,) = records
        return finding

    assert reported([second])["current_disposition"] == "awaiting-verification"
    assert reported([{**first, "status": "blocked"}, second])["current_disposition"] == "awaiting-verification"
    result = reported([first, second])
    assert result["current_disposition"] == "rechecked"
    assert result["repository_finding_paths"] == ["src/a.rs", "src/a.rs"]
    assert [owner["evidence_id"] for owner in result["current_owners"]] == ["a", "b"]
