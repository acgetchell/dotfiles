"""A worker gets one correction with its original evidence and command history intact."""

import io
import json
import shlex
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_plan import plan_from_document
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, STATE_FIXTURE, _captured_rust_repository, _materialize, _sparse_plan_document
from test_support_review_graph_doi import README_CONTENT
from test_support_review_graph_evidence import _compact_audit_payload, _compact_independent_payload
from test_support_review_graph_lifecycle import _late_validation_requirement
from test_support_review_graph_reuse import _proof_fixture


def _entry(tmp_path: Path, mode: str = "independent-review", *, bibliography: bool = False, planned_doi: bool = False) -> dict[str, Any]:
    capture = _captured_rust_repository(tmp_path)
    repository = Path(capture["repository_root"])
    if bibliography or planned_doi:
        git = shutil.which("git")
        assert git is not None
        (repository / "REFERENCES.md").write_bytes(README_CONTENT)
        if planned_doi:
            (repository / "README.md").write_bytes(README_CONTENT)
        capture = _scope_data(git, repository, "baseline", None, (STATE_FIXTURE,))
    choices = _sparse_plan_document()
    if planned_doi:
        choices["validation_requirements"][0].update(
            doi_check={"markdown": "README.md"},
            commands=[],
            expected_workspace_effects=[],
            canonical_recipe=None,
            isolation_root=str(tmp_path / "proof"),
            working_directories=[str(repository)],
            requires_isolation=False,
        )
    choices.update(change_target=f"git diff -- {STATE_FIXTURE}", concrete_change_target=True, scope_mode="baseline")
    planning = bootstrap_document(capture, choices)
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    _, dispatches, _ = _materialize(tmp_path, capture, plan)
    return next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == mode)


def _rejection(
    entry: dict[str, Any], content: bytes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str = "publish-worker-payload"
) -> dict[str, Any]:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content), encoding="utf-8"))
    assert runtime.main([operation, "--input", entry["worker_payload_contract_path"]]) == 2
    return json.loads(capsys.readouterr().err)


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
def test_truncated_first_submission_cannot_start_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str) -> None:
    entry = _entry(tmp_path, mode)
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first = b'{"findings":'
    rejected = _rejection(entry, first, monkeypatch, capsys)
    assert rejected["handoff_attempt"] == 1
    assert rejected["retry_allowed"] is False
    assert "Expecting value" in rejected["message"]
    assert "Stop" in rejected["next_action"]
    (receipt,) = runtime.stdin_rejections(contract)
    assert json.loads(receipt.read_bytes())["payload_digest"] == runtime.digest_bytes(first)
    payload = _compact_audit_payload(entry) if mode == "audit" else _compact_independent_payload(entry["dispatch"])
    payload["commands_executed"] = [shlex.join(entry["dispatch"]["worker_payload_persistence"]["publish_command"])]
    valid = json.dumps(payload).encode()
    preview = _rejection(entry, valid, monkeypatch, capsys, "review-worker-payload-write")
    assert preview["retry_allowed"] is False
    assert runtime.stdin_rejections(contract) == [receipt]
    assert _rejection(entry, valid, monkeypatch, capsys)["retry_allowed"] is False
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize(("mode", "transport"), [("audit", "pipe"), ("independent-review", "file")])
def test_long_worker_ledger_survives_preflight_and_publication(tmp_path: Path, mode: str, transport: str) -> None:
    entry = _entry(tmp_path, mode)
    dispatch = entry["dispatch"]
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    assert "interactive terminal" in view["instructions"]
    assert "truncat" in view["instructions"]
    assert "noninteractive" in view["instructions"]
    assert "registered external file" in view["instructions"]
    assert "retry_allowed is false" in view["instructions"]
    assert view["review_command"] == dispatch["worker_payload_persistence"]["review_command"]
    payload = _compact_audit_payload(entry) if mode == "audit" else _compact_independent_payload(dispatch)
    path = tmp_path / "external input.json"
    redirect = ""
    if transport == "file":
        payload["publication_inputs"] = [{"operation": action, "path": str(path)} for action in ("review", "publish")]
        redirect = " < " + shlex.quote(str(path))
    commands = [view["review_command"], view["publish_command"]]
    payload["commands_executed"] = [f"cat {STATE_FIXTURE}"] * 512 + [shlex.join(command) + redirect for command in commands]
    content = json.dumps(payload).encode()
    assert len(content) > 4096
    assert b"\n" not in content
    if transport == "file":
        path.write_bytes(content)
    for command in commands:
        if transport == "file":
            with path.open("rb") as source:
                run = subprocess.run(command, stdin=source, capture_output=True, check=False, timeout=30)  # noqa: S603
        else:
            run = subprocess.run(command, input=content, capture_output=True, check=False, timeout=30)  # noqa: S603
        assert run.returncode == 0, run.stderr
        if command == view["review_command"]:
            assert not Path(entry["worker_payload_path"]).exists()
        else:
            assert json.loads(run.stdout)["worker_payload_digest"] == runtime.digest_bytes(content)
    assert not runtime.stdin_rejections(dispatch)
    assert Path(entry["worker_payload_path"]).read_bytes() == content


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("failure", ["history", "schema", "truncated"])
def test_second_distinct_rejection_is_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, failure: str
) -> None:
    entry = _entry(tmp_path, mode)
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _compact_audit_payload(entry) if mode == "audit" else _compact_independent_payload(dispatch)
    publish = shlex.join(dispatch["worker_payload_persistence"]["publish_command"])
    payload["commands_executed"] = [publish]
    first = json.dumps({**payload, "unknown_field": True}).encode()
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field") as original:
        runtime.publish_worker_payload_bytes(contract, first)
    assert getattr(original.value, "retry_allowed", None) is True
    (receipt,) = runtime.stdin_rejections(contract)
    saved = receipt.read_bytes()
    assert json.loads(saved)["retry_allowed"] is True
    replay = _rejection(entry, first, monkeypatch, capsys)
    assert replay["handoff_attempt"] == 1
    assert replay["retry_allowed"] is True
    assert runtime.stdin_rejections(contract) == [receipt]

    payload["commands_executed"].append(publish)
    invalid = {"commands_executed": ["cat unrelated.txt", publish]} if failure == "history" else {"other_unknown_field": True}
    second = b'{"findings":' if failure == "truncated" else json.dumps({**payload, **invalid}).encode()
    diagnostic = _rejection(entry, second, monkeypatch, capsys)
    (terminal,) = set(runtime.stdin_rejections(contract)) - {receipt}
    terminal_receipt = json.loads(terminal.read_bytes())
    assert terminal_receipt["retry_allowed"] is False
    assert terminal_receipt["payload_digest"] == runtime.digest_bytes(second)
    assert diagnostic["handoff_attempt"] == diagnostic["maximum_handoff_attempts"] == 2
    assert diagnostic["retry_allowed"] is False
    preview = _rejection(entry, first, monkeypatch, capsys, "review-worker-payload-write")
    assert preview["handoff_attempt"] == 2
    assert preview["retry_allowed"] is False
    if failure == "history":
        assert "publication correction" in diagnostic["message"]
    with pytest.raises(ValueError, match="correction exhausted") as exhausted:
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert getattr(exhausted.value, "attempt", None) == 2
    assert getattr(exhausted.value, "retry_allowed", None) is False
    assert set(runtime.stdin_rejections(contract)) == {receipt, terminal}
    assert receipt.read_bytes() == saved
    assert not Path(entry["worker_payload_path"]).exists()


def _finding() -> dict[str, str]:
    return {
        "severity": "P2",
        "location": STATE_FIXTURE + ":1",
        "summary": "Parser accepts a suffix.",
        "evidence": "The parser returns the prefix.",
        "impact": "Malformed input is accepted.",
        "owner": "python.parse",
    }


type FindingSubmission = tuple[dict[str, Any], dict[str, Any], str]


@pytest.fixture
def finding_submission(tmp_path: Path, mode: str) -> FindingSubmission:
    """Start each case with a private history and one valid finding."""
    entry = _entry(tmp_path, mode)
    publish = shlex.join(entry["dispatch"]["worker_payload_persistence"]["publish_command"])
    if mode == "audit":
        payload = _compact_audit_payload(entry)
        finding = {"location": payload["files_inspected"][0], "severity": "P2", "summary": "Issue", "evidence": "Observed", "remediation": "Fix"}
    else:
        payload = _compact_independent_payload(entry["dispatch"])
        finding = {**_finding(), "remediation": "Reject the suffix."}
    payload.update(status="completed", findings=[finding], commands_executed=[publish])
    return entry, payload, publish


def _publish_correction(submission: FindingSubmission) -> None:
    """Preserve the original command ledger and verify the exact corrected bytes."""
    entry, payload, publish = submission
    payload["commands_executed"].append(publish)
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    corrected = json.dumps(payload).encode()
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected


@pytest.mark.parametrize(
    ("mode", "field", "invalid"),
    [
        *[("audit", field, "First line\nSecond line") for field in ("summary", "evidence", "remediation")],
        pytest.param("audit", "summary", [], id="empty-wrapper"),
        pytest.param("audit", "summary", 42, id="numeric-summary"),
        pytest.param("independent-review", "summary", "First line\nSecond line", id="independent-multiline"),
        pytest.param("independent-review", "impact", "First line\rSecond line", id="independent-impact"),
    ],
)
def test_immutable_finding_text_is_terminal(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str, invalid: object
) -> None:
    entry, payload, publish = finding_submission
    finding = payload["findings"][0]
    finding[field] = invalid
    original = json.dumps(payload).encode()
    rejected = _rejection(entry, original, monkeypatch, capsys)
    if entry["dispatch"]["mode"] == "audit" and isinstance(invalid, str):
        assert field in rejected["message"]
    else:
        assert [item["path"] for item in rejected["diagnostics"]] == [f"$.findings[0].{field}"]
    assert rejected["retry_allowed"] is False
    (receipt,) = runtime.stdin_rejections(entry["dispatch"])
    saved = json.loads(receipt.read_bytes())
    assert saved["retry_allowed"] is False
    assert saved["payload_digest"] == runtime.digest_bytes(original)
    finding[field] = "First line Second line"
    payload["commands_executed"].append(publish)
    assert _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)["retry_allowed"] is False
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize(
    ("submitted", "repairable"),
    [
        pytest.param(["First line\nSecond line"], False, id="wrapped-multiline"),
        pytest.param(["Single line"], True, id="wrapped-single-line"),
        pytest.param("Parser accepts a suffix", False, id="free-text-finding"),
        pytest.param("  ", True, id="blank-finding"),
    ],
)
def test_finding_correction_preserves_submitted_text(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], submitted: list[str] | str, *, repairable: bool
) -> None:
    entry, payload, publish = finding_submission
    finding = payload["findings"][0]
    if isinstance(submitted, list):
        (finding["summary"],) = submitted
        payload["findings"][0] = {**finding, "summary": submitted}
    else:
        payload["findings"][0] = submitted
    rejected = _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)
    assert rejected["retry_allowed"] is repairable
    (receipt,) = runtime.stdin_rejections(entry["dispatch"])
    assert json.loads(receipt.read_bytes())["retry_allowed"] is repairable
    payload["findings"][0] = finding
    if repairable:
        _publish_correction(finding_submission)
    else:
        payload["commands_executed"].append(publish)
        assert _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)["retry_allowed"] is False
        assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize(
    ("mode", "changes", "message"),
    [
        ("independent-review", {"findings": []}, "completed independent review requires at least one finding"),
        ("independent-review", {"status": "no-findings"}, "independent no-findings artifact requires the exact No findings. assertion"),
        ("audit", {"status": "no-findings"}, "no-findings payload cannot contain findings"),
        (
            "independent-review",
            {"status": "no-findings", "findings": [], "limitations": ["unresolved"]},
            "accepted independent review must not contain limitations",
        ),
        ("independent-review", {"limitations": ["unresolved"]}, "accepted independent review must not contain limitations"),
        ("independent-review", {"status": "blocked", "limitations": []}, "blocked independent review requires one concrete limitation"),
        ("independent-review", {"adversarial_checks": []}, "missing dispatched checks"),
    ],
    ids=["empty-findings", "unexpected-finding", "audit-finding", "no-findings-with-limit", "completed-with-limit", "blocked-without-limit", "empty-checks"],
)
def test_contradictory_judgments_are_terminal(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], changes: dict[str, object], message: str
) -> None:
    _, payload, _ = finding_submission
    _assert_terminal(finding_submission, payload | changes, message, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["independent-review"])
@pytest.mark.parametrize("defect", ["partial", "duplicate", "outside", "blocked", "number", "mixed", "null"])
def test_only_bound_check_conflicts_prevent_correction(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], defect: str
) -> None:
    _, payload, _ = finding_submission
    checks = payload["adversarial_checks"]
    if defect in {"number", "mixed", "null"}:
        original = deepcopy(payload)
        paths = checks[0]["inspected_paths"]
        original["adversarial_checks"][0]["inspected_paths"] = [42, *paths] if defect == "mixed" else [42 if defect == "number" else None]
        if defect != "null":
            _assert_terminal(finding_submission, original, "$.adversarial_checks[0].inspected_paths[0]", monkeypatch, capsys)
        else:
            _assert_recoverable(finding_submission, original, monkeypatch, capsys)
        return
    if defect == "blocked":
        payload.update(status="blocked", limitations=["Inspection incomplete"], adversarial_checks=[])
        _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)
        return
    if defect == "outside":
        invalid = [checks[0] | {"inspected_paths": ["outside.rs"]}, *checks[1:]]
    else:
        invalid = checks[:-1] if defect == "partial" else [*checks, checks[0]]
    _assert_terminal(finding_submission, payload | {"adversarial_checks": invalid}, "adversarial_checks", monkeypatch, capsys)


def _assert_recoverable(submission: FindingSubmission, original: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """An advertised correction must actually publish with the original evidence."""
    entry, _, _ = submission
    assert _rejection(entry, json.dumps(original).encode(), monkeypatch, capsys)["retry_allowed"] is True
    (receipt,) = runtime.stdin_rejections(entry["dispatch"])
    assert json.loads(receipt.read_bytes())["retry_allowed"] is True
    _publish_correction(submission)


def _assert_terminal(
    submission: FindingSubmission, original: dict[str, Any], message: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The original rejection, sealed receipt and subsequent preview must agree."""
    entry, payload, publish = submission
    content = json.dumps(original).encode()
    rejected = _rejection(entry, content, monkeypatch, capsys)
    if "diagnostics" in rejected:
        assert message in [diagnostic["path"] for diagnostic in rejected["diagnostics"]]
    else:
        assert message in rejected["message"]
    assert rejected["handoff_attempt"] == 1
    assert rejected["retry_allowed"] is False
    (receipt,) = runtime.stdin_rejections(entry["dispatch"])
    saved = json.loads(receipt.read_bytes())
    assert saved["payload_digest"] == runtime.digest_bytes(content)
    assert saved["retry_allowed"] is False
    payload["commands_executed"].append(publish)
    preview = _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys, "review-worker-payload-write")
    assert preview["retry_allowed"] is False
    assert runtime.stdin_rejections(entry["dispatch"]) == [receipt]
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("mode", ["independent-review"])
@pytest.mark.parametrize("field", ["before_state", "after_state"])
def test_bound_observation_must_match_dispatch(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    _, payload, _ = finding_submission
    original = payload | {field: [runtime.digest_bytes(b"different"), *payload[field][1:]]}
    _assert_terminal(finding_submission, original, field, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("case", ["outside", "duplicate"])
def test_correction_preserves_owned_reads(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    _, payload, _ = finding_submission
    paths = payload["files_inspected"]
    if case == "outside":
        _assert_terminal(finding_submission, payload | {"files_inspected": [*paths, "outside.rs"]}, "files_inspected", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, payload | {"files_inspected": [*paths, paths[0]]}, monkeypatch, capsys)


def _planned_request(entry: dict[str, Any]) -> dict[str, Any]:
    planned = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    return {
        "requirement_id": planned["requirement_ids"][0],
        "planned_validation_digest": planned["planned_validation_digest"],
        "owner": "review-validator",
        "reason": "Check the regression.",
        "expected_evidence": "The check passes.",
    }


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("case", ["unknown", "incomplete", "missing-reason", "mixed-scope"])
def test_bound_handoff_destination(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    destination = entry["dispatch"]["handoff_destinations"][0]["catalog_id"]
    handoff = {"catalog_id": destination, "observed_trigger": "API change", "reason": "Verify consumers", "scope": payload["files_inspected"]}
    payload["handoffs"] = [handoff]
    original = deepcopy(payload)
    if case == "mixed-scope":
        original["handoffs"][0]["scope"] = [7, *handoff["scope"]]
        if entry["dispatch"]["mode"] == "audit":
            _assert_recoverable(finding_submission, original, monkeypatch, capsys)
        else:
            _assert_terminal(finding_submission, original, "$.handoffs[0].scope[0]", monkeypatch, capsys)
        return
    if case != "unknown":
        del original["handoffs"][0]["reason"]
    if case == "missing-reason":
        _assert_recoverable(finding_submission, original, monkeypatch, capsys)
        return
    original["handoffs"][0]["catalog_id"] = "unknown.destination"
    message = "$.handoffs[0].reason" if case == "incomplete" else "unknown handoff catalog IDs"
    _assert_terminal(finding_submission, original, message, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("case", ["prohibited", "allowed"])
def test_bound_command_history(finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str) -> None:
    entry, payload, _ = finding_submission
    command = entry["dispatch"]["command_policy"]["prohibited_commands"][0]
    if case == "prohibited":
        original = payload | {"commands_executed": [command, *payload["commands_executed"]]}
        _assert_terminal(finding_submission, original, "commands owned by planned validators", monkeypatch, capsys)
        return
    payload["commands_executed"].insert(0, f"cat {payload['files_inspected'][0]}")
    _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)


def test_custom_handoff_catalog_survives_evidence_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = json.loads(ROUTING_CATALOG.read_bytes())
    destination = next(item for item in catalog["entries"] if item["skill_id"] == "python-api-design")
    excluded = destination["catalog_id"]
    destination["catalog_id"] = "custom.api"
    custom = tmp_path / "catalog.json"
    custom.write_text(json.dumps(catalog), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "DEFAULT_ROUTING_CATALOG", custom)
        entry = _entry(tmp_path)
    dispatch = entry["dispatch"].copy()
    state = dispatch["source_state"]
    dispatch.update(before_state=state, after_state=state)
    payload = _compact_independent_payload(dispatch)
    payload["handoffs"] = [{"catalog_id": "custom.api", "observed_trigger": "API change", "reason": "Check callers", "scope": [STATE_FIXTURE]}]
    document = {"dispatch": dispatch, "payload": payload}
    content, metadata = runtime.compile_independent_payload(document)
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    assert runtime._load_evidence_source(entry, require_normalized=True).to_document() == metadata["normalized_record"]
    payload["handoffs"][0]["catalog_id"] = excluded
    with pytest.raises(ValueError, match="unknown handoff catalog IDs"):
        runtime.compile_independent_payload(document)


@pytest.mark.parametrize("mode", ["independent-review"])
@pytest.mark.parametrize("case", ["duplicate", "quoted", "number", "null"])
def test_native_handoff_correction(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    destination = entry["dispatch"]["handoff_destinations"][0]["catalog_id"]
    handoff = {"catalog_id": f"`{destination}`", "observed_trigger": "API change", "reason": "Verify consumers", "scope": [STATE_FIXTURE]}
    payload["handoffs"] = [handoff]
    if case in {"number", "null"}:
        original = payload | {"handoffs": [handoff | {"scope": [42 if case == "number" else None]}]}
        if case == "number":
            _assert_terminal(finding_submission, original, "$.handoffs[0].scope[0]", monkeypatch, capsys)
        else:
            _assert_recoverable(finding_submission, original, monkeypatch, capsys)
        return
    if case == "duplicate":
        original = payload | {"handoffs": [handoff | {"catalog_id": destination, "scope": [STATE_FIXTURE, STATE_FIXTURE]}]}
        _assert_terminal(finding_submission, original, "unique portable repository-relative paths", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["inspected", "omitted", "all-omitted-completed"])
def test_bound_limitation_must_name_an_omitted_path(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    _, payload, _ = finding_submission
    limitation = {"path": payload["files_inspected"][0], "reason": "Unavailable"}
    if case == "inspected":
        _assert_terminal(finding_submission, payload | {"scope_limitations": [limitation]}, "must name omitted owned paths", monkeypatch, capsys)
        return
    payload.update(status="blocked", files_inspected=[], findings=[], scope_limitations=[limitation], limitations=["Missing source"])
    if case == "all-omitted-completed":
        _assert_terminal(finding_submission, payload | {"status": "completed", "limitations": []}, "files_inspected must not be empty", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)


def test_reinspection_can_retain_all_owned_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _, entry, _, payload = _proof_fixture(tmp_path, validation_change="commandless")
    dispatch = entry["dispatch"]
    candidate = dispatch["coverage_reuse"]["validation_reassessment"][0]
    judgment = {key: candidate[key] for key in ("requirement_id", "original_planned_validation_digest", "replacement_planned_validation_digest")}
    judgment.update(
        disposition="reinspect", contract_assessment="Rechecked both files.", native_limitations="CI pending.", handoff_assessment="Retain handoff."
    )
    publish = shlex.join(dispatch["worker_payload_persistence"]["publish_command"])
    payload.update(files_inspected=dispatch["owned_paths"], validation_reassessments=[judgment], commands_executed=[publish])
    _assert_recoverable((entry, payload, publish), payload | {"unknown_field": True}, monkeypatch, capsys)


@pytest.mark.parametrize("field", ["handoffs", "validation_requirements"])
@pytest.mark.parametrize("missing", [True, False])
def test_delta_obligations_can_fill_missing_arrays_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str, *, missing: bool
) -> None:
    _, entry, _, payload = _proof_fixture(tmp_path)
    publish = shlex.join(entry["dispatch"]["worker_payload_persistence"]["publish_command"])
    payload["commands_executed"] = [publish]
    original = payload.copy()
    if missing:
        del original[field]
        _assert_recoverable((entry, payload, publish), original, monkeypatch, capsys)
        return
    original[field] = []
    _assert_terminal((entry, payload, publish), original, "delta review must reconcile", monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["changes", "uncertainty", "valid"])
def test_read_only_audit_caveats(finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str) -> None:
    _, payload, _ = finding_submission
    if case == "changes":
        change = {"files": [STATE_FIXTURE], "finding_ids": ["f1"], "what_changed": "Edit", "why": "Repair", "contract_preserved": "Yes"}
        _assert_terminal(finding_submission, payload | {"changes": [change]}, "read-only payload cannot contain changes", monkeypatch, capsys)
        return
    payload["unresolved_uncertainties"] = [{"kind": "semantic", "reason": "Needs inspection"}]
    if case == "uncertainty":
        original = payload | {"unresolved_uncertainties": [{"kind": "semantic", "reason": "first\nsecond"}]}
        _assert_terminal(finding_submission, original, "reason must be nonblank", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["matching", "missing", "multiline"])
def test_bound_validation_limits(finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str) -> None:
    entry, payload, _ = finding_submission
    request = _planned_request(entry)
    payload["validation_limits"] = [{"requirement_id": request["requirement_id"], "status": "unavailable", "environment": "CI", "reason": "Offline"}]
    payload["validation_requirements"] = [request]
    if case == "multiline":
        original = deepcopy(payload)
        original["validation_limits"][0]["reason"] = "first\nsecond"
        _assert_terminal(finding_submission, original, "reason must be nonblank", monkeypatch, capsys)
        return
    if case == "missing":
        _assert_terminal(finding_submission, payload | {"validation_requirements": []}, "validation_limits must reference", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)


@pytest.mark.parametrize("case", ["command-id", "blank-environment", "new", "planned-doi", "planned-reference"])
def test_doi_execution_correction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str) -> None:
    entry = _entry(tmp_path, "audit", bibliography=True, planned_doi=case.startswith("planned-"))
    publish = shlex.join(entry["dispatch"]["worker_payload_persistence"]["publish_command"])
    payload = _compact_audit_payload(entry, commands=(publish,))
    submission = entry, payload, publish
    root = Path(entry["dispatch"]["repository_root"])
    request = _late_validation_requirement()
    del request["commands"]
    request.update(doi_check={"markdown": "REFERENCES.md"}, working_directory=str(root))
    payload["validation_requirements"] = [request]
    if case.startswith("planned-"):
        reference = _planned_request(entry)
        payload["validation_requirements"] = [reference]
        if case == "planned-reference":
            _assert_recoverable(submission, payload | {"unknown_field": True}, monkeypatch, capsys)
            return
        request.update(requirement_id=reference["requirement_id"], environment="current host")
        _assert_terminal(submission, payload | {"validation_requirements": [request]}, "conflicting planned validation identity", monkeypatch, capsys)
        return
    if case == "new":
        _assert_recoverable(submission, payload | {"unknown_field": True}, monkeypatch, capsys)
        return
    change = {"requirement_id": _planned_request(entry)["requirement_id"]} if case == "command-id" else {"environment": " "}
    message = "conflicting planned validation identity" if case == "command-id" else "environment must be nonblank"
    _assert_terminal(submission, payload | {"validation_requirements": [request | change]}, message, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["commands", "environment", "dependency_policy", "working_directory", "matching"])
def test_partial_execution_must_match_dispatched_identity(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    requirement = _planned_request(entry)
    del requirement["planned_validation_digest"]
    unit = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    identity = json.loads(Path(unit["execution_identity_reference"]["path"]).read_bytes())
    requirement.update(working_directory=identity["working_directories"][0], **{key: identity[key] for key in ("commands", "environment", "dependency_policy")})
    payload["validation_requirements"] = [requirement]
    original = deepcopy(payload)
    request = original["validation_requirements"][0]
    del request["reason"]
    if case == "matching":
        _assert_recoverable(finding_submission, original, monkeypatch, capsys)
        return
    request[case] = {"commands": ["other"], "dependency_policy": "continue-independent"}.get(case, "different")
    _assert_terminal(finding_submission, original, "$.validation_requirements[0].reason", monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["reserved", "available", "numeric", "null"])
def test_partial_validation_slots(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    planned = _planned_request(entry)
    payload["validation_requirements"] = [planned]
    if case in {"numeric", "null"}:
        original = payload | {"validation_requirements": [42 if case == "numeric" else None]}
        if case == "numeric":
            _assert_terminal(finding_submission, original, "$.validation_requirements[0]", monkeypatch, capsys)
            return
    else:
        partial = planned.copy()
        del partial["requirement_id"]
        if case == "reserved":
            original = payload | {"validation_requirements": [planned, partial]}
            _assert_terminal(finding_submission, original, "$.validation_requirements[1].requirement_id", monkeypatch, capsys)
            return
        original = payload | {"validation_requirements": [partial]}
    _assert_recoverable(finding_submission, original, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("case", ["typo", "blank", "wrapped", "omitted"])
def test_correction_preserves_supplied_identifiers(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    if entry["dispatch"]["mode"] == "audit":
        collection, key, typo = "validation_requirements", "planned_validation_digest", "sha256:bad"
        payload[collection] = [_planned_request(entry)]
        index = 0
    else:
        collection, key, typo = "adversarial_checks", "check_id", "platforms"
        index = next(i for i, check in enumerate(payload[collection]) if check[key] == "platform")
    original = deepcopy(payload)
    record = original[collection][index]
    if case == "typo":
        record[key] = typo
        _assert_terminal(finding_submission, original, f"$.{collection}[{index}].{key}", monkeypatch, capsys)
        return
    if case == "omitted":
        del record[key]
    else:
        record[key] = [record[key]] if case == "wrapped" else " "
    _assert_recoverable(finding_submission, original, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["relative", "incomplete-relative", "absolute"])
def test_proposed_output_path_correction(
    finding_submission: FindingSubmission, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    _, payload, _ = finding_submission
    request = _late_validation_requirement() | {"output_paths": [str(tmp_path / "report.json")]}
    payload["validation_requirements"] = [request]
    if case == "absolute":
        _assert_recoverable(finding_submission, payload | {"unknown_field": True}, monkeypatch, capsys)
        return
    invalid = request | {"output_paths": ["report.json"]}
    message = "proposed output_paths must be absolute"
    if case == "incomplete-relative":
        del invalid["reason"]
        message = "$.validation_requirements[0].reason"
    _assert_terminal(finding_submission, payload | {"validation_requirements": [invalid]}, message, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["duplicate", "both-partial", "distinct"])
def test_partial_request_ids_must_be_unique(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    planned = _planned_request(entry)
    proposed = _late_validation_requirement()
    payload["validation_requirements"] = [planned, proposed]
    if case == "both-partial":
        original = payload | {"validation_requirements": [{"requirement_id": "same"}] * 2}
        _assert_terminal(finding_submission, original, "$.validation_requirements[0].reason", monkeypatch, capsys)
        return
    partial = planned.copy() if case == "duplicate" else proposed.copy()
    del partial["reason"]
    original = payload | {"validation_requirements": [planned, partial]}
    if case == "duplicate":
        _assert_terminal(finding_submission, original, "$.validation_requirements[1].reason", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, original, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("case", ["mixed", "invalid", "blank", "wrapped"])
def test_partial_request_must_fit_one_variant(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    entry, payload, _ = finding_submission
    proposed = _late_validation_requirement()
    payload["validation_requirements"] = [proposed]
    if case == "mixed":
        request = _planned_request(entry) | {"commands": proposed["commands"]}
        _assert_terminal(finding_submission, payload | {"validation_requirements": [request]}, "$.validation_requirements[0].commands", monkeypatch, capsys)
        return
    policy = {"invalid": "stop", "blank": " ", "wrapped": [proposed["dependency_policy"]]}[case]
    original = payload | {"validation_requirements": [proposed | {"dependency_policy": policy}]}
    if case == "invalid":
        _assert_terminal(finding_submission, original, "$.validation_requirements[0].dependency_policy", monkeypatch, capsys)
        return
    _assert_recoverable(finding_submission, original, monkeypatch, capsys)


@pytest.mark.parametrize("mode", ["audit"])
@pytest.mark.parametrize("defect", ["reason", "expected_evidence", "digest", "missing", "missing-with-conflict", "restore"])
def test_bound_validation_request_corrections(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], defect: str
) -> None:
    entry, payload, _ = finding_submission
    request = _planned_request(entry)
    payload["validation_requirements"] = [request]
    if defect == "restore":
        planned = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
        path = Path(planned["execution_identity_reference"]["path"])
        backup = path.rename(path.with_suffix(".saved"))
        content = json.dumps(payload).encode()
        assert _rejection(entry, content, monkeypatch, capsys)["retry_allowed"] is False
        (receipt,) = runtime.stdin_rejections(entry["dispatch"])
        assert json.loads(receipt.read_bytes())["requires_dispatch_restore"] is True
        backup.rename(path)
        contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
        assert runtime.publish_worker_payload_bytes(contract, content)["status"] == "published"
        assert Path(entry["worker_payload_path"]).read_bytes() == content
    elif defect == "missing-with-conflict":
        invalid = request | {"planned_validation_digest": runtime.digest_bytes(b"different")}
        del invalid["reason"]
        _assert_terminal(finding_submission, payload | {"validation_requirements": [invalid]}, "$.validation_requirements[0].reason", monkeypatch, capsys)
    elif defect == "missing":
        reason = request.pop("reason")
        assert _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)["retry_allowed"] is True
        request["reason"] = reason
        _publish_correction(finding_submission)
    else:
        change = {"planned_validation_digest": runtime.digest_bytes(b"different")} if defect == "digest" else {defect: "First line\nSecond line"}
        _assert_terminal(finding_submission, payload | {"validation_requirements": [request | change]}, defect, monkeypatch, capsys)


@pytest.mark.parametrize(
    ("mode", "changes", "expected"),
    [
        pytest.param("independent-review", {"status": "complete"}, ("$.status", "unknown value 'complete'", False), id="invalid-status"),
        pytest.param("independent-review", {"limitations": [42]}, ("$.limitations[0]", "observed integer", False), id="numeric-limit"),
        pytest.param("independent-review", {"status": "blocked", "limitations": [42]}, ("$.limitations[0]", "observed integer", False), id="blocked-numeric"),
        pytest.param("independent-review", {"limitations": [None]}, ("$.limitations[0]", "observed null", True), id="placeholder-limit"),
        *[
            pytest.param(
                "independent-review", {"no_finding_evidence": [value]}, ("$.no_finding_evidence[0]", r"does not match ^[^\r\n]*\S[^\r\n]*$", allowed), id=name
            )
            for value, allowed, name in (("two\nlines", False, "multiline-evidence"), (" ", True, "blank-evidence"))
        ],
        *[
            pytest.param("independent-review", {field: text}, (f"$.{field}", r"does not match ^[^\r\n]*\S[^\r\n]*$", repairable), id=field)
            for field, text, repairable in (("branches", "a\nb", False), ("tests", "a\rb", False), ("boundary_cases", "a\nb", False), ("tests", " ", True))
        ],
    ],
)
def test_invalid_judgment_fields_preserve_supplied_values(
    finding_submission: FindingSubmission,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
    expected: tuple[str, str, bool],
) -> None:
    entry, payload, _ = finding_submission
    path, message, repairable = expected
    original = json.dumps(payload | changes).encode()
    rejected = _rejection(entry, original, monkeypatch, capsys)
    (diagnostic,) = rejected["diagnostics"]
    assert (diagnostic["path"], diagnostic["message"]) == (path, message)
    assert rejected["handoff_attempt"] == 1
    assert rejected["retry_allowed"] is repairable
    (receipt,) = runtime.stdin_rejections(entry["dispatch"])
    saved = json.loads(receipt.read_bytes())
    assert saved["payload_digest"] == runtime.digest_bytes(original)
    assert saved["retry_allowed"] is repairable
    assert not Path(entry["worker_payload_path"]).exists()
    if repairable:
        _publish_correction(finding_submission)


@pytest.mark.parametrize(
    ("mode", "missing"),
    [
        ("audit", "evidence"),
        ("independent-review", "evidence"),
        ("independent-review", "findings"),
        ("independent-review", "adversarial_checks"),
        ("independent-review", "before_state"),
        ("independent-review", "after_state"),
        ("independent-review", "branches"),
        ("audit", "handoffs"),
        ("independent-review", "limitations"),
        ("independent-review", "status"),
    ],
)
def test_missing_judgment_fields_can_be_supplied(
    finding_submission: FindingSubmission, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    entry, payload, _ = finding_submission
    if missing == "handoffs":
        payload["findings"] = []
    if missing in {"limitations", "status"}:
        payload.update(status="blocked", limitations=["unresolved"])
    owner = payload["findings"][0] if missing == "evidence" else payload
    value = owner.pop(missing)
    rejected = _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)
    assert rejected["retry_allowed"] is True
    owner[missing] = "Observed" if missing == "evidence" else value
    _publish_correction(finding_submission)


def test_malformed_mode_keeps_the_schema_rejection(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "invalid.json"
    path.write_text('{"mode": [], "handoff_attempt": 2}')
    assert runtime.main(["preflight-validation", "--input", str(path), "--output", str(tmp_path / "report.json")]) == 2
    report = json.loads(capsys.readouterr().err)
    assert report["diagnostics"]
    assert report["retry_allowed"] is False


@pytest.mark.parametrize("mode", ["audit"])
def test_audit_correction_retains_failed_preview(finding_submission: FindingSubmission) -> None:
    entry, payload, publish = finding_submission
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    review = shlex.join(entry["dispatch"]["worker_payload_persistence"]["review_command"])
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field"):
        runtime.publish_worker_payload_bytes(contract, json.dumps({**payload, "unknown_field": True}).encode())
    (receipt,) = runtime.stdin_rejections(contract)
    original = receipt.read_bytes()
    payload["commands_executed"].extend([review, publish])
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field"):
        runtime.review_worker_payload_write(contract, json.dumps({**payload, "unknown_field": True}).encode())
    payload["commands_executed"].insert(-1, review)
    corrected = json.dumps(payload).encode()
    runtime.review_worker_payload_write(contract, corrected)
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected
    assert runtime.stdin_rejections(contract) == [receipt]
    assert receipt.read_bytes() == original


def test_bound_execution_view_replays_the_original_command_layout(tmp_path: Path) -> None:
    entry = _entry(tmp_path, "audit")
    current = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    assert current["review_command"] == entry["dispatch"]["worker_payload_persistence"]["review_command"]
    # Older canonical inputs bound the guidance, but exposed only publish_command at the top level.
    entry.pop("execution_view_version", None)
    entry["execution_view_instructions"] = "Retained original guidance."
    canonical = json.dumps(entry, sort_keys=True).encode()
    expected = {key: value for key, value in current.items() if key != "review_command"}
    expected["instructions"] = entry["execution_view_instructions"]
    expected["canonical_input"]["digest"] = runtime.digest_bytes(canonical)
    assert runtime.execution_view_bytes(entry, canonical) == (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode()


def test_audit_explains_evidence_constraints_before_publication(tmp_path: Path) -> None:
    entry = _entry(tmp_path, "audit")
    instructions = json.loads(Path(entry["worker_execution_path"]).read_bytes())["instructions"]
    assert "each finding field on one nonblank line" in instructions
    assert "all reads before publishing" in instructions


def test_independent_recovery_is_visible_before_publication(tmp_path: Path) -> None:
    entry = _entry(tmp_path)
    dispatch = entry["dispatch"]
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    instructions = view["instructions"]
    assert shlex.join(dispatch["worker_payload_persistence"]["review_command"]) in instructions
    assert "before the first publication" in instructions
    assert "typed-results.md" in instructions
    assert "read on rejection" not in Path(dispatch["skill_path"]).read_text(encoding="utf-8")
    for field in dispatch["payload_schema"]["required_shape"]["findings"][0]:
        assert field in instructions
    assert "python.parse" in instructions
    assert "remediation" in entry["worker_prompt"]


@pytest.mark.parametrize("previews", [1, 2])
def test_independent_direct_stdin_keeps_guide_and_preflight_through_compilation(tmp_path: Path, previews: int) -> None:
    entry = _entry(tmp_path)
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    operations = dispatch["worker_payload_persistence"]
    review, publish = (shlex.join(operations[key]) for key in ("review_command", "publish_command"))
    guide = str(SKILL_ROOT / "review-graph/references/typed-results.md")
    read = shlex.join(["cat", "--", guide])
    payload = _compact_independent_payload(dispatch)
    payload["nearby_contract_owners"].append(guide)
    payload.update(status="completed", findings=[_finding()], commands_executed=[read, publish])
    first = json.dumps(payload).encode()
    with pytest.raises(runtime.SchemaValidationError, match="remediation"):
        runtime.publish_worker_payload_bytes(contract, first)
    (receipt,) = runtime.stdin_rejections(contract)
    saved = receipt.read_bytes()
    payload["findings"][0]["remediation"] = "Reject the trailing input and add a parser regression."
    for commands in (
        [read.replace("typed-results.md", "audit-context.md"), publish, publish],
        [read, publish, "cat unrelated.txt", publish],
        [read, publish, read, publish],
    ):
        with pytest.raises(ValueError, match="publication correction"):
            runtime.review_worker_payload_write(contract, json.dumps({**payload, "commands_executed": commands}).encode())
    payload["commands_executed"].extend([review, publish])
    if previews == 2:
        conflict = {**payload, "findings": [{**payload["findings"][0], "owner": "different"}]}
        failed = subprocess.run(operations["review_command"], input=json.dumps(conflict).encode(), capture_output=True, check=False, timeout=30)  # noqa: S603
        assert failed.returncode == 2
        assert json.loads(failed.stderr)["diagnostics"][0]["path"] == "$.findings[0].owner"
        payload["commands_executed"].insert(-1, review)
    corrected = json.dumps(payload).encode()
    for command in ("review_command", "publish_command"):
        subprocess.run(operations[command], input=corrected, capture_output=True, check=True, timeout=30)  # noqa: S603 - exact dispatched operations.
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected
    state = dispatch["source_state"]
    native, metadata = runtime.compile_independent_payload({"dispatch": {**dispatch, "before_state": state, "after_state": state}, "payload": payload})
    assert b"Owner: python.parse" in native
    identity = metadata["expectation"]["audit_input_identity"]
    assert metadata["normalized_record"]["commands_executed"] == [read, publish, *([review] * previews), publish]
    assert dict(identity["runtime_inputs"])[guide] == runtime.digest_bytes(Path(guide).read_bytes())
    assert runtime.stdin_rejections(contract) == [receipt]
    assert receipt.read_bytes() == saved
    assert json.loads(saved)["payload_digest"] == runtime.digest_bytes(first)


@pytest.mark.parametrize("count", [1, 6])
def test_independent_findings_distinguish_missing_and_bound_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], count: int
) -> None:
    entry = _entry(tmp_path)
    dispatch = entry["dispatch"]
    operations = dispatch["worker_payload_persistence"]
    review, publish = (shlex.join(operations[key]) for key in ("review_command", "publish_command"))
    fix = "Reject the trailing input and add a parser regression."
    findings = [{**_finding(), "owner": fix} for _ in range(count)]
    if count > 1:
        findings[0] = {**_finding(), "remediation": "Check the suffix."}
    indices = [index for index, item in enumerate(findings) if "remediation" not in item]
    payload = _compact_independent_payload(dispatch)
    payload.update(status="completed", findings=findings, commands_executed=[publish])
    first = _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)
    assert first["retry_allowed"] is True
    assert [item["path"] for item in first["diagnostics"]] == [f"$.findings[{i}].remediation" for i in indices]
    assert all("owner" in item["message"] and "preserve" in item["message"] for item in first["diagnostics"])
    (receipt,) = runtime.stdin_rejections(dispatch)
    for index in indices:
        findings[index].update(owner="python.parse", remediation=fix)
    payload["commands_executed"].extend([review, publish])
    corrected = json.dumps(payload).encode()
    preview = _rejection(entry, corrected, monkeypatch, capsys, "review-worker-payload-write")
    assert runtime.stdin_rejections(dispatch) == [receipt]
    assert [item["path"] for item in preview["diagnostics"]] == [f"$.findings[{i}].owner" for i in indices]
    assert all("remediation" in item["message"] and "bound" in item["message"] for item in preview["diagnostics"])
    final = _rejection(entry, corrected, monkeypatch, capsys)
    assert final["diagnostics"] == preview["diagnostics"]
    assert final["retry_allowed"] is False
    assert len(runtime.stdin_rejections(dispatch)) == 2
    assert not Path(entry["worker_payload_path"]).exists()


def test_incomplete_preflight_also_reports_changed_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    entry = _entry(tmp_path)
    dispatch = entry["dispatch"]
    operations = dispatch["worker_payload_persistence"]
    review, publish = (shlex.join(operations[key]) for key in ("review_command", "publish_command"))
    payload = _compact_independent_payload(dispatch)
    payload.update(status="completed", findings=[_finding(), _finding()], commands_executed=[publish])
    _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys)
    (receipt,) = runtime.stdin_rejections(dispatch)
    payload["findings"][0].update(evidence="Revised observation", remediation="Reject trailing input.")
    payload["commands_executed"].extend([review, publish])
    preview = _rejection(entry, json.dumps(payload).encode(), monkeypatch, capsys, "review-worker-payload-write")
    assert {item["path"]: item["code"] for item in preview["diagnostics"]} == {"$.findings[0].evidence": "boundField", "$.findings[1].remediation": "required"}
    assert runtime.stdin_rejections(dispatch) == [receipt]
