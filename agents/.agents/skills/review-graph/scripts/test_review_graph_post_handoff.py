"""Routine delivery preserves observed evidence while verifying post-handoff changes."""

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_plan import plan_from_document
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _materialize, _run_test_git, _sparse_plan_document
from test_support_review_graph_evidence import _execution_payload, _payload, _save
from test_support_review_graph_handoffs import _delivery_report
from test_support_review_graph_lifecycle import _baseline_mutation_fixture, _baseline_planning_inputs, _compile_repair_fixture_entry, _control_args

if TYPE_CHECKING:
    from collections.abc import Callable

CHANGED_PATHS = ("state.rs", "LICENSE", "cliff.toml", ".codecov.yml")


def _handoff(tmp_path: Path, *, notes: str | None = None, authorization: str = "review-only") -> tuple[str, Path, dict[str, Any], dict[str, dict[str, Any]]]:
    """Record two findings and two distinct validator executions in a real journal."""
    git, repository, template, _before = _baseline_planning_inputs(tmp_path)
    (repository / "state.rs").write_bytes(b"pub fn state() { }\n")
    if notes is not None:
        (repository / "notes.md").write_text(notes, encoding="utf-8")
        template["captured_path_dispositions"][0]["paths"].append("notes.md")
    capture = _scope_data(git, repository, "baseline", None, ())
    local = template["validation_requirements"][0]
    template["validation_requirements"].append(
        {**local, "requirement_id": "doi-metadata", "commands": ["check-doi"], "canonical_recipe": None, "baseline": False}
    )
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    plan = replace(plan, review_lifecycle=replace(plan.review_lifecycle, repairs_completed=2))
    lifecycle, materialized, dispatches = _materialize(tmp_path, capture, plan, authorization=authorization)
    journal = tmp_path / "original.jsonl"
    entries = {entry["node_id"]: entry for entry in materialized["dispatches"]}
    for entry in entries.values():
        dispatch = entry["dispatch"]
        if dispatch["mode"] == "validation":
            failed = "doi-metadata" in dispatch["validation_unit"]["requirement_ids"]
            payload = _execution_payload(entry, "failed" if failed else "passed", int(failed), "1s")
            if failed:
                payload["failure_kind"] = "source"
        elif dispatch["mode"] == "audit":
            payload = _payload(dispatch["owned_paths"], dispatch=dispatch)
            if dispatch["skill_id"] == "rust-invariant-state-transitions":
                command = "git diff --cached -- state.rs"
                payload.update(
                    status="completed",
                    commands_executed=[command],
                    git_dependencies=[{"kind": "index", "command": command, "reason": "Inspect the staged Rust style."}],
                    findings=[
                        {
                            "severity": "P3",
                            "location": "state.rs:1",
                            "summary": summary,
                            "evidence": "Current source contains this style defect.",
                            "remediation": "Fix the affected source.",
                        }
                        for summary in ("Function spelling", "Import spelling")
                    ],
                )
        else:
            continue
        _save(entry, {**lifecycle, "capture": capture}, journal, payload)
    return (
        git,
        repository,
        {**lifecycle, "previous_capture": capture, "journal_path": str(journal), "dispatches_path": str(dispatches), "artifact_store": str(tmp_path / "next")},
        entries,
    )


def _assert_historical_outcomes(report: dict[str, Any], source: list[str], *, content: str) -> None:
    """Check both actual execution outcomes and both pending findings at the original source."""
    history = report["source_history"]
    assert {item["status"] for item in history if item["mode"] == "validation"} == {"passed", "failed"}
    findings = [finding["summary"] for item in history for finding in item["findings"]]
    assert sorted(findings) == ["Function spelling", "Import spelling"]
    for item in history:
        assert item["observed_source_state"] == source
        assert item["source_content"] == content
        assert item["current_disposition"] == "awaiting-verification"
        assert item["reasons"]
        assert Path(item["evidence_source"]["metadata_path"]).is_file()
    assert all(item["status"] == "pending-or-unavailable" for item in report["validation"])
    assert report["graph_proof_status"] == "not-certified"
    assert report["repository_readiness"] == "blocked"


def test_index_transition_keeps_findings_and_validation_history_until_rechecked(tmp_path: Path) -> None:
    git, repository, request, entries = _handoff(tmp_path)
    # Synthesis may already be working from the previous sources.
    synthesis = next(entry for entry in entries.values() if entry["dispatch"]["mode"] == "synthesis")
    runtime.append_journal_event(Path(request["journal_path"]), request, runtime.JournalEventRequest(synthesis["node_id"], "in-flight"))
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    request["new_capture"] = _scope_data(git, repository, "baseline", None, ())
    resumed = runtime.resume_after_external_metadata(request)
    journal_before = Path(resumed["journal_path"]).read_bytes()
    _assert_historical_outcomes(_delivery_report(resumed, tmp_path / "report.json"), request["source_state"], content="unchanged")
    assert Path(resumed["journal_path"]).read_bytes() == journal_before


def test_stopped_handoff_requires_the_retained_staging_chain(tmp_path: Path) -> None:
    git, repository, request, _entries = _handoff(tmp_path)
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    staged = _scope_data(git, repository, "baseline", None, ())
    resumed = runtime.resume_after_external_metadata({**request, "new_capture": staged})
    stopped = runtime.review_control(
        {**resumed["lifecycle_input"], "action": "begin-repair", "authorization": "review-and-fix", "artifact_store": str(tmp_path / "stop")},
        _control_args(tmp_path, resumed),
    )
    (repository / "state.rs").write_bytes(b"pub fn corrected() {}\n")
    verification = {
        **stopped["lifecycle_input"],
        "previous_capture": staged,
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "journal_path": stopped["journal_path"],
        "dispatches_path": stopped["dispatches_path"],
        "artifact_store": str(tmp_path / "verified"),
        "verification_request": "Verify the fix.",
        "post_handoff_changes": "Corrected state.rs.",
    }
    (stage,) = stopped["lifecycle_input"]["external_metadata_transitions"]
    unstage = {"before": stage["after"], "after": stage["before"]}
    with pytest.raises(ValueError, match="staging history of the authoritative stopped handoff"):
        runtime.verify_post_handoff({**verification, "external_metadata_transitions": [stage, unstage, stage]})
    assert runtime.verify_post_handoff(verification)["transition_kind"] == "post-handoff-verification"


def _stop_at_budget(tmp_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Exhaust the repair budget and retain the migrated journal."""
    capture_path = tmp_path / "handoff-capture.json"
    capture_path.write_text(json.dumps(request["previous_capture"]))
    stop = runtime.review_control(
        {
            "plan": request["plan"],
            "source_state": request["source_state"],
            "action": "begin-repair",
            "authorization": "review-and-fix",
            "artifact_store": str(tmp_path / "stopped"),
        },
        _control_args(tmp_path, {**request, "capture_path": str(capture_path)}),
    )
    assert stop["stop_reason"].startswith("repair-budget-exhausted")
    return stop


def test_budget_stop_rejects_truncated_retained_journal_and_accepts_an_exact_copy(tmp_path: Path) -> None:
    git, repository, request, entries = _handoff(tmp_path)
    synthesis = next(entry["node_id"] for entry in entries.values() if entry["dispatch"]["mode"] == "synthesis")
    runtime.append_journal_event(Path(request["journal_path"]), request, runtime.JournalEventRequest(synthesis, "blocked", reason="Synthesis cancelled."))
    stopped = _stop_at_budget(tmp_path, request)
    migrated = Path(stopped["journal_path"])
    copy = tmp_path / "complete.jsonl"
    complete = migrated.read_bytes()
    copy.write_bytes(complete)
    migrated.write_bytes(b"".join(complete.splitlines(keepends=True)[:-1]))
    (repository / "state.rs").write_bytes(b"pub fn corrected() {}\n")
    request.update(
        stopped["lifecycle_input"],
        dispatches_path=stopped["dispatches_path"],
        journal_path=str(migrated),
        new_capture=_scope_data(git, repository, "baseline", None, ()),
        verification_request="Verify the fix.",
        post_handoff_changes="Corrected state.rs.",
    )
    with pytest.raises(ValueError, match="journal outcomes"):
        runtime.verify_post_handoff(request)
    request["journal_path"] = str(copy)
    result = _verify_through_cli(tmp_path, repository, request)
    assert result["transition_kind"] == "post-handoff-verification"
    runtime.append_journal_event(copy, request, runtime.JournalEventRequest(synthesis, "invalidated", reason="Parent closed its blocked synthesis."))
    assert runtime.verify_post_handoff(request) == result


@pytest.mark.parametrize("stop_action", [None, "begin-repair", "advance-after-mutation", "source-only-mutation"])
def test_explicit_post_handoff_check_after_four_staged_edits_reaches_fresh_synthesis(tmp_path: Path, stop_action: str | None) -> None:
    git, repository, request, entries = _handoff(tmp_path)
    prior = request["plan"]["review_lifecycle"]
    if stop_action == "begin-repair":
        stop = _stop_at_budget(tmp_path, request)
        request.update(stop["lifecycle_input"], dispatches_path=stop["dispatches_path"], journal_path=stop["journal_path"])
    protected = Path(request["journal_path"]).read_bytes()
    for path in CHANGED_PATHS:
        with (repository / path).open("ab") as stream:
            stream.write(b"\n")
    _run_test_git(git, "-C", str(repository), "add", "--", *CHANGED_PATHS)
    request.update(
        new_capture=_scope_data(git, repository, "baseline", None, ()),
        verification_request="After reviewing and staging the fixes the maintainer requested final verification.",
        post_handoff_changes="After handoff the requested lint fixes were made in four files.",
        staging_attribution="The maintainer staged the changes.",
        maintainer_reported_ci="The maintainer reports just ci passed on the staged changes.",
    )
    if stop_action in {"advance-after-mutation", "source-only-mutation"}:
        _stop_mutation(tmp_path, request, entries, source_only=stop_action == "source-only-mutation")
    with pytest.raises(ValueError, match="saved journal outcomes"):
        runtime.verify_post_handoff({**request, "journal_path": str(tmp_path / "missing.jsonl")})
    pending = next(entry["node_id"] for entry in entries.values() if entry["dispatch"]["mode"] == "synthesis")
    if stop_action == "begin-repair":
        fork = tmp_path / "different-outcomes.jsonl"
        fork.write_bytes(protected)
        runtime.append_journal_event(fork, request, runtime.JournalEventRequest(pending, "blocked", reason="Synthesis cancelled."))
        with pytest.raises(ValueError, match="journal outcomes"):
            runtime.verify_post_handoff({**request, "journal_path": str(fork)})
    result = _verify_through_cli(tmp_path, repository, request)
    assert result["transition_kind"] == "post-handoff-verification"
    assert Path(request["journal_path"]).read_bytes() == protected
    policy = result["lifecycle_input"]["plan"]["review_lifecycle"]
    assert (policy["repairs_completed"], policy["repair_budget"], policy["budget_extensions"]) == (2, 2, prior["budget_extensions"])
    assert policy["run_control"]["identity"] == prior["run_control"]["identity"]
    assert policy["run_control"]["generation"] != prior["run_control"]["generation"]
    _assert_committed_handoff_replay(tmp_path, request, result, pending)
    unchanged = [entry["node_id"] for entry in entries.values() if entry["dispatch"]["mode"] == "audit" and entry["dispatch"]["owned_paths"] == ["tool.py"]]
    assert unchanged
    assert set(unchanged) <= set(result["preserved_node_ids"])
    initial_report = _delivery_report(result, tmp_path / "pending.json")
    _assert_historical_outcomes(initial_report, request["source_state"], content="changed")
    verification = initial_report["post_handoff_verifications"][0]
    assert verification["maintainer_reported_ci"] == request["maintainer_reported_ci"]
    assert verification["after_state"] == result["current_source_state"]
    lifecycle = {**result["lifecycle_input"], "current_source_state": result["current_source_state"]}
    for entry in result["dispatch_set"]["dispatches"]:
        if entry["node_id"] in result["recheck_node_ids"]:
            _compile_repair_fixture_entry(entry, lifecycle, Path(result["journal_path"]))
    _assert_fresh_synthesis(_delivery_report(result, tmp_path / "final.json"))
    for entry in result["dispatch_set"]["dispatches"]:
        evidence = json.loads(Path(entry["metadata_path"]).read_bytes())["evidence"]
        expected = request["source_state"] if entry["node_id"] in result["preserved_node_ids"] else result["current_source_state"]
        assert evidence["fingerprints"]["after"] == expected
    _cancel_from_parent(tmp_path, request, result)


def _assert_committed_handoff_replay(tmp_path: Path, request: dict[str, Any], result: dict[str, Any], pending: str) -> None:
    """An identical retry can read its receipt after the journal disappears or advances."""
    journal = Path(request["journal_path"])
    saved = journal.rename(tmp_path / "saved-parent.jsonl")
    assert runtime.verify_post_handoff(request) == result
    saved.rename(journal)
    alias = tmp_path / "parent-alias.jsonl"
    alias.symlink_to(journal)
    runtime.append_journal_event(alias, request, runtime.JournalEventRequest(pending, "blocked", reason="Parent worker cancelled."))
    assert not (tmp_path / "parent-alias.jsonl.lock").exists()
    assert runtime.verify_post_handoff(request) == result
    with pytest.raises(ValueError, match="already superseded"):
        runtime.verify_post_handoff({**request, "artifact_store": str(tmp_path / "competing")})
    assert not (tmp_path / "competing").exists()


def _stop_mutation(tmp_path: Path, request: dict[str, Any], entries: dict[str, dict[str, Any]], *, source_only: bool) -> None:
    """Stop an exhausted generation with either an observed journal or one explicitly supplied audit."""
    entry = next(value for value in entries.values() if value["dispatch"]["mode"] == "audit")
    history = (
        {"sources": [{key: entry[key] for key in ("artifact_path", "metadata_path")}]}
        if source_only
        else {key: request[key] for key in ("journal_path", "dispatches_path")}
    )
    stopped = runtime.advance_after_mutation(
        {
            **{key: request[key] for key in ("plan", "source_state", "previous_capture", "new_capture")},
            **history,
            "artifact_store": str(tmp_path / "mutation-stop"),
            "planning_template": {},
            "repair_epoch": 3,
            "authorization_before": "review-and-fix",
            "authorization_after": "review-and-fix",
        }
    )
    assert stopped["stop_reason"].startswith("repair-budget-exhausted")


def _verify_through_cli(tmp_path: Path, repository: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Reject output inside the checkout before admitting the request with an external destination."""
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    checkout_link = tmp_path / "checkout-link"
    checkout_link.symlink_to(repository, target_is_directory=True)
    assert runtime.main(["verify-post-handoff", "--input", str(request_path), "--output", str(checkout_link / "result.json")]) == 2
    assert not (repository / "result.json").exists()
    generation = request["plan"]["review_lifecycle"]["run_control"]["generation"]
    assert not Path(generation["path"]).with_suffix(".extension.json").exists()
    output = tmp_path / "verified.json"
    assert runtime.main(["verify-post-handoff", "--input", str(request_path), "--output", str(output)]) == 0
    return json.loads(output.read_bytes())


def _assert_fresh_synthesis(final_report: dict[str, Any]) -> None:
    """The final report requires fresh judgments and validator-owned current results."""
    assert final_report["incomplete_node_ids"] == []
    assert final_report["remaining_findings"] == []
    assert all(item["current_disposition"] == "rechecked" for item in final_report["source_history"])
    assert all(item["status"] == "passed" for item in final_report["validation"])


def test_verification_cli_retries_interrupted_result_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git, repository, request, _entries = _handoff(tmp_path)
    (repository / "state.rs").write_bytes(b"pub fn corrected() {}\n")
    request.update(
        new_capture=_scope_data(git, repository, "baseline", None, ()), post_handoff_changes="Corrected state.rs.", verification_request="Verify the fix."
    )
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    output = tmp_path / "verified.json"
    args = ["verify-post-handoff", "--input", str(request_path), "--output", str(output)]
    sync_directory = runtime._fsync_directory

    def interrupt_result_sync(directory: Path) -> None:
        if directory == output.parent and output.exists():
            raise KeyboardInterrupt
        sync_directory(directory)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_fsync_directory", interrupt_result_sync)
        with pytest.raises(KeyboardInterrupt):
            runtime.main(args)
    assert not output.exists()
    (repository / "state.rs").write_bytes(b"pub fn later_edit() {}\n")
    with pytest.raises(ValueError, match="already superseded"):
        runtime.verify_post_handoff({**request, "verification_request": "Verify a different request."})
    assert runtime.main(args) == 0
    saved = output.read_bytes()
    assert json.loads(saved)["transition_kind"] == "post-handoff-verification"
    assert runtime.main(args) == 0
    assert output.read_bytes() == saved


def _cancel_from_parent(tmp_path: Path, request: dict[str, Any], result: dict[str, Any]) -> None:
    """Cancellation from the original handoff remains authoritative for the child."""
    runtime.review_control(
        {
            "plan": request["plan"],
            "source_state": request["source_state"],
            "action": "stop",
            "reason": "Stop verification.",
            "artifact_store": str(tmp_path / "cancelled"),
        },
        _control_args(tmp_path, {**request, "capture_path": result["capture_path"]}),
    )
    with pytest.raises(ValueError, match="Stop verification"):
        runtime._require_running_review(result["lifecycle_input"])
    with pytest.raises(ValueError, match="Stop verification"):
        runtime.verify_post_handoff(request)


@pytest.mark.parametrize(
    ("phase", "failure"),
    [("marker", OSError), ("marker", RuntimeError), ("marker", KeyboardInterrupt), ("child-sync", OSError), ("after-commit", KeyboardInterrupt)],
)
def test_failed_verification_publication_preserves_parent_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, failure: type[BaseException]
) -> None:
    git, repository, request, _entries = _handoff(tmp_path)
    (repository / "state.rs").write_bytes(b"pub fn corrected() {}\n")
    request.update(
        new_capture=_scope_data(git, repository, "baseline", None, ()),
        post_handoff_changes="Corrected the function after handoff.",
        verification_request="Please verify the repair.",
    )
    store = Path(request["artifact_store"])
    store.mkdir()
    unrelated = store / "another-run.txt"
    unrelated.write_bytes(b"another proof")
    original_write = runtime._write_bytes_atomically_once

    def fail_commit(path: Path, content: bytes, *, mode: int, before_link: Callable[[], None] | None = None) -> bool:
        """Simulate a persistence failure at the final generation commit."""
        if not path.name.endswith(".extension.json"):
            return original_write(path, content, mode=mode, before_link=before_link)
        if phase == "after-commit":
            original_write(path, content, mode=mode, before_link=before_link)
        raise failure(phase)

    def fail_child_sync(path: Path) -> None:
        """Fail while the new child's resume files still belong to this attempt."""
        assert (path / "capture.json").is_file()
        raise failure(phase)

    with monkeypatch.context() as patch:
        if phase == "child-sync":
            patch.setattr(runtime, "sync_artifact_tree", fail_child_sync)
        else:
            patch.setattr(runtime, "_write_bytes_atomically_once", fail_commit)
        with pytest.raises(failure, match=phase):
            runtime.verify_post_handoff(request)
    if phase == "after-commit":
        with pytest.raises(ValueError, match="superseded"):
            runtime._require_running_review(request)
    else:
        assert list(store.iterdir()) == [unrelated]
        runtime._require_running_review(request)
    result = runtime.verify_post_handoff(request)
    assert result["transition_kind"] == "post-handoff-verification"
    assert unrelated.read_bytes() == b"another proof"


def test_marker_temp_cleanup_failure_rolls_back_before_directory_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "generation.extension.json"
    unlink = Path.unlink

    def fail_first_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if path.suffix == ".tmp" and marker.exists():
            msg = "temporary link removal failed"
            raise OSError(msg)
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_first_cleanup)
        with pytest.raises(OSError, match="temporary link removal failed"):
            runtime._write_review_control_output(marker, {"schema_version": 1})
    assert not list(tmp_path.iterdir())
    runtime._write_review_control_output(marker, {"schema_version": 1})
    assert json.loads(marker.read_bytes()) == {"schema_version": 1}


@pytest.mark.parametrize("extend_budget", [False, True])
def test_late_validation_uses_the_verification_child_grant(tmp_path: Path, *, extend_budget: bool) -> None:
    git, repository, request, parent = _handoff(tmp_path, authorization="review-and-fix")
    (repository / "LICENSE").write_text("Updated historical placeholder.\n")
    request.update(new_capture=_scope_data(git, repository, "baseline", None, ()), post_handoff_changes="Edited LICENSE.", verification_request="Verify.")
    result = runtime.verify_post_handoff(request)
    if extend_budget:
        result = runtime.review_control(
            {
                **result["lifecycle_input"],
                "action": "extend-budget",
                "additional_epochs": 1,
                "user_authorization": "Allow one future repair.",
                "artifact_store": str(tmp_path / "extended"),
            },
            _control_args(tmp_path, result),
        )
    first = result["dispatch_set"]["dispatches"][0]
    assert first == parent[first["node_id"]]
    assert first["dispatch"]["authorization"] == "review-and-fix"
    requirement = {
        **_sparse_plan_document()["validation_requirements"][0],
        "requirement_id": "late-check",
        "expected_evidence": "Collect evidence after the fix.",
        "expected_workspace_effects": [],
        "requires_isolation": False,
        "isolation_root": None,
        "working_directories": [str(repository)],
        "source_state": request["source_state"],
    }
    with pytest.raises(ValueError, match="review-only late validation cannot require post-remediation evidence"):
        runtime.reconcile_validation_requirements({**result["lifecycle_input"], "validation_requirements": [requirement]}, _control_args(tmp_path, result))


def test_staging_after_explicit_repair_keeps_its_upgraded_grant(tmp_path: Path) -> None:
    git, repository, template, before, plan = _baseline_mutation_fixture(tmp_path)
    lifecycle, _entries, dispatches = _materialize(tmp_path, before, plan, authorization="review-and-fix")
    journal = tmp_path / "original.jsonl"
    journal.touch()
    (repository / "LICENSE").write_bytes(b"Updated placeholder.\n")
    handoff_capture = _scope_data(git, repository, "baseline", None, ())
    child = runtime.verify_post_handoff(
        {
            **lifecycle,
            "previous_capture": before,
            "new_capture": handoff_capture,
            "dispatches_path": str(dispatches),
            "journal_path": str(journal),
            "artifact_store": str(tmp_path / "handoff"),
            "post_handoff_changes": "Edited LICENSE.",
            "verification_request": "Verify the edit.",
        }
    )
    (repository / "tool.py").write_bytes(b"value = 3\n")
    repair_capture = _scope_data(git, repository, "baseline", None, ())
    repaired = runtime.advance_after_mutation(
        {
            **child["lifecycle_input"],
            "previous_capture": handoff_capture,
            "new_capture": repair_capture,
            "planning_template": template,
            "changed_paths": ["tool.py"],
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "repair_epoch": 1,
            "artifact_store": str(tmp_path / "repair"),
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    resumed = runtime.resume_after_external_metadata(
        {
            **repaired["lifecycle_input"],
            "previous_capture": repair_capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "dispatches_path": repaired["dispatches_path"],
            "journal_path": repaired["journal_path"],
            "artifact_store": str(tmp_path / "staged"),
        }
    )
    assert {entry["dispatch"]["authorization"] for entry in resumed["dispatch_set"]["dispatches"]} == {"review-and-fix"}


@pytest.mark.parametrize("during", ["packet-read", "child-sync", "marker-preparation"])
def test_verification_rejects_edits_during_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str) -> None:
    git, repository, request, _entries = _handoff(tmp_path)
    source = repository / "state.rs"
    corrected = b"pub fn corrected() {}\n"
    source.write_bytes(corrected)
    request.update(new_capture=_scope_data(git, repository, "baseline", None, ()), post_handoff_changes="Corrected state.rs.", verification_request="Verify.")
    read = runtime._inspection_content
    sync = runtime.sync_artifact_tree
    mkstemp = runtime.tempfile.mkstemp

    def transient_edit(root: Path, path: str, identities: dict[str, str] | None) -> bytes | None:
        if path != "state.rs":
            return read(root, path, identities)
        source.write_bytes(b"pub fn transient() {}\n")
        try:
            return read(root, path, identities)
        finally:
            source.write_bytes(corrected)

    def late_edit(store: Path) -> None:
        sync(store)
        source.write_bytes(b"pub fn changed_late() {}\n")

    def edit_while_preparing_marker(*, prefix: str, suffix: str, **kwargs: object) -> tuple[int, str]:
        if prefix.endswith(".extension.json."):
            source.write_bytes(b"pub fn changed_while_preparing_marker() {}\n")
        directory = kwargs["dir"]
        assert isinstance(directory, Path)
        return mkstemp(prefix=prefix, suffix=suffix, dir=directory)

    with monkeypatch.context() as patch:
        if during == "packet-read":
            patch.setattr(runtime, "_inspection_content", transient_edit)
        elif during == "child-sync":
            patch.setattr(runtime, "sync_artifact_tree", late_edit)
        else:
            patch.setattr(runtime.tempfile, "mkstemp", edit_while_preparing_marker)
        with pytest.raises(ValueError, match="recapture the actual state"):
            runtime.verify_post_handoff(request)
    assert not list(Path(request["artifact_store"]).glob("verification-*"))
    runtime._require_running_review(request)
    source.write_bytes(corrected)
    result = runtime.verify_post_handoff(request)
    packets = [
        entry["dispatch"]["shared_inspection_evidence"]
        for entry in result["dispatch_set"]["dispatches"]
        if entry["node_id"] in result["recheck_node_ids"] and "shared_inspection_evidence" in entry["dispatch"]
    ]
    assert packets
    assert all(json.loads(Path(item["source_packet_path"]).read_bytes())["source_state"] == result["current_source_state"] for item in packets)


@pytest.mark.parametrize("boundary", ["branch", "scope", "user-stop", "missing-grant", "missing-staging"])
def test_verification_requires_authority_and_a_stable_review_boundary(tmp_path: Path, boundary: str) -> None:
    git, repository, request, _entries = _handoff(tmp_path)
    capture_path = tmp_path / "before.json"
    capture_path.write_text(json.dumps(request["previous_capture"]))
    if boundary == "user-stop":
        runtime.review_control(
            {
                "plan": request["plan"],
                "source_state": request["source_state"],
                "action": "stop",
                "reason": "User cancelled this run.",
                "artifact_store": str(tmp_path / "stop"),
            },
            _control_args(tmp_path, {**request, "capture_path": str(capture_path)}),
        )
    if boundary == "branch":
        _run_test_git(git, "-C", str(repository), "switch", "-c", "another-review")
    (repository / "state.rs").write_bytes(b"pub fn renamed() {}\n")
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    request.update(
        new_capture=_scope_data(git, repository, "baseline", None, ("state.rs",) if boundary == "scope" else ()),
        verification_request="Please verify the lint fixes.",
        post_handoff_changes="The requested lint fixes followed the original handoff.",
        staging_attribution="The maintainer staged state.rs.",
    )
    if boundary == "missing-grant":
        del request["verification_request"]
    if boundary == "missing-staging":
        del request["staging_attribution"]
    expected = {
        "branch": "branch",
        "scope": "requested_paths",
        "user-stop": "user-stop",
        "missing-grant": "verification_request",
        "missing-staging": "staging attribution",
    }
    with pytest.raises(ValueError, match=expected[boundary]):
        runtime.verify_post_handoff(request)
    assert not Path(request["artifact_store"]).exists()


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("after", [False, True])
def test_post_handoff_compares_markdown_routing_before_publication(tmp_path: Path, *, before: bool, after: bool) -> None:
    example = "```python\nprint(1)\n```\n"
    git, repository, request, _entries = _handoff(tmp_path, notes="Original prose.\n" + (example if before else ""))
    (repository / "notes.md").write_text("Updated prose.\n" + (example.replace("1", "2") if after else ""), encoding="utf-8")
    request.update(
        new_capture=_scope_data(git, repository, "baseline", None, ()),
        verification_request="Verify the updated notes.",
        post_handoff_changes="The maintainer edited notes.md.",
    )
    if before != after:
        # An unbound hint in the old capture cannot override the original plan's routing evidence.
        request["previous_capture"]["captured_python_example_paths"] = ["notes.md"] if after else []
        with pytest.raises(ValueError, match=r"routing applicability.*restart"):
            runtime.verify_post_handoff(request)
        assert not Path(request["artifact_store"]).exists()
        request["new_capture"]["captured_python_example_paths"] = [] if after else ["notes.md"]
        with pytest.raises(ValueError, match="recapture"):
            runtime.verify_post_handoff(request)
    else:
        result = runtime.verify_post_handoff(request)
        assert result["transition_kind"] == "post-handoff-verification"
        assert result["preserved_node_ids"]
