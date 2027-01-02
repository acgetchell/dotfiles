"""Explicit reader grammars and truthful external instruction provenance."""

import io
import json
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_git import refresh_comparison_scope
from review_graph_integrity import canonical_json, digest_bytes
from review_graph_plan import plan_from_document
from review_graph_read_provenance import MissingReadProvenanceError, file_identity, verify_runtime_inputs
from review_graph_reads import source_read_operands
from review_graph_session import runtime_command
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _materialize, _run_test_git, _sparse_plan, _worker_input_document, _worker_input_fixture
from test_support_review_graph_evidence import _accept, _compact_audit_payload, _discovery_payload, _publish_worker_bytes
from test_support_review_graph_handoffs import _staging_fixture
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _mutation_with_audit_source


@pytest.mark.parametrize("paths", [["tool.py", "added.txt"], ["tool.py"]])
def test_repair_refreshes_added_and_removed_paths_without_changing_fixed_base(paths: list[str]) -> None:
    base = "a" * 40
    previous = {"head": base, "merge_base": None, "requested_paths": [], "captured_scope_paths": ["tool.py", "old.txt"]}
    command = f"git diff {base} -- tool.py old.txt"
    updated = refresh_comparison_scope(command, previous, {"requested_paths": [], "captured_scope_paths": paths})
    assert shlex.split(updated) == ["git", "--literal-pathspecs", "diff", base, "--", *paths]
    assert previous["captured_scope_paths"] == ["tool.py", "old.txt"]


def test_unsupported_repair_comparison_requests_correction_before_dispatch() -> None:
    with pytest.raises(ValueError, match="plain git diff against the captured immutable base"):
        refresh_comparison_scope("custom comparison script", {"captured_scope_paths": ["old.py"]}, {"captured_scope_paths": ["old.py", "new.py"]})


def test_large_repair_comparison_retains_base_with_bounded_root_scope() -> None:
    base = "a" * 40
    paths = [f"source/long_module_name_{index:04d}.py" for index in range(200)]
    previous = {"head": base, "requested_paths": [], "captured_scope_paths": paths}
    current = {"requested_paths": [], "captured_scope_paths": [*paths, "new.py"]}
    command = f"git --no-pager diff --no-ext-diff --no-textconv {base} --"
    updated = refresh_comparison_scope(command, previous, current)
    assert len(updated) <= 4096
    assert shlex.split(updated) == [*shlex.split(command), "."]
    assert previous["captured_scope_paths"] == paths


@pytest.mark.parametrize("damage", ["changed", "missing", "symlink", "repository"])
def test_bound_external_reads_require_unchanged_external_regular_files(tmp_path: Path, damage: str) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    path = (repository if damage == "repository" else tmp_path) / "instruction.md"
    path.write_text("Required instructions\n")
    inputs = ((str(path), file_identity(str(path))),)
    if damage == "changed":
        path.write_text("Different instructions\n")
    elif damage == "missing":
        path.unlink()
    elif damage == "symlink":
        target = tmp_path / "target.md"
        path.rename(target)
        path.symlink_to(target)
    with pytest.raises(ValueError, match="runtime read"):
        verify_runtime_inputs(inputs, str(repository))


def test_arbitrary_external_declaration_cannot_be_relabelled_for_repair_reuse(tmp_path: Path) -> None:
    external = tmp_path / "external.md"
    external.write_text("Unbound context\n")
    request, entry, source = _mutation_with_audit_source(tmp_path, nearby_contract_owners=(str(external),))
    bindings = json.loads(Path(source["metadata_path"]).read_bytes())["expectation"]["audit_input_identity"]["runtime_inputs"]
    assert entry["dispatch"]["skill_path"] in dict(bindings)
    result = runtime.advance_after_mutation(request)
    assert entry["dispatch"]["evidence_id"] not in result["reused_evidence_ids"]
    assert any(item["reason_code"] == "input-proof-failed" for item in result["reuse_decisions"])
    decision = next(item for item in result["reuse_decisions"] if item["node_id"] == entry["node_id"])
    assert decision["rejected_inputs"] == [{"path": str(external), "classification": "unbound-external-source"}]
    assert "fresh inspection" in decision["reason"]
    coverage = next(item for item in result["coverage_reuse_decisions"] if item["evidence_id"] == entry["dispatch"]["evidence_id"])
    assert coverage["units"][0]["rejected_inputs"] == decision["rejected_inputs"]


@pytest.mark.parametrize("flags", ["-n -A2 -B1", "-C3", "--after-context=2 --before-context=1", "--context 3", "--color never -n", "-no", "--only-matching"])
def test_rg_context_options_resolve_only_actual_file_operands(flags: str) -> None:
    assert source_read_operands(f"rg {flags} 'two words' AGENTS.md pyproject.toml") == ("AGENTS.md", "pyproject.toml")


@pytest.mark.parametrize(
    ("command", "paths"),
    [
        ("rg -o -- '[a-zA-Z0-9+/=]+' docs/run.json", ("docs/run.json",)),
        (
            """rg -n '^name = "delaunay"$' -A 2 Cargo.lock tests/fixtures/checkpoint_no_float_roundtrip/Cargo.lock""",
            ("Cargo.lock", "tests/fixtures/checkpoint_no_float_roundtrip/Cargo.lock"),
        ),
        ("rg first.rs -e 'needle' --only-matching second.rs", ("first.rs", "second.rs")),
    ],
)
def test_rg_positional_operands(command: str, paths: tuple[str, ...]) -> None:
    assert source_read_operands(command) == paths


@pytest.mark.parametrize("program", ["1p", "1,600p", "-e '12,35p'", "'260,277p;501,513p;542,617p'", "'1441,$p'", "'1,$p'", "'$p'", "'1,4p;100,103p;$p'"])
def test_numeric_sed_selection_is_a_bounded_reader(program: str) -> None:
    assert source_read_operands(f"sed -n {program} 'source file.py'") == ("source file.py",)


def test_independent_multiline_read_execution_preserves_all_operands() -> None:
    command = "sed -n '350,696p' docs/dev/testing.md\nsed -n '1,260p' docs/dev/tooling_adoption.md\nrg -n 'pub fn' src/lib.rs\ncat 'other source.rs'\n"
    assert source_read_operands(command) == ("docs/dev/testing.md", "docs/dev/tooling_adoption.md", "src/lib.rs", "other source.rs")


@pytest.mark.parametrize(
    "command",
    [
        "cat tool.py\npython inspect.py",
        "cat tool.py\ngit diff HEAD",
        "cat tool.py\nRead the nearby contracts",
        "cat tool.py &&\ncat other.py",
        "cat tool.py;\ncat other.py",
        "cat tool.py |\ncat other.py",
        "cat tool.py\\\ncat other.py",
        "cat 'tool.py\nother.py'",
        "cat tool.py\n$(cat other.py)",
        "cat tool.py\ncat other.py > output",
        "cat tool.py\nif true; then cat other.py; fi",
        "rg --pre processor pattern tool.py",
        "rg pattern --pre processor tool.py",
        "rg pattern -A tool.py",
        "rg -o pattern -- -A 2 tool.py",
        "rg -Ainvalid pattern tool.py",
        "rg --unknown pattern tool.py",
        "rg -f patterns tool.py",
        "rg pattern",
        "cat tool.py; touch changed",
        "cat tool.py#suffix; git log --oneline",
        "cat tool.py # comment; git log --oneline",
        "cat 'tool.py#suffix'; git log --oneline",
        "cat $(pwd)/tool.py",
        "cat $guidance/AGENTS.md",
        'cat "$guidance/AGENTS.md"',
        "cat `pwd`/AGENTS.md",
        "cat '$guidance/AGENTS.md' | wc -c",
        "sed -i '1p' tool.py",
        "sed -n '$p'",
        "sed -n '$p;2p' file.md",
        "sed -n '$w output' file.md",
        'sed -n "$p" file.md',
        "wc -lc",
        "wc -lcz file.md",
        "wc -cl -",
        "wc --files0-from=list.txt file.md",
        "sed -n '1,10w /tmp/output' tool.py",
        "sed -n '1e id' tool.py",
        "sed -n '1,10p;10q' tool.py",
        "sed -n /pattern/p tool.py",
        "sed -n '1,$p;3w output' tool.py",
    ],
)
def test_ambiguous_or_dependent_readers_remain_unclassified(command: str) -> None:
    assert source_read_operands(command) is None


@pytest.mark.parametrize("operand", ["tool.py#suffix", "'tool.py#suffix'", '"tool.py#suffix"'])
def test_hash_bearing_reader_operands_keep_their_actual_identity(operand: str) -> None:
    assert source_read_operands(f"cat {operand}") == ("tool.py#suffix",)


@pytest.mark.parametrize("content", [None, "", "{", "[]", "null", "{}"])
def test_failed_capture_does_not_prevent_truthful_blocked_publication(tmp_path: Path, content: str | None) -> None:
    document = _worker_input_document(tmp_path / "failed-capture-proof", _sparse_plan())
    command = shlex.join([*runtime_command(Path(runtime.__file__).with_name("capture_scope.py")), "--mode", "baseline"])
    document["state_verification_command"] = command
    entries = runtime.materialize_dispatches(document)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    output = tmp_path / "failed-capture.json"
    if content is not None:
        output.write_text(content)
    ledger = [command + " > " + shlex.quote(str(output))]
    payload = {**_compact_audit_payload(entry, commands=tuple(ledger)), "status": "blocked", "limitations": ["Source capture failed before verification."]}
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert json.loads(Path(entry["worker_payload_path"]).read_bytes()) == payload
    _native, metadata = runtime.compile_review(
        {"dispatch": {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}, "payload": payload}
    )
    inputs = metadata["expectation"]["audit_input_identity"]
    assert str(output) not in dict(inputs.get("runtime_inputs", []))
    assert ledger[0] not in inputs.get("protocol_commands", [])
    assert metadata["normalized_record"]["commands_executed"] == ledger


@pytest.mark.parametrize(
    "reader",
    [
        "sed -n '1,4p;100,103p;$p' tool.py",
        "wc -lc -- tool.py",
        "rg -ni --max-columns 210 value tool.py",
        "rg -in -M210 value tool.py",
        "rg -n -A2 -B1 value tool.py",
        "sed -n '1,600p' tool.py",
    ],
)
def test_live_staging_span_keeps_actual_reader_ledger(tmp_path: Path, reader: str) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    payload = _discovery_payload(audit)
    payload["commands_executed"] = [reader]
    payload["git_dependencies"] = []
    source = _accept(request, audit, payload)
    original = Path(source["artifact_path"]).read_bytes()
    result = runtime.resume_after_external_metadata(request)
    assert audit["node_id"] in result["preserved_node_ids"]
    assert Path(source["artifact_path"]).read_bytes() == original
    record = runtime._load_evidence_source(source, require_normalized=True).to_document()
    assert isinstance(record, dict)
    assert record["commands_executed"] == [reader]


@pytest.mark.parametrize("operation", ["schedule-ready", "fallback-to-coordinator"])
def test_relocated_coordinator_reads_remain_bound_across_staging(tmp_path: Path, operation: str) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    (repository / "tool.py").write_text("value = 2\n")
    capture = _scope_data(git, repository, "baseline", None, ())
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    lifecycle, entries, dispatches = _materialize(tmp_path, capture, plan)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"].get("mode") == "audit")
    request = {**lifecycle, "artifact_store": str(tmp_path / "coordinator")}
    if operation == "schedule-ready":
        request["worker_capacity"] = {"source": "fixture", "concurrent_worker_limit": 3, "active_workers": 3}
    else:
        request.update(node_id=audit["node_id"], worker_created=False, reason="fixture capacity exhaustion")
    request_path, capture_path, journal = (tmp_path / name for name in ("request.json", "capture.json", "journal.jsonl"))
    request_path.write_text(json.dumps(request))
    capture_path.write_text(json.dumps(capture))
    output = tmp_path / "relocated.json"
    arguments = {"input": request_path, "dispatches": dispatches, "current-capture": capture_path, "journal": journal, "output": output}
    assert runtime.main([operation, *(arg for key, path in arguments.items() for arg in (f"--{key}", str(path)))]) == 0
    relocated = json.loads(output.read_text())
    updated = json.loads(Path(relocated["dispatches_path"]).read_text())
    entry = next(item for item in updated["dispatches"] if item["dispatch"]["execution_location"] == "coordinator")
    protocol_paths = [entry[field] for field in ("worker_input_path", "worker_execution_path", "worker_payload_contract_path")]
    payload = _compact_audit_payload(entry, commands=(shlex.join(["cat", *protocol_paths]),))
    _publish_worker_bytes(entry, json.dumps(payload).encode())
    current = {**lifecycle, "journal_path": str(journal)}
    source = _accept(current, entry, payload)
    originals = {path: Path(path).read_bytes() for path in source.values()}
    _run_test_git(git, "-C", str(repository), "add", "tool.py")
    resumed = runtime.resume_after_external_metadata(
        {
            **current,
            "dispatches_path": relocated["dispatches_path"],
            "previous_capture": capture,
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    assert entry["node_id"] in resumed["preserved_node_ids"]
    metadata = json.loads(Path(entry["metadata_path"]).read_text())
    assert set(protocol_paths) <= dict(metadata["expectation"]["audit_input_identity"]["runtime_inputs"]).keys()
    assert metadata["normalized_record"]["commands_executed"] == payload["commands_executed"]
    assert all(Path(path).read_bytes() == content for path, content in originals.items())


def test_undeclared_reader_operand_cannot_hide_external_dependency(tmp_path: Path) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    payload = _discovery_payload(audit)
    payload["commands_executed"] = ["sed -n '1,600p' /unbound/external.py"]
    payload["git_dependencies"] = []
    _accept(request, audit, payload)
    result = runtime.resume_after_external_metadata(request)
    assert audit["node_id"] in result["recheck_node_ids"]
    decision = next(item for item in result["node_decisions"] if item["node_id"] == audit["node_id"])
    assert any(reason.get("path") == "/unbound/external.py" for reason in decision["reasons"])


@pytest.mark.parametrize(
    ("operation", "followed_by_publish", "name"),
    [
        ("persist", False, "reviewer's submission.json"),
        ("review", False, "submitted.json"),
        ("publish", False, "two words.json"),
        ("persist", True, "input$1.json"),
        ("review", True, "reviewer's submission.json"),
        ("publish", True, "submitted.json"),
    ],
)
def test_each_publication_input_requires_identical_bytes(tmp_path: Path, operation: str, name: str, *, followed_by_publish: bool) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    path = tmp_path / name
    rows = [{"operation": operation, "path": str(path)}]
    final = tmp_path / "final.json"
    if followed_by_publish:
        rows.append({"operation": "publish", "path": str(final)})
    content = json.dumps({**_compact_audit_payload(audit), "publication_inputs": rows}).encode()
    inputs = [Path(row["path"]) for row in rows]
    for source in inputs:
        source.write_bytes(content)
    for source in inputs:
        source.write_bytes(content + b"\n")
        with pytest.raises(ValueError, match="submitted worker payload bytes"):
            runtime.review_worker_payload_write(contract, content)
        source.write_bytes(content)
    review = runtime.review_worker_payload_write(contract, content)
    runtime.persist_worker_payload_bytes(contract, content, approval_identity=review["approval_identity"])
    assert Path(contract["worker_payload_path"]).read_bytes() == content


@pytest.mark.parametrize("operand", ['"$HOME/attempt.json"', "$(select-input)", "*.json", "first.json < second.json", "file.json | cat"])
def test_publication_redirect_refuses_ambiguous_input(tmp_path: Path, operand: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    content = json.dumps({**_compact_audit_payload(audit), "publication_inputs": [{"operation": "publish", "path": operand}]}).encode()
    with pytest.raises(ValueError, match="absolute path") as error:
        runtime.publish_worker_payload_bytes(contract, content)
    assert operand in str(error.value)
    assert not Path(contract["worker_payload_path"]).exists()
    (receipt,) = runtime.stdin_rejections(audit["dispatch"])
    assert not json.loads(receipt.read_bytes())["retry_allowed"]


@pytest.mark.parametrize("ledger", ["commands_executed", "files_inspected", "nearby_contract_owners", "publication_inputs"])
def test_invalid_redirect_with_a_peer_read_allows_clean_replacement(tmp_path: Path, ledger: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    audit, other, *_ = [item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit"]
    contract = json.loads(Path(audit["worker_payload_contract_path"]).read_bytes())
    path = tmp_path / "contaminated.json"
    payload = _compact_audit_payload(audit)
    if ledger == "publication_inputs":
        payload[ledger] = [{"operation": "review", "path": other["metadata_path"]}]
    else:
        payload[ledger] = [*payload[ledger], shlex.join(["cat", other["metadata_path"]]) if ledger == "commands_executed" else other["metadata_path"]]
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(path)})
    path.write_bytes(json.dumps({**payload, "unknown_field": True}).encode())
    with pytest.raises(runtime.IsolationPublicationError) as failure:
        runtime.publish_worker_payload_bytes(contract, path.read_bytes())
    assert failure.value.receipt["replacement_allowed"]
    assert Path(failure.value.receipt["rejected_payload"]["path"]).read_bytes() == path.read_bytes()
    assert not runtime.stdin_rejections(contract)
    clean = json.dumps(_compact_audit_payload(audit)).encode()
    assert runtime.publish_worker_payload_bytes(contract, clean)["status"] == "published"
    assert Path(contract["worker_payload_path"]).read_bytes() == clean


def _rejected_redirect(tmp_path: Path, *, defect: str = "unknown_field") -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Reject one real redirected payload with a finding and a metadata error."""
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry, peer, *_ = [item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first = tmp_path / "first.json"
    payload = _compact_audit_payload(entry, commands=("cat -- tool.py",))
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    finding = {"severity": "P3", "location": payload["files_inspected"][0] + ":1", "summary": "Fixture finding", "evidence": "Fixture", "remediation": "Fix"}
    payload.update(status="completed", findings=[finding])
    if defect == "placeholder":
        payload["findings"].insert(0, {**finding, "summary": "Supplied finding"})
        rejected = json.dumps({**payload, "findings": [False, finding]}).encode()
    elif defect == "missing":
        rejected = json.dumps({**payload, "findings": [{key: value for key, value in finding.items() if key != "remediation"}]}).encode()
    elif defect == "null":
        rejected = json.dumps({**payload, "findings": [{**finding, "remediation": None}]}).encode()
    else:
        rejected = json.dumps({**payload, "unknown_field": True}).encode()
    first.write_bytes(rejected)
    for _ in range(2):
        with pytest.raises(ValueError, match={"unknown_field": "unknown_field", "placeholder": "findings"}.get(defect, "remediation")):
            runtime.publish_worker_payload_bytes(contract, rejected)
    return contract, peer, payload


@pytest.mark.parametrize("rewrite", [False, True])
@pytest.mark.parametrize("defect", ["missing", "null", "placeholder"])
def test_redirected_retry_can_complete_but_not_rewrite_a_finding(tmp_path: Path, defect: str, *, rewrite: bool) -> None:
    contract, _, payload = _rejected_redirect(tmp_path, defect=defect)
    second = tmp_path / "second.json"
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    if rewrite:
        payload["findings"][-1]["summary"] = "Changed summary"
    second.write_bytes(json.dumps(payload).encode())
    if rewrite:
        with pytest.raises(ValueError, match="publication correction"):
            runtime.publish_worker_payload_bytes(contract, second.read_bytes())
        assert not Path(contract["worker_payload_path"]).exists()
    else:
        runtime.publish_worker_payload_bytes(contract, second.read_bytes())
        assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()


@pytest.mark.parametrize(
    "change", ["unchanged", "drop-both", "drop-limit", "downgrade", "rewrite-requirement", "repair-reason", "repair-null", "drop-null", "rewrite-sibling"]
)
def test_redirected_retry_preserves_failed_checks_and_requirements(tmp_path: Path, change: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    planned = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    requirement = {
        "requirement_id": planned["requirement_ids"][0],
        "planned_validation_digest": planned["planned_validation_digest"],
        "owner": "review-validator",
        "reason": "Required platform validation",
        "expected_evidence": "Checks pass",
    }
    failed = {"requirement_id": requirement["requirement_id"], "status": "failed", "environment": "current host", "reason": "Platform check failed"}
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_audit_payload(entry)
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    payload.update(validation_requirements=[requirement], validation_limits=[failed])
    invalid: dict[str, Any] = {"unknown_field": True}
    diagnostic = "unknown_field"
    if change == "repair-reason":
        invalid = {"validation_limits": [{**failed, "reason": None}]}
        diagnostic = "reason"
    elif change in {"repair-null", "drop-null", "rewrite-sibling"}:
        invalid = {"validation_limits": [None, failed]}
        diagnostic = "validation_limits"
        if change != "drop-null":
            payload["validation_limits"].insert(0, {**failed, "environment": "other host"})
    first.write_bytes(json.dumps({**payload, **invalid}).encode())
    with pytest.raises(runtime.SchemaValidationError, match=diagnostic):
        runtime.publish_worker_payload_bytes(contract, first.read_bytes())
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    if change == "drop-both":
        payload.update(validation_requirements=[], validation_limits=[])
    elif change == "drop-limit":
        del payload["validation_limits"]
    elif change in {"downgrade", "rewrite-sibling"}:
        failed["status"] = "delegated"
    elif change == "rewrite-requirement":
        requirement["expected_evidence"] = "No checks needed"
    second.write_bytes(json.dumps(payload).encode())
    if change in {"unchanged", "repair-reason", "repair-null"}:
        assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
        saved = json.loads(Path(contract["worker_payload_path"]).read_bytes())
        assert saved["validation_limits"] == ([{**failed, "environment": "other host"}, failed] if change == "repair-null" else [failed])
        assert saved["validation_requirements"] == [requirement]
    else:
        with pytest.raises(ValueError, match=r"publication correction.*failed checks"):
            runtime.publish_worker_payload_bytes(contract, second.read_bytes())
        assert not Path(contract["worker_payload_path"]).exists()


@pytest.mark.parametrize("change", ["repair", "summary", "other-location"])
def test_redirected_semantic_replay_retains_original_preflight_diagnostic(tmp_path: Path, change: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    path = tmp_path / "first.json"
    payload = _compact_audit_payload(entry)
    payload["publication_inputs"] = [{"operation": "publish", "path": str(path)}]
    finding = {"severity": "P3", "location": "not-inspected.py:1", "summary": "Fixture finding", "evidence": "Fixture", "remediation": "Fix"}
    owned = payload["files_inspected"][0]
    other = {**finding, "location": f"{owned}:1", "summary": "Second finding"}
    payload.update(status="completed", findings=[finding, other])
    path.write_bytes(json.dumps(payload).encode())
    messages = []
    for _ in range(2):
        with pytest.raises(ValueError, match="requires one inspected primary path") as failure:
            runtime.publish_worker_payload_bytes(contract, path.read_bytes())
        messages.append(str(failure.value))
    (receipt,) = runtime.stdin_rejections(contract)
    assert messages[0] == messages[1] == json.loads(receipt.read_bytes())["error"]
    assert not Path(contract["worker_payload_path"]).exists()
    second = tmp_path / "corrected.json"
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    finding["location"] = f"{owned}:1"
    if change == "summary":
        finding["summary"] = "Substituted finding"
    elif change == "other-location":
        other["location"] = f"{owned}:2"
    second.write_bytes(json.dumps(payload).encode())
    if change == "repair":
        assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
        assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()
    else:
        with pytest.raises(ValueError, match="publication correction"):
            runtime.publish_worker_payload_bytes(contract, second.read_bytes())


def test_redirected_replacement_has_its_own_correction_history(tmp_path: Path) -> None:
    contract, peer, payload = _rejected_redirect(tmp_path)
    (original,) = runtime.stdin_rejections(contract)
    before = original.read_bytes()
    contaminated = tmp_path / "contaminated.json"
    commands = payload["commands_executed"]
    commands.append(shlex.join(["cat", peer["metadata_path"]]))
    payload["publication_inputs"].append({"operation": "publish", "path": str(contaminated)})
    contaminated.write_bytes(json.dumps(payload).encode())
    with pytest.raises(runtime.IsolationPublicationError) as failure:
        runtime.publish_worker_payload_bytes(contract, contaminated.read_bytes())
    assert failure.value.receipt["replacement_allowed"]
    assert not runtime.stdin_rejections(contract)
    first, second = tmp_path / "clean-first.json", tmp_path / "clean-second.json"
    payload.update(commands_executed=[], publication_inputs=[{"operation": "publish", "path": str(first)}], status="no-findings", findings=[])
    first.write_bytes(json.dumps({**payload, "unknown_field": True}).encode())
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field"):
        runtime.publish_worker_payload_bytes(contract, first.read_bytes())
    (replacement,) = runtime.stdin_rejections(contract)
    assert replacement != original
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
    assert original.read_bytes() == before
    assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()


@pytest.mark.parametrize("different", ["neither", "review", "publication", "missing-worker", "missing-worker-with-ledger"])
def test_redirected_cli_only_promises_recovery_for_verified_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], different: str
) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    persistence = entry["dispatch"]["worker_payload_persistence"]
    source, first, second = tmp_path / "review.json", tmp_path / "first.json", tmp_path / "corrected.json"
    payload = _compact_audit_payload(entry)
    payload["publication_inputs"] = [{"operation": "review", "path": str(source)}, {"operation": "publish", "path": str(first)}]
    content = json.dumps({**payload, "unknown_field": True}).encode()
    source.write_bytes(content + (b"\n" if different == "review" else b""))
    first.write_bytes(content + (b"\n" if different == "publication" else b""))
    if different == "missing-worker-with-ledger":
        monkeypatch.setenv("REVIEW_GRAPH_USAGE_LEDGER", str(tmp_path / "usage.jsonl"))
    if different.startswith("missing-worker"):
        Path(entry["worker_input_path"]).unlink()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content), encoding="utf-8"))
    assert runtime.main(["publish-worker-payload", "--input", entry["worker_payload_contract_path"]]) == 2
    diagnostic = json.loads(capsys.readouterr().err)
    assert any("unknown_field" in item["path"] for item in diagnostic["diagnostics"])
    assert not Path(entry["worker_payload_path"]).exists()
    assert diagnostic["retry_allowed"] is (different == "neither")
    if different.startswith("missing-worker"):
        assert not runtime.stdin_rejections(entry["dispatch"])
        return
    if different != "neither":
        (rejection,) = runtime.stdin_rejections(entry["dispatch"])
        assert not json.loads(rejection.read_bytes())["retry_allowed"]
        assert "submitted worker payload bytes" in diagnostic["notes"][0]
        source.write_bytes(content)
        first.write_bytes(content)
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content), encoding="utf-8"))
        assert runtime.main(["publish-worker-payload", "--input", entry["worker_payload_contract_path"]]) == 2
        assert not json.loads(capsys.readouterr().err)["retry_allowed"]
        assert list(runtime.stdin_rejections(entry["dispatch"])) == [rejection]
        return
    assert len(runtime.stdin_rejections(entry["dispatch"])) == 1
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"


def test_redirected_cli_reports_distinct_retained_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _compact_audit_payload(entry)
    for attempt in (1, 2):
        path = tmp_path / f"attempt-{attempt}.json"
        payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(path)})
        path.write_bytes(json.dumps({**payload, "unknown_field": True}).encode())
        for _ in range(2):
            monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(path.read_bytes()), encoding="utf-8"))
            assert runtime.main(["publish-worker-payload", "--input", entry["worker_payload_contract_path"]]) == 2
            diagnostic = json.loads(capsys.readouterr().err)
            assert diagnostic["retry_allowed"] is (attempt == 1)
            assert diagnostic["handoff_attempt"] == len(runtime.stdin_rejections(entry["dispatch"])) == attempt
            assert diagnostic["maximum_handoff_attempts"] == 2


@pytest.mark.parametrize("failure_point", ["lock", "write"])
@pytest.mark.parametrize("operation", ["publish-worker-payload", "persist-worker-payload"])
def test_redirected_rejection_storage_failure_keeps_schema_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure_point: str, operation: str
) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    path = tmp_path / "first.json"
    payload = _compact_audit_payload(entry)
    payload["publication_inputs"] = [{"operation": "publish", "path": str(path)}]
    path.write_bytes(json.dumps({**payload, "unknown_field": True}).encode())

    def deny_storage(target: Path, *_args: Any, **_kwargs: Any) -> None:
        if failure_point == "lock":
            assert target == Path(entry["worker_input_path"])
        else:
            assert ".stdin-rejected." in target.name
        msg = "receipt directory unavailable"
        raise PermissionError(msg)

    monkeypatch.setattr(runtime, "_submission_lock" if failure_point == "lock" else "_write_bytes_atomically_once", deny_storage)
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field") as failure:
        runtime.publish_worker_payload_bytes(contract, path.read_bytes())
    assert "receipt directory unavailable" in failure.value.__notes__[0]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(path.read_bytes()), encoding="utf-8"))
    args = [operation, "--input", entry["worker_payload_contract_path"]]
    if operation == "persist-worker-payload":
        args.extend(["--payload-stdin", "--approval-identity", runtime.digest_bytes(path.read_bytes())])
    assert runtime.main(args) == 2
    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["diagnostics"] == failure.value.as_dict()["diagnostics"]
    assert diagnostic["notes"] == failure.value.__notes__
    assert not diagnostic["retry_allowed"]
    assert not runtime.stdin_rejections(contract)
    assert not Path(contract["worker_payload_path"]).exists()


@pytest.mark.parametrize("defect", ["null-findings", "scalar-command", "commands_executed", "files_inspected", "nearby_contract_owners"])
def test_redirected_retry_can_correct_malformed_fields_without_losing_reads(tmp_path: Path, defect: str) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_audit_payload(entry, commands=("cat -- tool.py",))
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    if defect == "scalar-command":
        payload["commands_executed"] = ["\n".join(payload["commands_executed"])]
        invalid = {"commands_executed": payload["commands_executed"][0]}
    elif defect == "null-findings":
        invalid = {"findings": None}
    else:
        invalid = {defect: [*payload[defect], None]}
    first.write_bytes(json.dumps({**payload, **invalid}).encode())
    with pytest.raises(runtime.SchemaValidationError, match=next(iter(invalid))):
        runtime.publish_worker_payload_bytes(contract, first.read_bytes())
    (retained,) = runtime.stdin_rejections(contract)
    assert json.loads(retained.read_bytes())["payload"] == json.loads(first.read_bytes())
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    if defect == "commands_executed":
        changed = {**payload, "commands_executed": ["cat -- other.py", *payload["commands_executed"][1:]]}
        second.write_bytes(json.dumps(changed).encode())
        with pytest.raises(ValueError, match=r"publication correction requires this node's .*read history"):
            runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.review_worker_payload_write(contract, second.read_bytes())["approval_identity"]
    runtime.publish_worker_payload_bytes(contract, second.read_bytes())
    assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()
    (retained,) = runtime.stdin_rejections(contract)
    assert json.loads(retained.read_bytes())["payload"] == json.loads(first.read_bytes())


def test_redirected_retry_can_deduplicate_audit_paths_but_not_commands(tmp_path: Path) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_audit_payload(entry, commands=("cat tool.py", "cat tool.py"))
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    paths = payload["files_inspected"]
    first.write_bytes(json.dumps({**payload, "files_inspected": [paths[0], *paths]}).encode())
    with pytest.raises(ValueError, match="files_inspected must be unique"):
        runtime.publish_worker_payload_bytes(contract, first.read_bytes())
    (retained,) = runtime.stdin_rejections(contract)
    assert json.loads(retained.read_bytes())["payload"]["files_inspected"] == [paths[0], *paths]
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps({**payload, "commands_executed": payload["commands_executed"][1:]}).encode())
    with pytest.raises(ValueError, match=r"publication correction requires this node's .*read history"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
    assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()


def test_redirected_history_does_not_authorize_a_duplicate_in_the_correction(tmp_path: Path) -> None:
    contract, _, payload = _rejected_redirect(tmp_path)
    second = tmp_path / "second.json"
    rows = payload["publication_inputs"]
    rows.extend([rows[-1], {"operation": "publish", "path": str(second)}])
    second.write_bytes(json.dumps(payload).encode())
    with pytest.raises(ValueError, match="submitted worker payload bytes"):
        runtime.publish_worker_payload_bytes(contract, second.read_bytes())
    assert not Path(contract["worker_payload_path"]).exists()


@pytest.mark.parametrize("field", ["node_id", "owner", "contract_digest", "input_path"])
def test_redirected_receipt_requires_each_ownership_binding(tmp_path: Path, field: str) -> None:
    contract, peer, payload = _rejected_redirect(tmp_path)
    second = tmp_path / "second.json"
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.review_worker_payload_write(contract, second.read_bytes())["approval_identity"]
    (receipt,) = runtime.stdin_rejections(contract)
    document = json.loads(receipt.read_bytes())
    document[field] = {"input_path": str(second), "contract_digest": digest_bytes(b"other contract")}.get(field, peer["node_id"])
    content = (canonical_json(document) + "\n").encode()
    digest = digest_bytes(content).removeprefix("sha256:")
    moved = receipt.rename(receipt.with_name(f"{contract['node_id']}.stdin-rejected.{digest}.json"))
    moved.chmod(0o600)
    moved.write_bytes(content)
    with pytest.raises(ValueError, match=r"publication correction requires this node's .*read history"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    assert not Path(contract["worker_payload_path"]).exists()


@pytest.mark.parametrize("damage", ["missing", "changed", "unrelated", "current", "receipt", "cross-node", "history", "finding", "exhausted"])
def test_redirected_correction_rejects_unbound_or_rewritten_history(tmp_path: Path, damage: str) -> None:
    contract, peer, payload = _rejected_redirect(tmp_path)
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    rejected = first.read_bytes()
    (receipt,) = runtime.stdin_rejections(contract)
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    expected = "publication correction"
    if damage == "missing":
        first.unlink()
        expected = "regular file"
    elif damage == "changed":
        first.write_bytes(rejected + b"\n")
        expected = "input bytes changed"
    elif damage == "unrelated":
        other = tmp_path / "other.json"
        other.write_bytes(rejected)
        payload["publication_inputs"][0]["path"] = str(other)
    elif damage == "receipt":
        receipt.chmod(0o600)
        receipt.write_bytes(receipt.read_bytes() + b"\n")
        expected = "receipt digest changed"
    elif damage == "cross-node":
        original_node = contract["node_id"]
        contract = json.loads(Path(peer["worker_payload_contract_path"]).read_bytes())
        receipt.with_name(receipt.name.replace(original_node, peer["node_id"])).write_bytes(receipt.read_bytes())
        payload = {**_compact_audit_payload(peer, commands=tuple(payload["commands_executed"])), "publication_inputs": payload["publication_inputs"]}
    elif damage == "history":
        payload["commands_executed"].pop(0)
    elif damage == "finding":
        payload.update(status="no-findings", findings=[])
    elif damage == "exhausted":
        second.write_bytes(json.dumps({**payload, "second_unknown_field": True}).encode())
        with pytest.raises(ValueError, match="second_unknown_field"):
            runtime.publish_worker_payload_bytes(contract, second.read_bytes())
        second = tmp_path / "third.json"
        payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
        expected = "correction exhausted"
    elif damage == "current":
        expected = "submitted worker payload bytes"
    corrected = json.dumps(payload).encode()
    second.write_bytes(corrected + (b" " if damage == "current" else b""))
    with pytest.raises(ValueError, match=expected):
        runtime.publish_worker_payload_bytes(contract, corrected)
    assert not Path(contract["worker_payload_path"]).exists()


def test_required_instruction_declaration_has_one_preserved_correction(tmp_path: Path) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _compact_audit_payload(entry)
    missing = payload["nearby_contract_owners"].pop()
    payload["commands_executed"] = [shlex.join(["cat", missing])]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    rejected = json.dumps(payload).encode()
    with pytest.raises(MissingReadProvenanceError, match="required instruction-read provenance") as failure:
        runtime.publish_worker_payload_bytes(contract, rejected)
    assert missing in str(failure.value)
    assert not Path(entry["worker_payload_path"]).exists()
    attempts = runtime.stdin_rejections(contract)
    assert len(attempts) == 1
    assert json.loads(attempts[0].read_bytes())["payload"] == payload
    payload["nearby_contract_owners"].append(missing)
    corrected = json.dumps(payload).encode()
    runtime.publish_worker_payload_bytes(contract, corrected)
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected
    assert runtime.stdin_rejections(contract) == attempts


def test_second_incomplete_provenance_attempt_exhausts_the_single_correction(tmp_path: Path) -> None:
    _lifecycle, entries = _worker_input_fixture(tmp_path)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _compact_audit_payload(entry)
    required = payload["nearby_contract_owners"]
    assert len(required) >= 2
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    for paths in ([], required[:-1]):
        payload["nearby_contract_owners"] = paths
        with pytest.raises(MissingReadProvenanceError):
            runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    payload["nearby_contract_owners"] = required
    with pytest.raises(ValueError, match="publication correction exhausted"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert len(runtime.stdin_rejections(contract)) == 2
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize(
    "flags", ["-ni", "-in", "-i -n", "-n -i", "--max-columns 210", "--max-columns=210", "-M 210", "-M210", "--max-columns=18446744073709551615", "-M000210"]
)
def test_bounded_search_preserves_explicit_operands(flags: str) -> None:
    assert source_read_operands(f"rg {flags} pattern README.md 'two words.md'") == ("README.md", "two words.md")
    assert source_read_operands(f"rg {flags} pattern") is None


@pytest.mark.parametrize(
    "flags",
    [
        "-nZ",
        "-nM",
        "-ne",
        "-ni1",
        "-M",
        "-M -1",
        "--max-columns=",
        "--max-columns=wide",
        "--max-columns -1",
        "--max-columns ٣",
        "--max-columns=18446744073709551616",
        "--max-columns 18446744073709551616",
        "-M18446744073709551616",
        "-M " + "9" * 5000,
    ],
)
def test_ambiguous_search_is_ineligible(flags: str) -> None:
    assert source_read_operands(f"rg {flags} pattern README.md") is None


@pytest.mark.parametrize(("flags", "end"), [("-l -c", ""), ("-lc", "-- "), ("-cl", ""), ("-wcm", "-- ")])
def test_grouped_counts_bind_all_sources(flags: str, end: str) -> None:
    assert source_read_operands(f"wc {flags} {end}one.csv 'two words.csv'") == ("one.csv", "two words.csv")


def test_grouped_print_only_reads_preserve_dependency_order() -> None:
    assert source_read_operands("sed -n '1,4p;100,103p;$p' one.csv\nsed -n '$p' two.csv") == ("one.csv", "two.csv")


@pytest.mark.parametrize("reader", ["rg -ni -M210 pattern tool.py", "rg -in --max-columns=210 pattern tool.py", "wc -lc -- tool.py", "sed -n '$p' tool.py"])
def test_bounded_read_preserves_the_audit_after_unrelated_repair(tmp_path: Path, reader: str) -> None:
    request, entry, source = _mutation_with_audit_source(tmp_path, reader)
    artifact = Path(source["artifact_path"])
    before = artifact.read_bytes()
    result = runtime.advance_after_mutation(request)
    assert result["reused_evidence_ids"] == [entry["dispatch"]["evidence_id"]]
    assert artifact.read_bytes() == before
    record = runtime._load_evidence_source(source, require_normalized=True).to_document()
    assert record is not None
    assert record["commands_executed"] == [reader]
