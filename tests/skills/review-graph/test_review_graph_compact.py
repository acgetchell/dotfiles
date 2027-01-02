"""Compact transport must retain complete, verifiable evidence on disk."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_plan as plan
import review_graph_runtime as runtime
from review_graph_independent import CHECK_LABELS, SCHEMA
from review_graph_replay import _read_worker_sources, benchmark_fixture
from review_graph_schema import require_schema
from test_support_review_graph import _fixture_observations, _fixture_receipts, _prepare_all_fixture_timing, _publish
from test_support_review_graph_evidence import _compact_audit_payload, _compact_independent_payload, _execution_payload
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import _command_fixture, _compile_repair_fixture_entry


@pytest.fixture
def materialized(tmp_path: Path) -> dict[str, Any]:
    """Materialize worker contracts for a fixture checkout with repository-level instructions."""
    document = benchmark_fixture(tmp_path / "repository")
    (tmp_path / "repository" / "AGENTS.md").write_text("Read the source and retain truthful evidence.\n")
    return runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})


def _independent_entry(materialized: dict[str, Any]) -> dict[str, Any]:
    """Select the independent review worker from the materialized dispatch set."""
    return next(entry for entry in materialized["dispatches"] if entry["result_contract"] == "compact-independent-review")


def test_compact_handoff_destinations_author_valid_payload(materialized: dict[str, Any]) -> None:
    entry = next(item for item in materialized["dispatches"] if item["dispatch"]["mode"] == "audit")
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    destination = next(item for item in view["dispatch"]["handoff_destinations"] if item["skill_id"] == "scientific-software-docs-review")
    payload = _compact_audit_payload(entry)
    payload["handoffs"] = [
        {
            "catalog_id": destination["catalog_id"],
            "reason": "Inspect the scientific documentation claim.",
            "scope": entry["dispatch"]["owned_paths"],
            "observed_trigger": "A scientific claim needs documentation review.",
        }
    ]
    assert _publish(entry, payload)["status"] == "published"
    payload["handoffs"][0]["catalog_id"] = destination["skill_id"]
    with pytest.raises(ValueError, match="catalog"):
        _publish(entry, payload)


def test_source_packets_reserve_owned_text_in_mixed_repository(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    document = benchmark_fixture(repository)
    plan = runtime._graph_plan(document["plan"])
    seed = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    groups = {"broad": (".github/workflows/ci.yml", "CHANGELOG.md", "src/lib.rs", "scripts/check.py"), "rust": ("src/lib.rs",), "python": ("scripts/check.py",)}
    for path in groups["broad"]:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(("large context\n" * 10000) if path in groups["broad"][:2] else "owned source\n")
    nodes = tuple(replace(seed, node_id=f"{name}-{index}", coverage=paths) for name, paths in groups.items() for index in range(1 if name == "python" else 2))
    packets = runtime._inspection_groups(replace(plan, actual_worker_nodes=nodes), ("scope", "worktree", "repository"), tmp_path / "proof", repository)
    for node in nodes:
        record = packets[node.node_id]
        assert record["paths"] == sorted(node.coverage)
        packet = record["source_packet"]
        assert isinstance(packet, dict)
        excerpts = packet["excerpts"]
        assert {item["path"] for item in excerpts} == set(node.coverage)
        assert all(item["text"] for item in excerpts)
        assert sum(len(item["text"].encode()) for item in excerpts) <= 65536
        assert record["source_excerpt_status"] == "available"
        for item in excerpts:
            assert item["content_digest"] == fixture_digest((repository / item["path"]).read_bytes())


def test_large_rust_group_indexes_late_methods_within_shared_budget(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    plan = runtime._graph_plan(benchmark_fixture(repository)["plan"])
    seed = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    paths = tuple(f"src/large_{index:03d}.rs" for index in range(119))
    prefix = "//! A long module introduction.\n" * 180 + "use std::fmt;\n" * 80
    body = "pub struct Builder;\nimpl Builder {\n    pub fn new() -> Self { Self }\n    pub fn build(self) -> usize { 42 }\n}\n"
    for path in paths:
        (repository / path).write_bytes((prefix + body).encode())
    nodes = tuple(replace(seed, node_id=name, coverage=paths) for name in ("fluent", "iter"))
    groups = runtime._inspection_groups(replace(plan, actual_worker_nodes=nodes), ("scope", "worktree", "repository"), tmp_path / "proof", repository)
    assert groups["fluent"] is groups["iter"]
    packet = groups["fluent"]["source_packet"]
    assert isinstance(packet, dict)
    budget = packet["budget"]
    assert 0 < budget["navigation_bytes"] < budget["limit_bytes"]
    assert budget["navigation_bytes"] + budget["excerpt_text_bytes"] <= 65536
    assert len(packet["excerpts"]) == 119
    for excerpt in packet["excerpts"]:
        assert not excerpt["complete"]
        assert excerpt["content_digest"] == fixture_digest((prefix + body).encode())
        navigation = excerpt["navigation"]
        assert not navigation["complete"]
        assert navigation["omitted_candidates"] > 0
        location = next(item for item in navigation["locations"] if "fn new" in item["text"])
        assert location["start_line"] == location["end_line"] == 263
        assert "pub fn new() -> Self {" in (prefix + body).splitlines()[location["start_line"] - 1]
        assert any(item["kind"] == "struct" for item in navigation["locations"])
    packet_path = tmp_path / "packet.json"
    packet_path.write_bytes(runtime.canonical_json(packet).encode())
    reads = _read_worker_sources(
        [
            {
                "dispatch": {
                    "mode": "audit",
                    "owned_paths": paths,
                    "shared_inspection_evidence": {"source_packet_path": str(packet_path), "source_packet_digest": fixture_digest(packet_path.read_bytes())},
                }
            }
        ],
        repository,
    )
    assert reads["source_file_reads"] == 119
    assert reads["source_bytes_read"] == len((prefix + body).encode()) * 119
    assert reads["navigation_bytes_read"] == budget["navigation_bytes"]


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("diff_example", ["branch_diff", "local_diff"])
def test_dispatch_provenance_examples_publish_and_compile_first_time(materialized: dict[str, Any], mode: str, diff_example: str) -> None:
    """Replay emitted fragments with complete scripted evidence through native gates."""
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == mode)
    dispatch = entry["dispatch"]
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    examples = view["dispatch"]["provenance_examples"]
    payload = _compact_independent_payload(dispatch) if mode == "independent-review" else _compact_audit_payload(entry)
    payload["nearby_contract_owners"] = list(
        dict.fromkeys([*examples["required_reads"]["nearby_contract_owners"], *examples["context_read"]["nearby_contract_owners"]])
    )
    payload["git_dependencies"] = examples[diff_example]["git_dependencies"]
    payload["commands_executed"] = [
        command for key in ("owned_read", "context_read", "required_reads", diff_example) for command in examples[key]["commands_executed"]
    ]
    receipt = _publish(entry, payload)
    sealed = Path(entry["worker_payload_path"]).read_bytes()
    assert receipt["worker_payload_digest"] == fixture_digest(sealed)
    assert json.loads(sealed) == payload
    compiler = runtime.compile_independent_payload if mode == "independent-review" else runtime.compile_review
    content, metadata = compiler(
        {"dispatch": {**dispatch, "before_state": materialized["source_state"], "after_state": materialized["source_state"]}, "payload": payload}
    )
    assert metadata["evidence"]["status"] == "no-findings"
    assert metadata["evidence"]["fingerprints"]["after"] == tuple(materialized["source_state"])
    assert payload["nearby_contract_owners"][0].encode() in content
    assert set(payload["files_inspected"]) == set(dispatch["owned_paths"])
    assert not set(payload["nearby_contract_owners"]) & set(payload["files_inspected"])
    assert Path(entry["worker_payload_path"]).read_bytes() == sealed


@pytest.mark.parametrize("mode", ["audit", "independent-review"])
@pytest.mark.parametrize("command", ["git diff origin/main -- src/module_0.py", "git diff HEAD && git diff --cached"])
def test_unsupported_discovery_fails_before_publication_with_conservative_alternative(materialized: dict[str, Any], mode: str, command: str) -> None:
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == mode)
    payload = _compact_independent_payload(entry["dispatch"]) if mode == "independent-review" else _compact_audit_payload(entry)
    payload.update(commands_executed=[command], git_dependencies=[{"kind": "source-discovery", "command": command, "reason": "Located source."}])
    with pytest.raises(ValueError, match=r"split compound invocations.*kind=head"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("command", [None, "", "git diff other-base -- src/module_0.py"])
def test_independent_head_dependency_requires_executed_command(materialized: dict[str, Any], command: str | None) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    dependency = {"kind": "head", "reason": "The judgment depends on the comparison base."}
    if command is not None:
        dependency["command"] = command
    payload["git_dependencies"] = [dependency]
    payload["commands_executed"] = ["git diff origin/main -- src/module_0.py"]
    with pytest.raises(ValueError, match="command"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    with pytest.raises(ValueError, match="command"):
        runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})


@pytest.mark.parametrize("kind", ["index", "history"])
def test_independent_commandless_metadata_dependency_remains_valid(materialized: dict[str, Any], kind: str) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    payload["git_dependencies"] = [{"kind": kind, "reason": "The judgment depends on supplied Git metadata."}]
    receipt = _publish(entry, payload)
    assert receipt["worker_payload_digest"] == fixture_digest(Path(entry["worker_payload_path"]).read_bytes())
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    _, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == "no-findings"


@pytest.mark.parametrize("damage", ["context-in-owned", "owned-in-context", "duplicate-context", "context-only-check", "unattested-context"])
def test_independent_context_does_not_expand_owned_scope(materialized: dict[str, Any], damage: str) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    context = entry["dispatch"]["provenance_examples"]["context_read"]["nearby_contract_owners"]
    payload["nearby_contract_owners"] = context
    if damage == "context-in-owned":
        payload["files_inspected"] += context
    elif damage == "owned-in-context":
        payload["nearby_contract_owners"] = payload["files_inspected"][:1]
    elif damage == "duplicate-context":
        payload["nearby_contract_owners"] *= 2
    elif damage == "context-only-check":
        payload["adversarial_checks"][0]["inspected_paths"] = context
    else:
        payload["adversarial_checks"][0]["inspected_paths"] = ["unattested.py"]
    with pytest.raises(ValueError, match=r"files_inspected|nearby_contract_owners|inspected_paths"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


def test_default_cli_receipt_binds_full_artifact_and_explicit_full_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    document = benchmark_fixture(tmp_path / "repository", scale=3)
    request, output = tmp_path / "input.json", tmp_path / "dispatches.json"
    request.write_text(json.dumps({**document, "artifact_store": str(tmp_path / "proof")}), encoding="utf-8")
    args = ["materialize-dispatches", "--input", str(request), "--output", str(output)]
    assert runtime.main(args) == 0
    stdout = capsys.readouterr().out
    receipt = json.loads(stdout)
    assert receipt["output"] == {"path": str(output), "digest": fixture_digest(output.read_bytes())}
    assert receipt["next_operation_inputs"] == {"dispatches": str(output)}
    assert receipt["output_fields"] == sorted(json.loads(output.read_bytes()))
    assert receipt["node_count"] == len(document["plan"]["actual_worker_nodes"])
    assert len(stdout.encode()) < output.stat().st_size / 5
    assert "dispatches" not in receipt
    assert "launch_manifest" not in receipt
    reference = receipt["launch_manifest_reference"]
    manifest_bytes = Path(reference["path"]).read_bytes()
    assert reference["digest"] == fixture_digest(manifest_bytes)
    manifest = json.loads(manifest_bytes)
    assert manifest["next_operation_inputs"] == receipt["next_operation_inputs"]
    assert len(manifest["nodes"]) == receipt["node_count"]
    for entry in manifest["nodes"]:
        expected = {"node_id", "skill_id", "skill_path", "mode", "result_contract", "execution_location", "execution_view"}
        if entry["result_contract"] == "compact-validation":
            expected.add("executor_requirements")
            expected.add("timing_prerequisite")
            assert entry["executor_requirements"] == {"sandbox_permissions": "use_default"}
        assert set(entry) == expected
        canonical = json.loads(Path(json.loads(Path(entry["execution_view"]["path"]).read_bytes())["canonical_input"]["path"]).read_bytes())
        for key in ("skill_id", "skill_path", "mode", "execution_location"):
            assert entry[key] == canonical["dispatch"][key]
        assert entry["execution_view"]["digest"] == fixture_digest(Path(entry["execution_view"]["path"]).read_bytes())
    saved = output.read_bytes()
    assert runtime.main([*args, "--full-output"]) == 0
    assert json.loads(capsys.readouterr().out) == json.loads(saved)
    assert output.read_bytes() == saved


@pytest.mark.parametrize("owner", ["rust-api-design", "review-validator", "shared repository gate"])
def test_owner_warning_is_advisory_and_allows_shared_validators(materialized: dict[str, Any], owner: str) -> None:
    entry = next(item for item in materialized["dispatches"] if item["dispatch"]["mode"] == "audit")
    planned = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    payload = _compact_audit_payload(entry)
    payload["validation_requirements"] = [
        {
            "requirement_id": planned["requirement_ids"][0],
            "planned_validation_digest": planned["planned_validation_digest"],
            "owner": owner,
            "reason": "Regression coverage",
            "expected_evidence": "The planned check passes.",
        }
    ]
    receipt = runtime._worker_payload_cli_output(_publish(entry, payload), full_output=False)
    assert receipt["status"] == "published"
    assert bool(receipt["warnings"]) == (owner == "rust-api-design")
    assert json.loads(Path(entry["worker_payload_path"]).read_bytes()) == payload


def _check_receipt_versions(dispatch: dict[str, Any], capture: Path) -> None:
    receipt_path = Path(dispatch["validation_observations"]["after"]["receipt_path"])
    retained = receipt_path.read_bytes()
    receipt_path.unlink()
    for version in (True, 1.0):
        receipt_path.write_text(json.dumps({**json.loads(retained), "schema_version": version}))
        with pytest.raises(ValueError, match="capture receipt does not match"):
            runtime._read_source_observation(dispatch, "after", capture)
    receipt_path.write_bytes(retained)


@pytest.mark.parametrize(("operation", "compact"), [("next-ready", False), ("next-ready", True), ("schedule-ready", False)])
def test_validator_ready_compile_command_accepts_saved_observations(tmp_path: Path, capsys: pytest.CaptureFixture[str], operation: str, compact: bool) -> None:
    document, dispatches, _ = _command_fixture(tmp_path, ("true",))
    lifecycle = {key: document[key] for key in ("plan", "source_state")}
    paths = {key: tmp_path / f"{key}.json" for key in ("input", "dispatches", "current-capture", "journal")}
    for key, data in (("input", lifecycle), ("dispatches", dispatches), ("current-capture", document["capture"])):
        paths[key].write_text(json.dumps(data))
    _prepare_all_fixture_timing(dispatches)
    if operation == "schedule-ready":
        for entry in dispatches["dispatches"]:
            if entry["dispatch"]["mode"] == "audit":
                _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
        paths["input"].write_text(json.dumps({**lifecycle, "artifact_store": str(tmp_path / "schedules")}))
    output = tmp_path / "ready.json"
    arguments = [operation, *(arg for key, path in paths.items() for arg in ("--" + key, str(path))), "--output", str(output)]
    if compact:
        arguments.append("--compact")
        lock = runtime.journal_lock_path(paths["journal"])
        lock.mkdir()
        try:
            assert runtime.main(arguments) == 2
            assert not output.exists()
        finally:
            lock.rmdir()
    assert runtime.main(arguments) == 0
    receipt = json.loads(capsys.readouterr().out)
    launches = (
        json.loads(Path(receipt["launch_manifest_reference"]["path"]).read_bytes())["nodes"] if operation == "schedule-ready" else receipt["ready_dispatches"]
    )
    ready = next(item for item in launches if item["mode"] == "validation")
    entry = next(item for item in dispatches["dispatches"] if item["node_id"] == ready["node_id"])
    snapshot = runtime.capture_workspace_snapshot(entry["dispatch"])
    _fixture_observations(entry, document["capture"], {"before": snapshot, "after": snapshot})
    payload = _execution_payload(entry, "passed", 0, "0s")
    _fixture_receipts(entry, payload)
    _publish(entry, payload)
    command = ready["compile_command"]
    if compact:
        capture = Path(entry["dispatch"]["validation_observations"]["after"]["capture_path"])
        original = capture.read_bytes()
        capture.unlink()
        capture.write_bytes(original + b" ")
        assert runtime.main(command[command.index("compile-node") :]) == 2
        assert "validation after capture receipt does not match" in capsys.readouterr().err
        capture.write_bytes(original)
        _check_receipt_versions(entry["dispatch"], capture)
    assert runtime.main(command[command.index("compile-node") :]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "accepted"
    _events, state, _head = runtime.read_execution_journal(
        paths["journal"], plan=runtime._graph_plan(lifecycle["plan"]), source_state=tuple(lifecycle["source_state"])
    )
    assert state[entry["node_id"]] == "accepted"


def test_planned_validation_identity_is_shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = benchmark_fixture(tmp_path / "repository")
    build = runtime._planned_validation_identity
    built: list[str] = []

    def track_identity(unit: plan.ValidationUnit) -> dict[str, Any]:
        built.append(unit.node_id)
        return build(unit)

    monkeypatch.setattr(runtime, "_planned_validation_identity", track_identity)
    materialized = runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})
    assert sorted(built) == sorted(unit["node_id"] for unit in document["plan"]["coalesced_validation_units"])
    audits = [entry for entry in materialized["dispatches"] if entry["dispatch"].get("mode") == "audit"]
    paths: set[str] = set()
    for entry in audits:
        dispatch = entry["dispatch"]
        for record in dispatch["command_policy"]["planned_validation_units"]:
            assert "execution_identity" not in record
            assert "captured_paths" not in record["execution_summary"]
            ref = record["execution_identity_reference"]
            path = Path(ref["path"])
            assert path.stat().st_mode & 0o777 == 0o444
            assert fixture_digest(path.read_bytes()) == ref["digest"] == record["planned_validation_digest"]
            paths.add(ref["path"])
    assert len(paths) == 3  # Every audit references the same three validation units.


@pytest.mark.parametrize("damage", ["missing", "tampered", "symlink", "summary", "reference-digest", "unknown-field"])
def test_invalid_validation_reference_rejected_before_publication(materialized: dict[str, Any], damage: str) -> None:
    entry = next(entry for entry in materialized["dispatches"] if entry["dispatch"].get("mode") == "audit")
    record = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    path = Path(record["execution_identity_reference"]["path"])
    if damage == "missing":
        path.unlink()
    elif damage == "tampered":
        path.chmod(0o644)
        path.write_bytes(b"{}")
    elif damage == "symlink":
        other = path.with_suffix(".copy")
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    else:
        if damage == "summary":
            record["execution_summary"]["commands"] = ["unplanned command"]
        elif damage == "reference-digest":
            record["execution_identity_reference"]["digest"] = "sha256:" + "0" * 64
        else:
            record["extra"] = True
        # Rebind the fixture dispatch so this tests the reference gate itself,
        # rather than merely failing the outer immutable-input digest check.
        worker_input = Path(entry["worker_input_path"])
        worker_input.chmod(0o644)
        worker_input.write_text(json.dumps(entry), encoding="utf-8")
        contract_path = Path(entry["worker_payload_contract_path"])
        contract = json.loads(contract_path.read_bytes())
        contract["compiler_preflight"]["digest"] = fixture_digest(worker_input.read_bytes())
        contract_path.chmod(0o644)
        contract_path.write_text(json.dumps(contract), encoding="utf-8")
    with pytest.raises((ValueError, OSError), match=r"planned validation|symbolic link|Too many levels|regular.*file|No such file"):
        _publish(entry, _compact_audit_payload(entry))
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("status", ["no-findings", "completed"])
def test_structured_independent_compiles_and_verifies(materialized: dict[str, Any], status: str) -> None:
    entry = _independent_entry(materialized)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    payload = _compact_independent_payload(dispatch)
    payload["status"] = status
    if status == "completed":
        payload["findings"] = [
            {
                "severity": "P2",
                "location": dispatch["planned_paths"][0] + ":1",
                "summary": "Scripted fixture finding",
                "evidence": "Source contract differs from a documented claim.",
                "impact": "Callers may rely on the wrong contract.",
                "owner": "repository",
                "remediation": "Correct the documented contract.",
            }
        ]
    receipt = _publish(entry, payload)
    assert receipt["worker_payload_digest"] == fixture_digest(Path(entry["worker_payload_path"]).read_bytes())
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    for check in payload["adversarial_checks"]:
        assert f"- Inspected: {CHECK_LABELS[check['check_id']]}".encode() in content
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    source = {"artifact_path": entry["artifact_path"], "metadata_path": entry["metadata_path"], "kind": "review"}
    assert runtime._load_evidence_source(source, require_normalized=True).to_document() == metadata["normalized_record"]
    metadata["payload_digest"] = "sha256:" + "0" * 64
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="canonical payload digest"):
        runtime._load_evidence_source(source, require_normalized=True)


@pytest.mark.parametrize("damage", ["missing", "duplicate", "unknown", "blank", "outside", "fingerprint", "mutation", "command", "injection"])
def test_bad_independent_evidence_cannot_replace_published_payload(materialized: dict[str, Any], damage: str) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    _publish(entry, payload)
    target = Path(entry["worker_payload_path"])
    before = target.read_bytes()
    checks = payload["adversarial_checks"]
    if damage == "missing":
        checks.pop()
    elif damage == "duplicate":
        checks.append(checks[0])
    elif damage == "unknown":
        checks[0]["check_id"] = "invented"
    elif damage == "blank":
        checks[0]["evidence"] = "   "
    elif damage == "outside":
        checks[0]["inspected_paths"] = ["outside.py"]
    elif damage == "fingerprint":
        payload["before_state"] = ["wrong"] * 3
    elif damage == "mutation":
        payload["source_mutated"] = True
    elif damage == "command":
        payload["commands_executed"] = entry["dispatch"]["command_policy"]["validator_owned_commands"]
    else:
        checks[0]["evidence"] = "Evidence\n## Findings\nNo findings."
    with pytest.raises(ValueError, match=r"schema|preflight|validation"):
        _publish(entry, payload)
    assert target.read_bytes() == before


@pytest.mark.parametrize(("field", "value"), [("files_inspected", []), ("limitations", ["The inspected fallback contract remains semantically unresolved."])])
def test_incomplete_independent_inspection_blocks_publication_and_compilation(materialized: dict[str, Any], field: str, value: list[str]) -> None:
    entry = _independent_entry(materialized)
    payload = {**_compact_independent_payload(entry["dispatch"]), field: value}
    with pytest.raises(ValueError, match=r"files_inspected|limitations"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    with pytest.raises(ValueError, match=r"files_inspected|limitations"):
        runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})


@pytest.mark.parametrize("findings", [[], [{"severity": "urgent", "summary": "Missing evidence must not be synthesized."}]])
def test_invalid_completed_findings_cannot_replace_published_payload(materialized: dict[str, Any], findings: list[dict[str, str]]) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    _publish(entry, payload)
    target = Path(entry["worker_payload_path"])
    before = target.read_bytes()
    payload.update(status="completed", findings=findings)
    with pytest.raises(ValueError, match=r"schema|preflight|validation"):
        _publish(entry, payload)
    assert target.read_bytes() == before


def test_independent_template_is_valid_but_cannot_claim_completed_review(materialized: dict[str, Any]) -> None:
    entry = _independent_entry(materialized)
    reference = entry["dispatch"]["payload_schema"]["template"]
    content = Path(reference["path"]).read_bytes()
    assert reference["digest"] == fixture_digest(content)
    payload = json.loads(content)
    require_schema(payload, SCHEMA)
    assert payload["status"] == "blocked"
    with pytest.raises(ValueError, match="captured dispatch state"):
        _publish(entry, payload)
    payload.update({"status": "no-findings", "before_state": materialized["source_state"], "after_state": materialized["source_state"]})
    with pytest.raises(ValueError, match="publication correction requires"):
        _publish(entry, payload)
    with pytest.raises(ValueError, match="missing dispatched checks"):
        runtime.compile_independent_payload(
            {"dispatch": {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}, "payload": payload}
        )


def test_blocked_review_never_invents_inspections(materialized: dict[str, Any]) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    payload.update(status="blocked", files_inspected=[], adversarial_checks=[], limitations=["Inspection could not start."])
    _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    assert b"- Files inspected: none" in content
    assert b"- Inspected:" not in content
    assert metadata["evidence"]["status"] == "blocked"
    assert metadata["normalized_record"]["files_inspected"] == []
    payload["status"] = "no-findings"
    with pytest.raises(ValueError, match="missing dispatched checks"):
        _publish(entry, payload)


@pytest.mark.parametrize("path", ["none", "part, two", "`quoted`", "part\u2028two"])
def test_blocked_review_keeps_literal_inspected_path(materialized: dict[str, Any], path: str) -> None:
    entry = _independent_entry(materialized)
    dispatch = {
        **entry["dispatch"],
        "planned_paths": [path, "another"],
        "planned_path_line_bounds": [[path, 1], ["another", 1]],
        "before_state": materialized["source_state"],
        "after_state": materialized["source_state"],
    }
    payload = _compact_independent_payload(dispatch)
    payload.update(status="blocked", files_inspected=[path], adversarial_checks=[], limitations=["Another file could not be read."])
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    assert b"- Files: /files_inspected\n" in content
    assert b"- Files inspected: /files_inspected\n" in content
    assert metadata["normalized_record"]["files_inspected"] == [path]
    assert metadata["expectation"]["canonical_worker_payload"] == payload


@pytest.mark.parametrize("damage", ["missing-digest", "rendered-text", "sealed-payload"])
def test_independent_canonical_binding_cannot_be_bypassed(materialized: dict[str, Any], damage: str) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    if damage == "missing-digest":
        del metadata["payload_digest"]
    elif damage == "rendered-text":
        content = content.replace(b"- Branches: Captured change and adjacent control flow inspected.", b"- Branches: Different observations.")
        metadata["artifact_digest"] = metadata["evidence"]["raw_result_digest"] = fixture_digest(content)
        metadata["normalized_record"]["artifact_digest"] = fixture_digest(content)
    else:
        payload["branches"] = "Different observations."
        content_bytes = json.dumps(payload).encode()
        Path(entry["worker_payload_path"]).write_bytes(content_bytes)
        metadata.update(
            worker_payload_path=entry["worker_payload_path"], worker_payload_digest=fixture_digest(content_bytes), worker_payload_byte_count=len(content_bytes)
        )
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="canonical payload"):
        runtime._load_evidence_source({"artifact_path": entry["artifact_path"], "metadata_path": entry["metadata_path"]}, require_normalized=True)


def test_independent_cli_rejects_removed_native_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request, artifact, metadata = (tmp_path / name for name in ("request.json", "artifact.md", "metadata.json"))
    request.write_text(json.dumps({"dispatch": {}, "status": "no-findings", "limitations": []}), encoding="utf-8")
    args = ["compile-independent-review", "--input", str(request), "--artifact", str(artifact), "--metadata", str(metadata)]
    assert runtime.main(args) == 2
    diagnostic = capsys.readouterr()
    assert "payload" in diagnostic.err
    assert "Traceback" not in diagnostic.err
    assert diagnostic.out == ""
    assert not artifact.exists()
    assert not metadata.exists()


def test_embedded_validation_identity_is_no_longer_accepted(materialized: dict[str, Any]) -> None:
    entry = next(entry for entry in materialized["dispatches"] if entry["dispatch"].get("mode") == "audit")
    dispatch = deepcopy(entry["dispatch"])
    records = dispatch["command_policy"]["planned_validation_units"]
    records[:] = [runtime._resolve_planned_validation_record(record) for record in records]
    with pytest.raises(ValueError, match="planned validation reference"):
        runtime._dispatched_planned_validations(dispatch)


@pytest.mark.parametrize("damage", ["duplicate-path", "missing-dispatch-state", "malformed-dispatch-paths"])
def test_independent_boundary_rejects_malformed_context(materialized: dict[str, Any], damage: str) -> None:
    entry = _independent_entry(materialized)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    payload = _compact_independent_payload(dispatch)
    if damage == "duplicate-path":
        payload["adversarial_checks"][0]["inspected_paths"] *= 2
    elif damage == "missing-dispatch-state":
        del dispatch["before_state"]
    else:
        dispatch["planned_paths"] = [None]
    with pytest.raises(ValueError, match=r"duplicate|before_state|planned_paths"):
        runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})


def test_independent_path_order_is_rendered_without_rewriting_payload(materialized: dict[str, Any]) -> None:
    entry = _independent_entry(materialized)
    payload = _compact_independent_payload(entry["dispatch"])
    payload["files_inspected"] = list(reversed(payload["files_inspected"]))
    original = deepcopy(payload)
    _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    content, _metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    assert payload == original
    assert runtime._canonical_worker_payload(content) == original
    assert ("- Files: " + ", ".join(dispatch["planned_paths"])).encode() in content


def test_independent_context_preserves_a_unicode_line_separator(materialized: dict[str, Any]) -> None:
    entry = _independent_entry(materialized)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    payload = _compact_independent_payload(dispatch)
    path = "dependency\u2028contract.txt"
    (Path(dispatch["repository_root"]) / path).write_bytes(b"Shared contract.\n")
    payload["nearby_contract_owners"].append(path)
    _publish(entry, payload)
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    assert b"- Dependency/context reads reference: /nearby_contract_owners\n" in content
    assert metadata["normalized_record"]["nearby_contract_owners"] == payload["nearby_contract_owners"]


@pytest.mark.parametrize("count", [0, 1, 360])
def test_independent_context_paths_publish_and_replay_at_both_sizes(materialized: dict[str, Any], count: int) -> None:
    entry = _independent_entry(materialized)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    payload = _compact_independent_payload(dispatch)
    context = payload["nearby_contract_owners"]
    # Force a bound payload even when the context itself fits inline.
    if count == 1:
        payload["no_finding_evidence"].append("Observed dispatched behavior. " * 1200)
    for index in range(count):
        relative = f"context/{'dependency_' * 17}{index:03}.txt"
        path = Path(dispatch["repository_root"]) / relative
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"Shared contract.\n")
        context.append(relative)
    receipt = _publish(entry, payload)
    sizes = receipt["artifact_write_review"]["native_size_preflight"]
    assert sizes["section_byte_counts"]["Scope Inspected"] <= sizes["section_limit"]
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    scope = content.split(b"## Scope Inspected\n", 1)[1].split(b"\n## ", 1)[0]
    if count < 360:
        assert ("- Dependency/context reads: " + ", ".join(context)).encode() in scope
        if count == 1:
            assert metadata["expectation"]["canonical_worker_payload"]["nearby_contract_owners"] == context
    else:
        assert len(", ".join(context).encode()) > sizes["section_limit"]
        assert b"- Dependency/context reads reference: /nearby_contract_owners" in scope
        assert metadata["expectation"]["canonical_worker_payload"]["nearby_contract_owners"] == context
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
    bound = runtime._load_evidence_source(source, require_normalized=True)
    assert isinstance(bound, runtime.LoadedReviewSource)
    record = bound.to_document()
    assert record is not None
    assert record["nearby_contract_owners"] == context
    (line,) = (line for line in scope.splitlines() if line.startswith(b"- Dependency/context reads"))
    forged = b"- Dependency/context reads: context/uninspected.txt"
    for replacement in (b"", forged, line + b"\n" + forged):
        altered_scope = scope.replace(line, replacement, 1)
        altered = content.replace(scope, altered_scope, 1)
        assert any("context paths" in blocker for blocker in plan._review_native_result_blockers(altered, bound.expectation, bound.evidence))


def test_missing_normalized_record_cannot_bypass_independent_payload_binding(materialized: dict[str, Any]) -> None:
    entry = _independent_entry(materialized)
    dispatch = {**entry["dispatch"], "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    content, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": _compact_independent_payload(dispatch)})
    metadata.pop("normalized_record")
    metadata["payload_digest"] = "sha256:" + "0" * 64
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="canonical payload"):
        runtime._load_evidence_source({"artifact_path": entry["artifact_path"], "metadata_path": entry["metadata_path"]})
