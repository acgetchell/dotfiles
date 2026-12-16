"""Worker-visible shapes and publication bindings agree with native compilation."""

import io
import json
import shutil
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from review_graph_integrity import digest_bytes
from review_graph_plan import GraphPlan, ValidationArtifact, plan_from_document
from review_graph_replay import benchmark_fixture
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    _json_plan,
    _late_handoff_replan,
    _publish,
    _run_test_git,
    _sparse_plan_document,
    _worker_input_document,
    _worker_input_fixture,
)
from test_support_review_graph_evidence import _compact_audit_payload, _compile_materialized_evidence, _execution_payload, _source_by_node, _synthesis_payload


@pytest.fixture
def dispatch_set(tmp_path: Path) -> dict[str, Any]:
    """Materialize benchmark workers and their publication contracts in a temporary proof directory."""
    document = benchmark_fixture(tmp_path / "repository")
    return runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})


@pytest.fixture(params=[21, 84])
def broad_publication(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[dict[str, Any], bytes]:
    """Provide a serialized audit payload and its dispatch covering at least 125 paths."""
    document = benchmark_fixture(tmp_path / "repository", scale=request.param)
    dispatches = runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["skill_id"] == "python-test-quality")
    assert len(entry["dispatch"]["owned_paths"]) >= 125
    return entry, json.dumps(_compact_audit_payload(entry)).encode()


def _publish_cli(entry: dict[str, Any], content: bytes, monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    """Feed the supplied bytes to the publication CLI through standard input."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content), encoding="utf-8"))
    return runtime.main(["publish-worker-payload", "--input", entry["worker_payload_contract_path"], *options])


def _assert_write_review_reference(receipt: dict[str, Any], entry: dict[str, Any], content: bytes) -> dict[str, Any]:
    """Resolve the receipt reference and compare its record with an independent review of the same bytes."""
    reference = receipt["artifact_write_review_reference"]
    path = Path(reference["path"])
    saved = path.read_bytes()
    assert reference["digest"] == digest_bytes(saved)
    assert reference["byte_count"] == len(saved)
    assert path.parent == Path(entry["worker_payload_path"]).parent
    assert path.stat().st_mode & 0o222 == 0
    review = json.loads(saved)
    assert review["approval_identity"] == receipt["approval_identity"]
    assert review["payload_digest"] == receipt["worker_payload_digest"] == digest_bytes(content)
    assert review["payload_byte_count"] == receipt["worker_payload_byte_count"] == len(content)
    assert review["audit_path_roles"]["dispatch_owned_paths"] == entry["dispatch"]["owned_paths"]
    assert review["audit_path_roles"]["inspected_dispatch_owned_paths"] == entry["dispatch"]["owned_paths"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    assert review == runtime.review_worker_payload_write(contract, content)
    return review


def test_audit_publication_requires_one_reconcilable_finding_location(tmp_path: Path) -> None:
    _lifecycle, dispatches = _worker_input_fixture(tmp_path)
    entry = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "audit")
    dispatch = entry["dispatch"]
    source = dispatch["owned_paths"][0]
    finding = {
        "location": f"{source}:1; tool.py:2",
        "severity": "P2",
        "summary": "Shared defect",
        "evidence": "Also affects tool.py:2",
        "remediation": "Fix both",
    }
    payload = {**_compact_audit_payload(entry), "status": "completed", "findings": [finding]}
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    with pytest.raises(ValueError, match="one inspected primary path"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert not Path(entry["worker_payload_path"]).exists()
    finding["location"] = f"{source}:1"
    assert runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())["status"] == "published"
    _content, metadata = runtime.compile_review(
        {"dispatch": {**dispatch, "before_state": dispatch["source_state"], "after_state": dispatch["source_state"]}, "payload": payload}
    )
    assert runtime._historical_finding_paths(metadata["normalized_record"], Path(dispatch["repository_root"])) == [source]


def test_worker_publication_rejects_duplicate_execution_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _lifecycle, dispatches = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "audit")
    payload = {**_compact_audit_payload(audit), "execution_facts": ["git-not-mutated", "git-not-mutated"]}
    assert _publish_cli(audit, json.dumps(payload).encode(), monkeypatch) == 2
    receipt = capsys.readouterr()
    (diagnostic,) = json.loads(receipt.err)["diagnostics"]
    assert diagnostic["path"] == "$.execution_facts"
    assert diagnostic["code"] == "uniqueItems"
    assert not Path(audit["worker_payload_path"]).exists()

    payload["execution_facts"].pop()
    assert _publish_cli(audit, json.dumps(payload).encode(), monkeypatch) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "published"


def test_broad_publication_stdout_is_bounded_with_lazy_and_full_evidence(
    broad_publication: tuple[dict[str, Any], bytes], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, content = broad_publication
    assert _publish_cli(entry, content, monkeypatch) == 0
    output = capsys.readouterr()
    assert not output.err
    assert len(output.out.encode()) < 2048
    assert all(path not in output.out for path in entry["dispatch"]["owned_paths"])
    receipt = json.loads(output.out)
    assert receipt["status"] == "published"
    assert receipt["node_id"] == entry["node_id"]
    assert "artifact_write_review" not in receipt
    review = _assert_write_review_reference(receipt, entry, content)
    assert Path(entry["worker_payload_path"]).read_bytes() == content
    before = set(Path(entry["worker_payload_path"]).parent.iterdir())
    assert _publish_cli(entry, content, monkeypatch, "--full-output") == 0
    full = json.loads(capsys.readouterr().out)
    assert full == {**receipt, "artifact_write_review": review}
    assert set(Path(entry["worker_payload_path"]).parent.iterdir()) == before


@pytest.mark.parametrize("full_output", [False, True])
def test_blocked_publication_keeps_actionable_approval_and_complete_evidence(
    broad_publication: tuple[dict[str, Any], bytes], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full_output: bool
) -> None:
    entry, content = broad_publication

    def deny_publication(_source: Path, _target: Path) -> Path:
        message = "fixture publication approval required"
        raise PermissionError(message)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", deny_publication)
        assert _publish_cli(entry, content, patch, *(["--full-output"] if full_output else [])) == 2
    output = capsys.readouterr()
    assert not output.out
    rejection = json.loads(output.err)
    assert rejection["error"] == "artifact-write-blocked"
    assert rejection["status"] == "blocked"
    assert "fixture publication approval required" in rejection["message"]
    review = _assert_write_review_reference(rejection, entry, content)
    if full_output:
        assert rejection["artifact_write_review"] == review
    else:
        assert "artifact_write_review" not in rejection
        assert len(output.err.encode()) < 2048
        assert all(path not in output.err for path in entry["dispatch"]["owned_paths"])
    assert not Path(entry["worker_payload_path"]).exists()
    assert _publish_cli(entry, content + b"\n", monkeypatch, "--approval-identity", rejection["approval_identity"]) == 2
    assert "differs from the explicitly approved artifact write" in capsys.readouterr().err
    assert not Path(entry["worker_payload_path"]).exists()
    assert _publish_cli(entry, content, monkeypatch, "--approval-identity", rejection["approval_identity"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["approval_identity"] == rejection["approval_identity"]
    assert receipt["artifact_write_review_reference"] == rejection["artifact_write_review_reference"]


@pytest.mark.parametrize("full_output", [False, True])
def test_write_review_storage_failure_blocks_payload_with_approval_identity(
    dispatch_set: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full_output: bool
) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    content = json.dumps(_compact_audit_payload(entry)).encode()
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    review = runtime.review_worker_payload_write(contract, content)

    def deny_storage(*_args: object, **_kwargs: object) -> tuple[int, str]:
        message = "fixture evidence storage unavailable"
        raise PermissionError(message)

    monkeypatch.setattr(runtime.tempfile, "mkstemp", deny_storage)
    options = ["--full-output"] if full_output else []
    result = _publish_cli(entry, content, monkeypatch, *options)
    assert result == 2
    output = capsys.readouterr()
    rejection = json.loads(output.err)
    assert not output.out
    assert rejection["artifact_write_review_reference"] is None
    assert rejection["approval_identity"] == review["approval_identity"]
    assert rejection["message"].startswith("worker payload write-review persistence failed:")
    assert "evidence storage unavailable" in rejection["message"]
    if full_output:
        assert rejection["artifact_write_review"] == review
    else:
        assert "artifact_write_review" not in rejection
    assert not Path(entry["worker_payload_path"]).exists()


def test_tampered_write_review_cannot_be_replaced_by_publication(dispatch_set: dict[str, Any]) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(_compact_audit_payload(entry)).encode()
    receipt = runtime.publish_worker_payload_bytes(contract, content)
    path = Path(receipt["artifact_write_review_reference"]["path"])
    path.chmod(0o600)
    path.write_bytes(b"tampered review")
    with pytest.raises(ValueError, match="non-identical immutable artifact"):
        runtime.publish_worker_payload_bytes(contract, content)
    assert path.read_bytes() == b"tampered review"
    assert Path(entry["worker_payload_path"]).read_bytes() == content


@pytest.mark.parametrize("mode", ["fix", "revalidation"])
def test_non_audit_schema_omits_coverage_submissions(mode: str) -> None:
    schema = runtime._schema_reference(runtime._REVIEW_PAYLOAD_SCHEMA)
    assert not runtime._review_schema_for_coverage(schema, mode, None)["optional_shapes"]


def test_optional_coverage_shape_publishes_and_compiles_first_attempt(dispatch_set: dict[str, Any]) -> None:
    materialized = dispatch_set
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == "audit")
    dispatch = entry["dispatch"]
    schema = dispatch["payload_schema"]
    assert "coverage_units" not in schema["required_fields"]
    shape = schema["optional_shapes"]["coverage_units"][0]
    assert len(json.dumps(schema["optional_shapes"]["coverage_units"]).encode()) < 400
    assert len(json.dumps(schema["optional_shapes"]).encode()) < 700
    payload = _compact_audit_payload(entry)
    payload.update(
        status="completed",
        nearby_contract_owners=[*payload["nearby_contract_owners"], "tests/context.py"],
        findings=[{"severity": "P3", "location": dispatch["owned_paths"][0] + ":1", "summary": "Fixture finding", "evidence": "Fixture", "remediation": "Fix"}],
        coverage_units=[dict.fromkeys(shape)],
    )
    payload["coverage_units"][0].update(
        unit_id="contract",
        owned_paths=dispatch["owned_paths"],
        dependency_paths=payload["nearby_contract_owners"],
        dependency_uncertainty="",
        finding_indices=[1],
    )
    receipt = _publish(entry, payload)
    dispatch = {**dispatch, "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["normalized_record"]["coverage_units"] == payload["coverage_units"]
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]


@pytest.mark.parametrize("damage", ["missing-uncertainty", "missing-context", "zero-index", "missing-owned"])
def test_optional_coverage_remains_strict(dispatch_set: dict[str, Any], damage: str) -> None:
    materialized = dispatch_set
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    payload["nearby_contract_owners"].append("tests/context.py")
    unit = {
        "unit_id": "contract",
        "owned_paths": entry["dispatch"]["owned_paths"],
        "dependency_paths": list(payload["nearby_contract_owners"]),
        "dependency_uncertainty": "",
        "finding_indices": [],
    }
    payload["coverage_units"] = [unit]
    if damage == "missing-uncertainty":
        del unit["dependency_uncertainty"]
    elif damage == "missing-context":
        unit["dependency_paths"] = []
    elif damage == "zero-index":
        unit["finding_indices"] = [0]
    else:
        unit["owned_paths"] = unit["owned_paths"][:1]
    with pytest.raises(ValueError, match=r"dependency_uncertainty|dependency|at least 1|partition"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


def _validation_fixture(tmp_path: Path, *, coverage_product: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bind a materialized validator to the fixture's before and after workspace observations."""
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / ".gitignore").write_text("target/\n")
    git = shutil.which("git")
    assert git is not None
    _run_test_git(git, "init", str(repository))
    _run_test_git(git, "-C", str(repository), "add", ".gitignore")
    effects = tmp_path / "effects"
    artifacts = (
        ValidationArtifact(
            "target/coverage.xml" if coverage_product else "target",
            "coverage-product" if coverage_product else "build",
            "ignored",
            "repository-rule",
            status_rule=".gitignore:1:target/",
        ),
        ValidationArtifact(str(effects / "run.log" if coverage_product else effects), "log", "outside-repository", "isolated-output-directory"),
    )
    plan = plan_from_document(_sparse_plan_document(), repository_root=repository)
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=artifacts)
    plan = replace(plan, coalesced_validation_units=(unit,))
    document = _worker_input_document(tmp_path / "proof", plan, repository=repository)
    materialized = runtime.materialize_dispatches(document)
    entry = next(item for item in materialized["dispatches"] if item["result_contract"] == "compact-validation")
    before = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
    (repository / "target").mkdir()
    (repository / "target" / "coverage.xml").write_text("<coverage/>\n")
    effects.mkdir()
    (effects / "run.log").write_text("passed\n")
    after = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
    dispatch = {
        **entry["dispatch"],
        "before_state": document["source_state"],
        "after_state": document["source_state"],
        "workspace_before": before,
        "workspace_after": after,
    }
    return entry, dispatch


def test_passing_publication_requires_unreported_coverage_product(tmp_path: Path) -> None:
    entry, dispatch = _validation_fixture(tmp_path, coverage_product=True)
    product = tmp_path / "repository" / "target" / "coverage.xml"
    product.unlink()
    payload = _execution_payload(entry, "passed", 0, "1s")
    payload["executions"][0]["artifact_paths"] = [str(tmp_path / "effects" / "run.log")]
    with pytest.raises(ValueError, match=r"coverage product requires exact file content.*target/coverage\.xml"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()

    product.write_bytes(b"<coverage/>\n")
    dispatch["workspace_after"] = runtime.capture_workspace_snapshot(dispatch)["records"]
    assert _publish(entry, payload)["status"] == "published"
    _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    observed = next(item for item in metadata["normalized_record"]["artifacts"] if item["path"] == "target/coverage.xml")
    assert observed["artifact_digest"] == digest_bytes(product.read_bytes())
    assert observed["artifact_digest_mode"] == "content-sha256-v1"


@pytest.mark.parametrize("references", ["roots", "children", "unknown", "absent", "empty"])
def test_validation_artifact_references_agree_before_and_after_publication(tmp_path: Path, references: str) -> None:
    entry, dispatch = _validation_fixture(tmp_path)
    payload = _execution_payload(entry, "passed", 0, "1s")
    roots = [artifact["path"] for artifact in dispatch["validation_unit"]["allowed_artifacts"]]
    paths = {"roots": roots, "children": ["target/coverage.xml", roots[1] + "/run.log"], "unknown": ["unplanned.log"], "absent": roots, "empty": []}
    payload["executions"][0].update(artifact_paths=paths[references], evidence="Coverage is recorded in target/coverage.xml; timing is in effects/run.log.")
    if references == "absent":
        shutil.rmtree(tmp_path / "repository" / "target")
        shutil.rmtree(tmp_path / "effects")
        absent = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
        dispatch.update(workspace_before=absent, workspace_after=absent)
    if references in {"roots", "empty"}:
        _publish(entry, payload)
        _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": payload})
        assert metadata["normalized_record"]["executions"] == payload["executions"]
    else:
        with pytest.raises(ValueError, match="absent outputs" if references == "absent" else "permitted roots") as error:
            _publish(entry, payload)
        if references != "absent":
            assert all(root in str(error.value) for root in roots)
        assert not Path(entry["worker_payload_path"]).exists()
        with pytest.raises(ValueError, match="absent outputs" if references == "absent" else "permitted roots"):
            runtime.compile_validation({"dispatch": dispatch, "payload": payload})
        # A reference-only correction keeps commands, timing, evidence and snapshots.
        corrected = deepcopy(payload)
        corrected["executions"][0]["artifact_paths"] = [] if references == "absent" else roots
        _publish(entry, corrected)
        _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": corrected})
        assert metadata["normalized_record"]["executions"] == corrected["executions"]
        assert {key: value for key, value in corrected["executions"][0].items() if key != "artifact_paths"} == {
            key: value for key, value in payload["executions"][0].items() if key != "artifact_paths"
        }


@pytest.mark.parametrize("omitted", ["executions", "artifact_paths"])
def test_validation_publication_and_compilation_require_explicit_arrays(tmp_path: Path, omitted: str) -> None:
    entry, dispatch = _validation_fixture(tmp_path)
    payload = _execution_payload(entry, "passed", 0, "1s")
    if omitted == "executions":
        del payload["executions"]
        payload.update(status="blocked", limitations=["Executor unavailable before checks started"])
    else:
        del payload["executions"][0]["artifact_paths"]
    with pytest.raises(ValueError, match=rf"{omitted}: missing required field"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    with pytest.raises(ValueError, match=rf"{omitted}: missing required field"):
        runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    if omitted == "executions":
        payload["executions"] = []
    else:
        payload["executions"][0]["artifact_paths"] = []
    _publish(entry, payload)
    _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == payload["status"]
    assert metadata["normalized_record"]["executions"] == payload["executions"]


def _synthesis_fixture(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Prepare a synthesis payload and its bundle from previously compiled evidence."""
    _plan, _sources = _compile_materialized_evidence(tmp_path / "proof", reference_planned_validation=True)
    entry = json.loads((tmp_path / "proof" / "rust-synthesis.worker-input.json").read_bytes())
    dispatch = entry["dispatch"]
    bundle = runtime._synthesis_publication_bundle(dispatch)
    payload = _synthesis_payload(dispatch, bundle)
    needs = [need for record in bundle["records"] for need in record.get("validation_requirements", [])]
    assert len(needs) > 1
    assert len({need["requirement_id"] for need in needs}) == 1
    merged = deepcopy(needs[0])
    merged.update(owner="; ".join(need["owner"] for need in needs), reason="; ".join(need["reason"] for need in needs))
    payload["validation_requirements"] = [merged]
    return entry, bundle, payload


def test_synthesis_publication_reports_the_single_line_rationale_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, bundle, payload = _synthesis_fixture(tmp_path)
    capsys.readouterr()
    shapes = entry["dispatch"]["payload_schema"]["required_shape"]["validation_requirements"][0]["oneOf"]
    assert all(shape["reason"] == shape["expected_evidence"] == "one nonblank line" for shape in shapes)
    inherited = [need for record in bundle["records"] for need in record.get("validation_requirements", [])]
    requirement = payload["validation_requirements"][0]
    full = {key: value for key, value in requirement.items() if key != "planned_validation_digest"}
    full.update(commands=["printf 'first\nsecond'"], working_directory=".", environment="native", dependency_policy="stop-on-failure")
    runtime.require_schema({**payload, "validation_requirements": [full]}, runtime._SYNTHESIS_PAYLOAD_SCHEMA)
    assert runtime._validation_records({"validation_requirements": [full]}) == ((full["requirement_id"], full),)
    for variant in (requirement, full):
        invalid = {**variant, **{field: "\n".join(need[field] for need in inherited) for field in ("reason", "expected_evidence")}}
        assert _publish_cli(entry, json.dumps({**payload, "validation_requirements": [invalid]}).encode(), monkeypatch) == 2
        error = json.loads(capsys.readouterr().err)
        assert error["rejection"]["kind"] == "malformed-input"
        assert {item["path"] for item in error["diagnostics"]} == {"$.validation_requirements[0].reason", "$.validation_requirements[0].expected_evidence"}
        assert not Path(entry["worker_payload_path"]).exists()
    _publish(entry, payload)


@pytest.mark.parametrize("separator", ["\r", "\n", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_rationale_rejects_embedded_and_trailing_line_separators(separator: str) -> None:
    requirement = {
        "requirement_id": "checks",
        "planned_validation_digest": "sha256:" + "0" * 64,
        "owner": "reviewer",
        "reason": "Run checks",
        "expected_evidence": "Passing checks",
    }
    for value in (f"first{separator}second", f"first{separator}"):
        with pytest.raises(ValueError, match="one nonblank line"):
            runtime.require_schema_definition(value, runtime._SYNTHESIS_PAYLOAD_SCHEMA, "rationaleLine")
        for field in ("reason", "expected_evidence"):
            with pytest.raises(ValueError, match=f"{field} must be one non-empty line"):
                runtime._validation_records({"validation_requirements": [{**requirement, field: value}]})


def test_shared_validator_and_inherited_needs_publish_once(tmp_path: Path) -> None:
    entry, bundle, payload = _synthesis_fixture(tmp_path)
    assert len(payload["validation_reconciliation"]) == 1
    payload["limitations"] = entry["dispatch"]["synthesis_examples"]["unexecuted_platform"]["limitations"]
    receipt = _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == "no-findings"
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]
    assert len(metadata["normalized_record"]["validation_requirements"]) == 1


def test_synthesis_reports_all_binding_diagnostics_and_corrects_metadata_only(tmp_path: Path) -> None:
    entry, bundle, valid = _synthesis_fixture(tmp_path)
    before = {
        Path(source[key]): Path(source[key]).read_bytes() for source in entry["dispatch"]["synthesis_sources"] for key in ("artifact_path", "metadata_path")
    }
    invalid = deepcopy(valid)
    invalid["validation_requirements"] *= 2
    invalid["validation_reconciliation"] *= 2
    invalid["predecessor_coverage"][0]["disposition"] = "reused"
    with pytest.raises(ValueError, match="synthesis") as error:
        _publish(entry, invalid)
    diagnostic = str(error.value)
    assert "requirement IDs must be unique" in diagnostic
    assert "duplicate or unknown evidence" in diagnostic
    assert "disposition=accepted" in diagnostic
    assert not Path(entry["worker_payload_path"]).exists()
    assert all(path.read_bytes() == content for path, content in before.items())
    _publish(entry, valid)
    assert all(path.read_bytes() == content for path, content in before.items())
    runtime.compile_review(
        {
            "dispatch": {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle},
            "payload": valid,
        }
    )


def test_synthesis_rejects_hosted_rows_without_separate_evidence(tmp_path: Path) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    hosted = {**payload["validation_reconciliation"][0], "platform": "hosted-linux", "execution_mode": "unexecuted"}
    payload["validation_reconciliation"].append(hosted)
    with pytest.raises(ValueError, match="synthesis") as error:
        _publish(entry, payload)
    assert "duplicate or unknown evidence" in str(error.value)
    assert "bound executor environment" in str(error.value)
    assert "validation gaps" in str(error.value)
    assert not Path(entry["worker_payload_path"]).exists()


def test_synthesis_publication_plan_cannot_be_replaced(tmp_path: Path) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    plan_path = Path(entry["dispatch"]["synthesis_plan_reference"]["path"])
    plan_path.chmod(0o644)
    plan_path.write_text("{}")
    with pytest.raises(ValueError, match="plan digest differs"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("kind", ["artifact_path", "metadata_path"])
def test_synthesis_publication_rejects_tampered_predecessor(tmp_path: Path, kind: str) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    path = Path(entry["dispatch"]["synthesis_sources"][0][kind])
    original = path.read_bytes()
    if kind == "artifact_path":
        path.write_bytes(original + b"\nTampered predecessor.\n")
        diagnostic = "digest"
    else:
        metadata = json.loads(original)
        metadata["normalized_record"]["status"] = "completed"
        path.write_text(json.dumps(metadata))
        diagnostic = "normalized record does not match"
    with pytest.raises(ValueError, match=diagnostic):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    path.write_bytes(original)
    _publish(entry, payload)


def _compile_reused_syntheses_and_finalize(tmp_path: Path, plan: GraphPlan, reused: list[dict[str, str]]) -> None:
    """Compile synthesis workers with reused evidence and assert that finalization produces a complete proof."""
    materialized = runtime.materialize_dispatches(
        {
            "plan": _json_plan(plan),
            "source_state": ["scope", "worktree", "repository"],
            "repository_root": str(SKILL_ROOT.parents[2]),
            "artifact_store": str(tmp_path / "replan"),
            "authorization": "review-only",
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": reused,
        }
    )
    state = materialized["source_state"]
    lifecycle = {"plan": _json_plan(plan), "source_state": state}
    lifecycle_path, dispatches_path, capture_path, journal = (
        tmp_path / name for name in ("lifecycle.json", "dispatches.json", "capture.json", "journal.jsonl")
    )
    lifecycle_path.write_text(json.dumps(lifecycle))
    dispatches_path.write_text(json.dumps(materialized))
    capture_path.write_text(json.dumps(dict(zip(("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint"), state, strict=True))))
    for entry in materialized["dispatches"]:
        if entry["dispatch"].get("mode") == "synthesis":
            Path(entry["artifact_path"]).unlink()
            Path(entry["metadata_path"]).unlink()
        else:
            source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
            runtime.append_journal_event(journal, lifecycle, runtime.JournalEventRequest(entry["node_id"], "accepted", source=source))
    for entry in materialized["dispatches"]:
        if entry["dispatch"].get("mode") != "synthesis":
            continue
        bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
        payload = _synthesis_payload(entry["dispatch"], bundle)
        for row in payload["predecessor_coverage"]:
            if row["evidence_id"] in {"review:audit-001", "review:audit-002"}:
                row["disposition"] = "reused"
        _publish(entry, payload)
        assert (
            runtime.main(
                [
                    "compile-node",
                    "--input",
                    str(lifecycle_path),
                    "--dispatches",
                    str(dispatches_path),
                    "--node-id",
                    entry["node_id"],
                    "--before-capture",
                    str(capture_path),
                    "--after-capture",
                    str(capture_path),
                    "--journal",
                    str(journal),
                    "--output",
                    str(tmp_path / f"{entry['node_id']}.compiled.json"),
                ]
            )
            == 0
        )
    proof_path = tmp_path / "proof.json"
    assert (
        runtime.main(
            [
                "finalize-proof",
                "--input",
                str(lifecycle_path),
                "--dispatches",
                str(dispatches_path),
                "--journal",
                str(journal),
                "--current-capture",
                str(capture_path),
                "--output",
                str(proof_path),
            ]
        )
        == 0
    )
    assert json.loads(proof_path.read_text())["graph_proof_status"] == "complete"


@pytest.mark.parametrize("node_id", ["rust-synthesis", "repository-synthesis"])
def test_same_state_reused_audits_publish_in_synthesis(tmp_path: Path, node_id: str) -> None:
    _initial, initial_sources = _compile_materialized_evidence(tmp_path / "initial", handoff_catalog_id="python.notebook")
    by_node = _source_by_node(initial_sources)
    reused = [by_node["audit-001"], by_node["audit-002"]]
    before = {Path(source[key]): Path(source[key]).read_bytes() for source in reused for key in ("artifact_path", "metadata_path")}
    plan = _late_handoff_replan()
    _plan, fresh = _compile_materialized_evidence(tmp_path / "replan", plan=plan, reused_sources=reused)
    entry = json.loads((tmp_path / "replan" / f"{node_id}.worker-input.json").read_bytes())
    bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
    reused_ids = {"review:audit-001", "review:audit-002"}
    assert reused_ids <= {record["evidence_id"] for record in bundle["records"]}
    payload = _synthesis_payload(entry["dispatch"], bundle)
    for row in payload["predecessor_coverage"]:
        if row["evidence_id"] in reused_ids:
            row["disposition"] = "reused"
    artifact = Path(reused[0]["artifact_path"])
    artifact.write_bytes(before[artifact] + b"\nTampered reused audit.\n")
    with pytest.raises(ValueError, match="artifact digest"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    artifact.write_bytes(before[artifact])
    _publish(entry, payload)
    state = entry["dispatch"]["source_state"]
    content, metadata = runtime.compile_review(
        {"dispatch": {**entry["dispatch"], "before_state": state, "after_state": state, "synthesis_bundle": bundle}, "payload": payload}
    )
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    proof = runtime.finalize_proof({"plan": _json_plan(plan), "source_state": state, "current_source_state": state, "sources": [*reused, *fresh]})
    assert proof["status"] == "complete", proof["blockers"]
    entries = {path.name.removesuffix(".worker-input.json"): json.loads(path.read_bytes()) for path in (tmp_path / "replan").glob("*.worker-input.json")}
    continued = runtime.materialize_dispatches(
        {
            "plan": _json_plan(plan),
            "source_state": state,
            "repository_root": str(SKILL_ROOT.parents[2]),
            "artifact_store": str(tmp_path / "continuation"),
            "authorization": "review-only",
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": runtime._continuation_synthesis_sources(entries),
        },
        preserved_entries={key: value for key, value in entries.items() if key != node_id},
    )
    replacement = next(item for item in continued["dispatches"] if item["node_id"] == node_id)
    _publish(replacement, payload)
    _compile_reused_syntheses_and_finalize(tmp_path, plan, reused)
    assert all(path.read_bytes() == original for path, original in before.items())


@pytest.mark.parametrize("unexecuted", [False, True])
def test_separate_hosted_evidence_and_required_unexecuted_matrix(tmp_path: Path, unexecuted: bool) -> None:
    document = _sparse_plan_document()
    hosted = {**document["validation_requirements"][0], "requirement_id": "hosted-linux", "platform": "linux-x64", "baseline": False}
    if unexecuted:
        hosted.update(commands=[], working_directories=[], canonical_recipe=None, planning_blocker="Hosted runner unavailable")
    document["validation_requirements"].append(hosted)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    hosted_unit = next(unit for unit in plan.coalesced_validation_units if "hosted-linux" in unit.requirement_ids)
    store = tmp_path / "proof"
    _compile_materialized_evidence(store, plan=plan, skip_node_ids=(hosted_unit.node_id,) if unexecuted else ())
    if unexecuted:
        validator = json.loads((store / f"{hosted_unit.node_id}.worker-input.json").read_bytes())
        dispatch = {
            **validator["dispatch"],
            "before_state": document["validation_requirements"][0]["source_state"],
            "after_state": document["validation_requirements"][0]["source_state"],
        }
        blocked = {"schema_version": 4, "status": "blocked", "executions": [], "limitations": ["Hosted runner unavailable"]}
        content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": blocked})
        Path(validator["artifact_path"]).write_bytes(content)
        Path(validator["metadata_path"]).write_text(json.dumps(metadata))
    entry = json.loads((store / "repository-synthesis.worker-input.json").read_bytes())
    bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
    payload = _synthesis_payload(entry["dispatch"], bundle)
    assert len(payload["validation_reconciliation"]) == 2
    assert {row["platform"] for row in payload["validation_reconciliation"]} == {"current host", "linux-x64"}
    if unexecuted:
        for row in payload["predecessor_coverage"]:
            if row["evidence_id"] == f"validation:{hosted_unit.node_id}":
                row["disposition"] = "blocked"
        next(row for row in payload["validation_reconciliation"] if row["platform"] == "linux-x64")["execution_mode"] = "unexecuted"
        with pytest.raises(ValueError, match="validation gaps"):
            _publish(entry, payload)
        payload.update(status="blocked", readiness_verdict="blocked", limitations=["Required hosted matrix remains unexecuted"])
    _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["normalized_record"]["readiness_verdict"] == ("blocked" if unexecuted else "ready")


@pytest.mark.parametrize("dependency", ["/external/unknown.md", "/repository/AGENTS.md"])
def test_coverage_reports_schema_and_provenance_before_corrected_publication(dispatch_set: dict[str, Any], dependency: str) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    payload["nearby_contract_owners"].append(dependency)
    payload["coverage_units"] = [
        {"unit_id": "complete-audit", "owned_paths": entry["dispatch"]["owned_paths"], "dependency_paths": ["AGENTS.md"], "finding_indices": []}
    ]
    with pytest.raises(ValueError, match="dependency_uncertainty") as failure:
        _publish(entry, payload)
    diagnostic = str(failure.value)
    assert "dependency_uncertainty" in diagnostic
    assert dependency in diagnostic
    assert "recorded spelling" in diagnostic
    assert all(path in diagnostic for path in entry["dispatch"]["required_read_paths"])
    assert not Path(entry["worker_payload_path"]).exists()
    payload["coverage_units"][0].update(dependency_uncertainty="", dependency_paths=list(payload["nearby_contract_owners"]))
    receipt = _publish(entry, payload)
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]
    assert json.loads(Path(entry["worker_payload_path"]).read_bytes()) == payload


@pytest.mark.parametrize("recipe_case", ["same-unit-duplicate", "other-unit-duplicate", "other-unit-missing"])
def test_coverage_keeps_recipe_diagnostics_when_another_field_is_malformed(dispatch_set: dict[str, Any], recipe_case: str) -> None:
    """A structural error must not hide independently checkable recipe defects."""
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    owned = entry["dispatch"]["owned_paths"]
    payload["coverage_units"] = [
        {"unit_id": "malformed", "owned_paths": owned[:1], "dependency_paths": None, "dependency_uncertainty": "", "finding_indices": []},
        {"unit_id": "well-formed", "owned_paths": owned[1:], "dependency_paths": ["justfile"], "dependency_uncertainty": "", "finding_indices": []},
    ]
    unit = payload["coverage_units"][0 if recipe_case == "same-unit-duplicate" else 1]
    recipe = {"path": "missing.just" if recipe_case == "other-unit-missing" else "justfile", "recipes": ["check"]}
    unit["recipe_dependencies"] = [recipe] if recipe_case == "other-unit-missing" else [recipe, dict(recipe)]
    with pytest.raises(ValueError, match="dependency_paths") as failure:
        _publish(entry, payload)
    assert "recipe dependencies must uniquely name inspected dependency paths" in str(failure.value)
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize(
    ("requirement_id", "base_command", "report_name"),
    [
        ("late-doi-references", "validate_reference_dois.py REFERENCES.md --json", "references.json"),
        ("late-doi-cff", "validate_reference_dois.py README.md --citation-cff CITATION.cff --json", "readme.json"),
    ],
)
def test_late_doi_requirement_rejects_unredirected_publication_and_expands_with_exact_identity(
    tmp_path: Path, requirement_id: str, base_command: str, report_name: str
) -> None:
    lifecycle, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "audit")
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    repo_root = dispatch["repository_root"]
    proof_store = tmp_path / "proof-store"
    proof_store.mkdir()
    report_path = proof_store / report_name
    unredirected = {
        "requirement_id": requirement_id,
        "owner": "citation-specialist",
        "reason": "Verify DOI metadata against external resolver",
        "expected_evidence": "DOI JSON report",
        "commands": [base_command],
        "working_directory": repo_root,
        "environment": "isolated",
        "dependency_policy": "repo-locked",
    }
    payload = {**_compact_audit_payload(entry), "status": "completed", "validation_requirements": [unredirected]}
    with pytest.raises(ValueError, match="single terminal stdout redirect"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert not Path(entry["worker_payload_path"]).exists()

    redirected_command = f"{base_command} > {report_path}"
    unredirected["commands"] = [redirected_command]
    receipt = runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert receipt["status"] == "published"
    content, metadata = runtime.compile_review(
        {"dispatch": {**dispatch, "before_state": dispatch["source_state"], "after_state": dispatch["source_state"]}, "payload": payload}
    )

    artifact_store = Path(entry["artifact_path"]).parent
    artifact_store.mkdir(parents=True, exist_ok=True)
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    journal = tmp_path / "execution.jsonl"
    runtime._append_journal_event(
        journal,
        {
            "event": "node_accepted",
            "node_id": dispatch["node_id"],
            "mode": "audit",
            "evidence_id": metadata["evidence_id"],
            "artifact_path": entry["artifact_path"],
            "metadata_path": entry["metadata_path"],
        },
    )
    dispatches_path = tmp_path / "dispatches.json"
    dispatches_path.write_text(json.dumps(dispatches), encoding="utf-8")
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps({"source_state": lifecycle["source_state"]}), encoding="utf-8")
    args = Namespace(dispatches=dispatches_path, current_capture=capture_path, journal=journal)
    expansion_requirement = {
        "requirement_id": requirement_id,
        "selection_reason": unredirected["reason"],
        "request": unredirected["reason"],
        "expected_evidence": unredirected["expected_evidence"],
        "commands": [redirected_command],
        "working_directories": [repo_root],
        "environment": "isolated",
        "dependency_policy": "repo-locked",
        "allowed_artifacts": [
            {
                "path": str(report_path),
                "kind": "report",
                "location": "outside-repository",
                "reason": "DOI JSON report",
            }
        ],
    }
    request = {
        "plan": lifecycle["plan"],
        "source_state": lifecycle["source_state"],
        "artifact_store": str(artifact_store),
        "validation_requirements": [expansion_requirement],
    }
    expanded = runtime.reconcile_validation_requirements(request, args)
    assert any(requirement_id in unit["requirement_ids"] for unit in expanded["plan"]["coalesced_validation_units"])

    mismatched = {**expansion_requirement, "commands": [f"{base_command} > {proof_store / 'other.json'}"]}
    with pytest.raises(ValueError, match="identity"):
        runtime.reconcile_validation_requirements({**request, "validation_requirements": [mismatched]}, args)
