"""External reuse proofs, compact execution views, and fixed dispatch measurements."""

import json
import shlex
import shutil
from pathlib import Path

import pytest
import review_graph_coverage
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_coverage import coverage_execution_view
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_plan import graph_plan_digest
from review_graph_views import execution_view_bytes
from test_support_review_graph_evidence import _payload
from test_support_review_graph_reuse import _audit_request, _compile, _compile_audit_record, _proof_fixture


def test_later_repair_replays_an_explicit_proof_read_and_checks_its_bytes(tmp_path: Path) -> None:
    request, original, _payload_before = _audit_request(tmp_path)
    first = runtime.advance_after_mutation(request)
    entry = next(item for item in first["dispatch_set"]["dispatches"] if item["dispatch"]["skill_id"] == original["dispatch"]["skill_id"])
    dispatch = entry["dispatch"]
    proof = Path(dispatch["coverage_reuse"]["proof_reference"]["path"])
    payload = _payload(request["changed_paths"], dispatch=dispatch)
    payload["commands_executed"] = [shlex.join(["cat", "--", str(proof)])]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    receipt = runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert receipt["reuse_eligibility"]["blockers"] == []
    record = _compile_audit_record(first, entry, tmp_path / "compiled.json")
    assert runtime.reused_paths(record["coverage_reuse"]) == ("LICENSE",)
    assert record["files_inspected"] == ["tool.py"]
    assert dict(record["runtime_inputs"])[str(proof)] == digest_bytes(proof.read_bytes())
    repository = Path(dispatch["repository_root"])
    git = shutil.which("git")
    assert git is not None
    (repository / "state.rs").write_text("pub fn state() { assert_eq!(2, 2); }\n")
    next_request = {
        **request,
        "plan": json.loads(json.dumps(first["new_plan"])),
        "source_state": first["new_source_state"],
        "authorization_before": "review-and-fix",
        "repair_epoch": 2,
        "previous_capture": first["capture"],
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "changed_paths": ["state.rs"],
        "sources": [{key: entry[key] for key in ("artifact_path", "metadata_path")}],
    }
    second = runtime.advance_after_mutation(next_request)
    assert record["evidence_id"] in second["reused_evidence_ids"]
    proof.chmod(0o600)
    proof.write_bytes(proof.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="coverage proof digest"):
        runtime.advance_after_mutation({**next_request, "artifact_store": str(tmp_path / "invalid")})


def test_empty_failure_diagnostic_cannot_promote_a_unit_to_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, original, _payload = _audit_request(tmp_path)

    def reject(*_args: object) -> None:
        raise ValueError

    monkeypatch.setattr(review_graph_coverage, "verify_reuse_inputs", reject)
    result = runtime.advance_after_mutation(request)
    evidence_id = json.loads(Path(original["metadata_path"]).read_bytes())["normalized_record"]["evidence_id"]
    decision = next(item for item in result["coverage_reuse_decisions"] if item["evidence_id"] == evidence_id)
    assert decision["units"]
    assert all((unit["disposition"], unit["reason"]) == ("recheck", "Coverage inputs could not be verified.") for unit in decision["units"])


def test_failed_validation_removes_instruction_review_inputs_from_rechecks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, original, _payload = _audit_request(tmp_path, caveat="failed")
    monkeypatch.setattr(review_graph_coverage, "instruction_delta_candidate", lambda *_args, **_kwargs: [{"path": "AGENTS.md"}])
    result = runtime.advance_after_mutation(request)
    evidence_id = json.loads(Path(original["metadata_path"]).read_bytes())["normalized_record"]["evidence_id"]
    decision = next(item for item in result["coverage_reuse_decisions"] if item["evidence_id"] == evidence_id)
    assert decision["units"]
    assert all(unit["disposition"] == "recheck" and unit["reason_code"] == "validation-evidence-failed" for unit in decision["units"])
    assert all("input_deltas" not in unit for unit in decision["units"])


def test_restored_delta_coverage_detaches_original_evidence_and_rejects_incomplete_history(tmp_path: Path) -> None:
    _fresh, _replacement, result, _payload = _proof_fixture(tmp_path)
    saved = json.loads(json.dumps(result["new_plan"]))
    restored = runtime._graph_plan(saved)
    assert graph_plan_digest(restored) == digest_json(saved)
    context = saved["audit_delta_reviews"][0]
    context["original_findings"][0]["summary"] = "Changed after restore"
    context["units"][0]["owned_paths"].clear()
    assert graph_plan_digest(restored) == digest_json(result["new_plan"])
    with pytest.raises(ValueError, match="owned_paths"):
        runtime._graph_plan(saved)
    context["units"][0]["owned_paths"] = ["pyproject.toml"]
    context["units"][0]["finding_indices"] = [len(context["original_findings"]) + 1]
    with pytest.raises(ValueError, match="assign every finding exactly once"):
        runtime._graph_plan(saved)
    saved["audit_delta_reviews"] = [{}]
    with pytest.raises(ValueError, match="coverage proof node_id"):
        runtime._graph_plan(saved)


def test_repair_then_staging_reports_discarded_partial_coverage(tmp_path: Path) -> None:
    _fresh, replacement, result, _partial_payload = _proof_fixture(tmp_path, stage_after_repair=True)
    assert "coverage_reuse" not in replacement["dispatch"]
    node_id = replacement["node_id"]
    decision = next(item for item in result["coverage_reuse_decisions"] if item["node_id"] == node_id)
    assert decision["units"]
    assert all(unit["disposition"] == "recheck" for unit in decision["units"])
    assert all(unit["reason_code"] == "metadata-dependencies-changed" for unit in decision["units"])
    assert decision["reason_code"] == "metadata-dependencies-changed"
    assert next(item for item in result["node_decisions"] if item["node_id"] == node_id)["disposition"] == "recheck"
    history = json.loads(Path(result["repair_transition_path"]).read_text())
    original = next(item for item in history["coverage_reuse_decisions"] if item["node_id"] == node_id)
    assert [(unit["unit_id"], unit["disposition"]) for unit in original["units"]] == [("configuration", "reused"), ("adoption-tests", "recheck")]


@pytest.mark.parametrize("change", ["renamed-requirement", "environment"])
def test_changed_validation_contract_requires_fresh_partitioned_audit(tmp_path: Path, change: str) -> None:
    fresh, replacement, result, _partial_payload = _proof_fixture(tmp_path, validation_change=change)
    original = {key: Path(fresh[key]).read_bytes() for key in ("artifact_path", "metadata_path")}
    assert not replacement["dispatch"].get("coverage_reuse")
    decision = next(item for item in result["coverage_reuse_decisions"] if item["node_id"] == replacement["dispatch"]["node_id"])
    assert decision["reason_code"] == "validation-requirements-changed"
    validation = replacement["dispatch"]["command_policy"]["planned_validation_units"][0]
    payload = {
        **_payload(["pyproject.toml", "tests/tooling/test_adoption.py"], dispatch=replacement["dispatch"]),
        "validation_requirements": [
            {
                "requirement_id": validation["requirement_ids"][0],
                "planned_validation_digest": validation["planned_validation_digest"],
                "owner": "review-validator",
                "reason": "Delegate the current execution contract",
                "expected_evidence": "Checks pass",
            }
        ],
    }
    contract = json.loads(Path(replacement["worker_payload_contract_path"]).read_bytes())
    runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    _content, metadata = _compile(replacement, result, payload)
    assert metadata["normalized_record"]["validation_requirements"] == payload["validation_requirements"]
    assert {key: Path(fresh[key]).read_bytes() for key in original} == original


@pytest.mark.parametrize("prefix", ["", "validator-1yko0bwy/df-3cbkxm7l/cases/popen-gw3"], ids=["default", "nested-validator"])
def test_fixed_partial_recheck_dispatch_bytes_and_seeded_findings(tmp_path: Path, prefix: str) -> None:
    if prefix:
        tmp_path = tmp_path / prefix
        tmp_path.mkdir(parents=True)
    fresh, partial, result, payload = _proof_fixture(tmp_path, unrelated_paths=92)
    assert set(fresh["dispatch"]["payload_schema"]["optional_shapes"]) == {"coverage_units"}
    assert partial["dispatch"]["payload_schema"]["optional_shapes"] == {}
    view = partial["dispatch"]["coverage_reuse"]
    proof_path = Path(view["proof_reference"]["path"])
    proof = runtime._coverage_proof(view)
    assert proof_path.stat().st_mode & 0o777 == 0o444
    assert len(proof["origin"]["repository_path_fingerprints"]) == len(proof["target"]["repository_path_fingerprints"]) == 100
    assert [(unit["owned_paths"], unit["disposition"]) for unit in view["units"]] == [
        (["pyproject.toml"], "reused"),
        (["tests/tooling/test_adoption.py"], "recheck"),
    ]
    for path in (partial["worker_input_path"], partial["worker_payload_contract_path"]):
        worker_text = Path(path).read_text()
        assert "repository_path_fingerprints" not in worker_text
        assert "unrelated_000.txt" not in worker_text
    inline = {**partial, "dispatch": {**partial["dispatch"], "coverage_reuse": proof}}
    sizes = {
        "fresh_worker_input_bytes": Path(fresh["worker_input_path"]).stat().st_size,
        "partial_worker_input_bytes": Path(partial["worker_input_path"]).stat().st_size,
        "partial_inline_comparison_bytes": len((json.dumps(inline, indent=2, sort_keys=True) + "\n").encode()),
        "full_proof_bytes": proof_path.stat().st_size,
        "execution_view_bytes": len(canonical_json(view).encode()),
        "partial_publication_contract_bytes": Path(partial["worker_payload_contract_path"]).stat().st_size,
        "additional_isolation_bytes": len(json.dumps(partial["dispatch"]["fresh_context_forbidden_artifacts"], indent=2).encode())
        - len(json.dumps(fresh["dispatch"]["fresh_context_forbidden_artifacts"], indent=2).encode()),
    }
    assert sizes["partial_worker_input_bytes"] < sizes["partial_inline_comparison_bytes"] * 0.6
    # Repair-prefixed node names expand the required peer-artifact boundary.
    # Preserve the existing budget for the coverage transport itself.
    assert sizes["partial_worker_input_bytes"] < sizes["fresh_worker_input_bytes"] + sizes["additional_isolation_bytes"] + 6500
    assert sizes["execution_view_bytes"] < sizes["full_proof_bytes"] * 0.2
    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    receipt = runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert receipt["artifact_write_review"]["audit_path_roles"]["runtime_reused_paths"] == ["pyproject.toml"]
    content, metadata = _compile(partial, result, payload)
    record = metadata["normalized_record"]
    assert [finding["summary"] for finding in record["findings"]] == ["Configuration omits test discovery", "Test omits failure assertion"]
    assert record["findings"][0]["source_findings"] == [
        {"evidence_id": fresh["dispatch"]["evidence_id"], "finding_id": view["original_findings"][0]["finding_id"]}
    ]
    assert record["coverage_reuse"]["original_findings"][1] == view["original_findings"][1]
    Path(partial["artifact_path"]).write_bytes(content)
    Path(partial["metadata_path"]).write_text(json.dumps(metadata))
    assert runtime._load_evidence_source(partial, require_normalized=True).to_document() == record
    print(json.dumps({**sizes, "seeded_findings_retained": 2, "model_tokens": None, "model_cost": None, "model_review_seconds": None}, sort_keys=True))


@pytest.mark.parametrize("tamper", ["missing", "bytes", "relative-symlink", "absolute-symlink"])
def test_missing_or_altered_external_proof_blocks_publication_compilation_and_verification(tmp_path: Path, tamper: str) -> None:
    _fresh, partial, result, payload = _proof_fixture(tmp_path)
    content, metadata = _compile(partial, result, payload)
    Path(partial["artifact_path"]).write_bytes(content)
    Path(partial["metadata_path"]).write_text(json.dumps(metadata))
    compiled = {Path(partial[key]): Path(partial[key]).read_bytes() for key in ("artifact_path", "metadata_path")}
    proof_path = Path(partial["dispatch"]["coverage_reuse"]["proof_reference"]["path"])
    proof_bytes = proof_path.read_bytes()
    proof_path.unlink()
    substitute = tmp_path / "substitute.json"
    if tamper == "bytes":
        proof_path.write_bytes(proof_bytes + b"\n")
    elif tamper.endswith("symlink"):
        substitute.write_bytes(proof_bytes)
        target = substitute.relative_to(proof_path.parent, walk_up=True) if tamper == "relative-symlink" else substitute
        proof_path.symlink_to(target)
    invalid_bytes = proof_path.read_bytes() if proof_path.exists() else None
    link_target = proof_path.readlink() if proof_path.is_symlink() else None

    def assert_unchanged() -> None:
        """Compare published artifacts and the substituted proof with their state before the rejected operation."""
        assert not Path(partial["worker_payload_path"]).exists(follow_symlinks=False)
        assert all(not path.is_symlink() and path.read_bytes() == original for path, original in compiled.items())
        if link_target is not None:
            assert proof_path.is_symlink()
            assert proof_path.readlink() == link_target
            assert proof_path.samefile(substitute)
            assert substitute.read_bytes() == proof_bytes
        else:
            assert not proof_path.is_symlink()
        if invalid_bytes is None:
            assert not proof_path.exists(follow_symlinks=False)
        else:
            assert proof_path.read_bytes() == invalid_bytes

    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    message = "coverage proof digest|regular non-symlink file"
    with pytest.raises(ValueError, match=message):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert_unchanged()
    with pytest.raises(ValueError, match=message):
        _compile(partial, result, payload)
    assert_unchanged()
    with pytest.raises(ValueError, match=message):
        runtime._load_evidence_source(partial, require_normalized=True)
    assert_unchanged()
    lifecycle = json.loads(Path(result["lifecycle_input_path"]).read_bytes())
    with pytest.raises(ValueError, match=message):
        runtime.next_ready_nodes({**lifecycle, "current_source_state": result["new_source_state"]}, dispatch_set=result["dispatch_set"], journal_events=())
    assert_unchanged()


@pytest.mark.parametrize("tamper", ["partition", "dependency", "instructions", "unsupported", "finding", "view", "mode"])
def test_rebinding_a_forged_proof_cannot_authorize_reuse(tmp_path: Path, tamper: str) -> None:
    _fresh, partial, result, payload = _proof_fixture(tmp_path)
    view = partial["dispatch"]["coverage_reuse"]
    proof = runtime._coverage_proof(view)
    if tamper == "partition":
        proof["units"][1]["disposition"] = "reused"
    elif tamper == "dependency":
        proof["units"][0]["dependency_paths"] = []
    elif tamper == "instructions":
        proof["instruction_digests"][0][1] = "sha256:" + "0" * 64
    elif tamper == "unsupported":
        proof["origin"]["repository_state_format"] = "unsupported"
    elif tamper == "finding":
        proof["original_findings"] = []
    elif tamper == "view":
        view["units"][1]["disposition"] = "reused"
    else:
        partial["dispatch"]["mode"] = "revalidation"
    if tamper not in {"view", "mode"}:
        proof_path = Path(view["proof_reference"]["path"])
        proof_bytes = canonical_json(proof).encode()
        proof_path.chmod(0o644)
        proof_path.write_bytes(proof_bytes)
        partial["dispatch"]["coverage_reuse"] = coverage_execution_view(proof, {"path": str(proof_path), "digest": digest_bytes(proof_bytes)})
    # Even matching wrapper digests cannot make the original partition support a forged claim.
    worker_input = Path(partial["worker_input_path"])
    worker_input.chmod(0o644)
    worker_input.write_text(json.dumps(partial))
    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    contract.update(coverage_reuse=partial["dispatch"]["coverage_reuse"], mode=partial["dispatch"]["mode"])
    contract["compiler_preflight"]["digest"] = digest_bytes(worker_input.read_bytes())
    with pytest.raises(ValueError, match=r"verified unit decisions|audit mode|scope validation"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    with pytest.raises(ValueError, match=r"verified unit decisions|audit mode"):
        _compile(partial, result, payload)
    assert not Path(partial["worker_payload_path"]).exists()


@pytest.mark.parametrize("field", ["validation_requirements", "handoffs"])
def test_partial_publication_requires_inherited_obligations(tmp_path: Path, field: str) -> None:
    _fresh, partial, result, payload = _proof_fixture(tmp_path)
    payload[field] = []
    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    with pytest.raises(ValueError, match="reconcile original validation requirements"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    with pytest.raises(ValueError, match="reconcile original validation requirements"):
        _compile(partial, result, payload)
    assert not Path(partial["worker_payload_path"]).exists()


def test_external_proof_requires_preflight(tmp_path: Path) -> None:
    _fresh, partial, _result, payload = _proof_fixture(tmp_path)
    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    del contract["compiler_preflight"]
    with pytest.raises(ValueError, match="compiler_preflight"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())


@pytest.mark.parametrize("field", ["origin", "target", "artifact_digest", "instruction_digests", "metadata_transitions"])
def test_incomplete_rebound_proof_reports_input_error_without_publication(tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str) -> None:
    _fresh, partial, result, payload = _proof_fixture(tmp_path)
    view = partial["dispatch"]["coverage_reuse"]
    proof = runtime._coverage_proof(view)
    del proof[field]
    proof_bytes = canonical_json(proof).encode()
    proof_path = Path(view["proof_reference"]["path"])
    proof_path.chmod(0o644)
    proof_path.write_bytes(proof_bytes)
    partial["dispatch"]["coverage_reuse"] = coverage_execution_view(proof, {"path": str(proof_path), "digest": digest_bytes(proof_bytes)})
    worker_input = Path(partial["worker_input_path"])
    worker_input.chmod(0o644)
    worker_input.write_text(json.dumps(partial))
    contract = json.loads(Path(partial["worker_payload_contract_path"]).read_bytes())
    contract["coverage_reuse"] = partial["dispatch"]["coverage_reuse"]
    contract["compiler_preflight"]["digest"] = digest_bytes(worker_input.read_bytes())
    with pytest.raises(ValueError, match=f"coverage proof {field}"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert not Path(partial["worker_payload_path"]).exists()

    state = result["new_source_state"]
    compiler_input = tmp_path / "compile-input.json"
    compiler_input.write_text(json.dumps({"dispatch": {**partial["dispatch"], "before_state": state, "after_state": state}, "payload": payload}))
    artifact, metadata = tmp_path / "rejected.md", tmp_path / "rejected.json"
    assert runtime.main(["compile-review", "--input", str(compiler_input), "--artifact", str(artifact), "--metadata", str(metadata)]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert f"coverage proof {field}" in output.err
    assert "Traceback" not in output.err
    assert not artifact.exists()
    assert not metadata.exists()


@pytest.mark.parametrize("tamper", ["missing", "substituted"])
def test_self_consistent_dispatch_still_requires_its_planned_coverage(tmp_path: Path, tamper: str) -> None:
    _fresh, partial, result, _payload_after = _proof_fixture(tmp_path)
    if tamper == "missing":
        del partial["dispatch"]["coverage_reuse"]
    else:
        view = partial["dispatch"]["coverage_reuse"]
        proof = runtime._coverage_proof(view)
        proof["node_id"] = "another-audit"
        substitute = tmp_path / "substituted-proof.json"
        content = canonical_json(proof).encode()
        substitute.write_bytes(content)
        partial["dispatch"]["coverage_reuse"] = coverage_execution_view(proof, {"path": str(substitute), "digest": digest_bytes(content)})
        # The substituted projection and bytes agree; the unchanged plan must reject it.
        assert runtime._coverage_proof(partial["dispatch"]["coverage_reuse"]) == proof
    worker_input = Path(partial["worker_input_path"])
    worker_input.chmod(0o644)
    worker_input.write_text(json.dumps(partial, indent=2, sort_keys=True) + "\n")
    execution_view = Path(partial["worker_execution_path"])
    execution_view.chmod(0o644)
    execution_view.write_bytes(execution_view_bytes(partial, worker_input.read_bytes()))
    dispatches = result["dispatch_set"]
    dispatches["dispatch_set_digest"] = digest_bytes(canonical_json({key: value for key, value in dispatches.items() if key != "dispatch_set_digest"}).encode())
    lifecycle = json.loads(Path(result["lifecycle_input_path"]).read_bytes())
    with pytest.raises(ValueError, match="dispatch coverage proof differs from its bound plan"):
        runtime.next_ready_nodes({**lifecycle, "current_source_state": result["new_source_state"]}, dispatch_set=dispatches, journal_events=())
    assert not Path(partial["worker_payload_path"]).exists()
