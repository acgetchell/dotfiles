"""Tests for compact review-graph runtime compilation."""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from threading import Barrier
from typing import TYPE_CHECKING, Any, cast

import pytest
import review_graph_files as files
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document, main as bootstrap_main
from review_graph_integrity import digest_json
from review_graph_lifecycle import ControlReference, ReviewLifecycle
from review_graph_plan import (
    GraphPlan,
    ValidationArtifact,
    ValidationRequirement,
    ValidationRequirementBinding,
    ValidationUnit,
    graph_plan_digest,
    load_routing_catalog,
    main as plan_main,
    plan_from_document,
    repository_review_proof_expectation,
)
from review_graph_runtime import (
    JournalEventRequest,
    WorkerPayloadWriteError,
    _argument_parser,
    _canonical_worker_payload,
    _expanded_validation_plan,
    _git_path_status,
    _graph_plan,
    _late_validation_quality_blockers,
    _planned_validation_digest,
    _reconciled_handoffs,
    _review_expectation,
    _schema_reference,
    _validation_reconciliation,
    _validation_workspace_audit,
    _worker_prompt,
    _workspace_content_digest,
    _write_bytes_atomically_once,
    _write_bytes_once,
    advance_after_mutation,
    append_journal_event,
    build_routing_projection_document,
    build_synthesis_bundle,
    capture_workspace_snapshot,
    compile_independent_payload,
    compile_review,
    compile_validation,
    finalize_proof,
    main,
    materialize_dispatches,
    next_ready_nodes,
    persist_worker_payload_bytes,
    publish_worker_payload_bytes,
    read_execution_journal,
    reconcile_handoffs,
    review_worker_payload_write,
)
from review_graph_schema import SchemaValidationError, require_schema, require_schema_definition
from test_support_review_graph import (
    ROUTING_CATALOG,
    SCHEMA_ROOT,
    SKILL_ROOT,
    STATE_FIXTURE,
    VALIDATOR_CONTRACT,
    VALIDATOR_SKILL,
    _assessed_fixture_candidates,
    _baseline_capture,
    _captured_rust_repository,
    _compile_timed_fixture,
    _json_plan,
    _late_handoff_replan,
    _prepare_all_fixture_timing,
    _run_test_git,
    _sparse_plan,
    _sparse_plan_document,
    _worker_input_document,
    _worker_input_fixture,
)
from test_support_review_graph_evidence import (
    _compact_audit_payload,
    _compact_independent_payload,
    _compile_cli_paths,
    _compile_materialized_evidence,
    _execution_payload,
    _publish_worker_bytes,
    _source_by_node,
    _typed_synthesis_payload,
)
from test_support_review_graph_integrity import fixture_digest
from test_support_review_graph_lifecycle import (
    _baseline_planning_inputs,
    _compile_repair_fixture_entry,
    _continuation_fixture,
    _late_validation_fixture,
    _late_validation_plan,
    _late_validation_requirement,
    _mutation_request,
    _mutation_with_audit_source,
)
from test_support_review_graph_recovery import _interrupt_recovery_write

if TYPE_CHECKING:
    from collections.abc import Generator

RUST_ERROR_SKILL = SKILL_ROOT / "rust-error-variants" / "SKILL.md"
FORBIDDEN_DISPATCH_KEYS = frozenset(
    {
        "accepted_node_ids",
        "artifact_manifest",
        "blocked_node_ids",
        "complete_lifecycle_ledger",
        "complete_routing_ledger",
        "evidence_contract",
        "execution_journal",
        "in_flight_node_ids",
        "invalidated_node_ids",
        "journal",
        "journal_events",
        "lifecycle",
        "lifecycle_ledger",
        "maintainer_specifications",
        "native_artifacts",
        "node_contract",
        "planning_contract",
        "predecessor_artifacts",
        "predecessor_reports",
        "prior_conclusions",
        "prior_reports",
        "proof",
        "report_contract",
        "repository_review_proof",
        "routing_decisions",
        "routing_ledger",
        "validation_ledger",
    }
)
FORBIDDEN_MAINTAINER_REFERENCES = frozenset(
    {
        "evidence-contract.md",
        "execution-feasibility.md",
        "migration-acceptance.md",
        "node-contract.md",
        "planning-contract.md",
        "report-contract.md",
        "routing-catalog.json",
        "routing-handoff.md",
        "runtime-contract.md",
    }
)


def _assert_compact_dispatches(entries: list[dict[str, Any]]) -> None:
    """Check worker dispatches for coordinator-only fields and references to maintainer specifications."""
    for entry in entries:
        serialized = json.dumps(entry["dispatch"], sort_keys=True)
        present_keys = sorted(key for key in FORBIDDEN_DISPATCH_KEYS if f'"{key}":' in serialized)
        present_references = sorted(reference for reference in FORBIDDEN_MAINTAINER_REFERENCES if reference in serialized)
        assert not present_keys, f"dispatch {entry['node_id']} contains coordinator-only fields: {present_keys}"
        assert not present_references, f"dispatch {entry['node_id']} contains maintainer specifications: {present_references}"


def _dispatch(*, mode: str = "audit") -> dict[str, object]:
    """Build a Rust audit or fix dispatch with the corresponding authorization and worker creation state."""
    return {
        "artifact_id": "artifact://audit-errors",
        "authorization": "review-and-fix" if mode == "fix" else "review-only",
        "after_state": ["scope", "worktree", "repository"],
        "before_state": ["scope", "worktree", "repository"],
        "evidence_id": "review:audit-errors",
        "execution_location": "worker" if mode != "fix" else "coordinator",
        "execution_profile": "grouped",
        "fresh_context": mode != "fix",
        "mode": mode,
        "node_id": "audit-errors" if mode != "fix" else "fix-errors",
        "owned_paths": ["src/error.rs"],
        "predecessor_evidence_ids": [],
        "reference_paths": [],
        "requirement_ids": ["rust.errors"],
        "selection_reason": "typed error behavior changed",
        "skill_id": "rust-error-variants",
        "skill_path": str(RUST_ERROR_SKILL),
        "source_state": ["scope", "worktree", "repository"],
        "state_verification_command": "capture_scope.py --mode branch",
        "worker_created": mode != "fix",
    }


def test_compile_review_builds_verified_artifact_from_compact_payload() -> None:
    content, metadata = compile_review(
        {
            "dispatch": _dispatch(),
            "payload": {
                "files_inspected": ["src/error.rs"],
                "findings": [
                    {
                        "evidence": "the public error path discards its typed source",
                        "location": "src/error.rs:12",
                        "remediation": "preserve the source in the existing variant",
                        "severity": "P2",
                        "summary": "typed error evidence is discarded",
                    }
                ],
                "handoffs": [],
                "limitations": [],
                "scope_limitations": [],
                "nearby_contract_owners": ["src/lib.rs"],
                "status": "completed",
                "validation_requirements": [],
            },
        }
    )

    assert content.startswith(b"# Review Node Result\n")
    assert b"Canonical worker payload" in content
    assert metadata["evidence"]["fresh_context"] is True
    assert metadata["evidence"]["finding_ids"] == ("audit-errors-finding-1",)
    assert metadata["artifact_digest"].startswith("sha256:")


@pytest.mark.parametrize(
    ("field", "invalid", "error"),
    [
        ("expected_after_state", "abc", ValueError),
        ("expected_after_state", ["scope", "worktree"], ValueError),
        ("source_mutation_allowed", "false", TypeError),
        ("coverage_reuse", [], TypeError),
    ],
)
def test_restored_review_expectation_rejects_malformed_fields(field: str, invalid: object, error: type[Exception]) -> None:
    dispatch = _dispatch()
    _, metadata = compile_review({"dispatch": dispatch, "payload": _compact_audit_payload({"dispatch": dispatch})})
    saved = json.loads(json.dumps(metadata["expectation"]))
    with pytest.raises(error, match=field):
        _review_expectation({**saved, field: invalid})


@pytest.mark.parametrize("digest", ["+" + "a" * 63, "a_" + "1" * 62, "\N{FULLWIDTH DIGIT NINE}" * 64, "F" * 64])
def test_compiled_validation_reference_requires_canonical_digest(digest: str) -> None:
    dispatch = _dispatch()
    payload = _compact_audit_payload({"dispatch": dispatch})
    payload["validation_requirements"] = [
        {"requirement_id": "build", "owner": "validator", "reason": "Rebuild.", "expected_evidence": "Pass.", "planned_validation_digest": "sha256:" + digest}
    ]
    with pytest.raises(ValueError, match="planned validation digest must be a SHA-256 digest"):
        compile_review({"dispatch": dispatch, "payload": payload})


def test_compile_fix_binds_changed_paths_and_transition_state() -> None:
    dispatch = _dispatch(mode="fix")
    dispatch.update(
        {
            "after_state": ["scope-after", "worktree-after", "repository-after"],
            "changed_paths": ["src/error.rs"],
            "expected_after_state": ["scope-after", "worktree-after", "repository-after"],
            "planned_paths": ["src/error.rs"],
            "source_mutated": True,
        }
    )
    content, metadata = compile_review(
        {
            "dispatch": dispatch,
            "payload": {
                "changes": [
                    {
                        "contract_preserved": "public compatibility and unrelated error behavior",
                        "files": ["src/error.rs"],
                        "finding_ids": ["incidental-fix-errors-1"],
                        "what_changed": "used the existing typed error variant",
                        "why": "preserves structured caller evidence",
                    }
                ],
                "files_inspected": ["src/error.rs"],
                "findings": [],
                "handoffs": [],
                "limitations": [],
                "scope_limitations": [],
                "nearby_contract_owners": ["src/lib.rs"],
                "status": "completed",
                "validation_requirements": [],
            },
        }
    )

    assert b"changed-as-reported" in content
    assert metadata["evidence"]["source_mutated"] is True


def test_compile_review_rejects_inherited_worker_context() -> None:
    dispatch = _dispatch()
    dispatch["fresh_context"] = False
    with pytest.raises(ValueError, match="fresh_context=true"):
        compile_review(
            {
                "dispatch": dispatch,
                "payload": {
                    "changes": [],
                    "command_policy_attested": True,
                    "commands_executed": [],
                    "files_inspected": ["src/error.rs"],
                    "findings": [],
                    "handoffs": [],
                    "limitations": [],
                    "scope_limitations": [],
                    "nearby_contract_owners": [],
                    "status": "no-findings",
                    "validation_requirements": [],
                },
            }
        )


def test_review_payload_schema_reports_all_field_diagnostics() -> None:
    with pytest.raises(SchemaValidationError) as captured:
        require_schema({"status": "unknown", "unexpected": True}, SCHEMA_ROOT / "review-payload.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    paths = {item["path"] for item in diagnostics}
    assert {"$.changes", "$.command_policy_attested", "$.commands_executed", "$.status", "$.unexpected"} <= paths
    status = next(item for item in diagnostics if item["path"] == "$.status")
    assert status["accepted_values"] == ["completed", "no-findings", "blocked"]


def test_review_payload_schema_accepts_only_one_validation_requirement_shape() -> None:
    payload = {
        "changes": [],
        "command_policy_attested": True,
        "commands_executed": [],
        "files_inspected": [STATE_FIXTURE],
        "findings": [],
        "handoffs": [],
        "limitations": [],
        "nearby_contract_owners": [],
        "scope_limitations": [],
        "status": "no-findings",
        "validation_requirements": [
            {
                "expected_evidence": "planned validation passes",
                "owner": "rust-build-portability",
                "planned_validation_digest": "sha256:" + "0" * 64,
                "reason": "the audit confirms the planned validation need",
                "requirement_id": "baseline-validation",
            }
        ],
    }

    require_schema(payload, SCHEMA_ROOT / "review-payload.schema.json")
    cast("list[dict[str, Any]]", payload["validation_requirements"])[0]["commands"] = ["true"]
    with pytest.raises(SchemaValidationError):
        require_schema(payload, SCHEMA_ROOT / "review-payload.schema.json")


def test_planning_schema_aggregates_enum_and_required_field_diagnostics() -> None:
    with pytest.raises(SchemaValidationError) as captured:
        require_schema({"validation_requirements": [{"execution_strategy": "distributed"}]}, SCHEMA_ROOT / "planning-input.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    paths = {item["path"] for item in diagnostics}
    strategy_path = "$.validation_requirements[0].execution_strategy"
    assert {"$.captured_paths", "$.scope_fingerprint", strategy_path} <= paths
    strategy = next(item for item in diagnostics if item["path"] == strategy_path)
    assert strategy["accepted_values"] == ["sequential", "parallel-independent"]


def test_bootstrap_reports_invalid_requested_scope_at_its_field_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    document = _sparse_plan_document()
    validation = cast("list[dict[str, Any]]", document["validation_requirements"])[0]
    validation["requested_scope"] = "baseline-current-host-ci"
    capture_path = tmp_path / "capture.json"
    template_path = tmp_path / "template.json"
    output_path = tmp_path / "bootstrap.json"
    capture_path.write_text(json.dumps(_baseline_capture()), encoding="utf-8")
    template_path.write_text(json.dumps(document), encoding="utf-8")

    result = bootstrap_main(["--capture", str(capture_path), "--input", str(template_path), "--output", str(output_path)])

    error = json.loads(capsys.readouterr().err)
    diagnostics = cast("list[dict[str, Any]]", error["diagnostics"])
    diagnostic = next(item for item in diagnostics if item["path"] == "$.validation_requirements[0].requested_scope")
    assert result == 2
    assert not output_path.exists()
    assert diagnostic["message"] == "unknown value 'baseline-current-host-ci'"
    assert diagnostic["accepted_values"] == ["branch", "staged", "worktree", "baseline", "release"]


def test_runtime_operations_publish_schema_valid_examples_and_help_links(capsys: pytest.CaptureFixture[str]) -> None:
    examples_path = SCHEMA_ROOT.parent / "runtime-operation-examples-v1.json"
    schema_path = SCHEMA_ROOT / "runtime-operation-inputs.schema.json"
    examples = json.loads(examples_path.read_text(encoding="utf-8"))

    for operation, example in examples.items():
        require_schema_definition(example, schema_path, operation)
        with pytest.raises(SystemExit) as exit_status:
            _argument_parser().parse_args([operation, "--help"])
        assert exit_status.value.code == 0
        help_text = capsys.readouterr().out
        assert f"#/$defs/{operation}" in help_text
        assert f"runtime-operation-examples-v1.json#/{operation}" in help_text
        if operation == "next-ready":
            assert "missing or zero-byte file is" in help_text
            assert "an empty journal" in help_text


@pytest.mark.parametrize("value", [1, 1.0])
def test_review_payload_schema_rejects_numeric_true_constants(value: float) -> None:
    with pytest.raises(SchemaValidationError) as captured:
        require_schema({"command_policy_attested": value}, SCHEMA_ROOT / "review-payload.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    assert any(item["path"] == "$.command_policy_attested" and item["code"] == "const" for item in diagnostics)


@pytest.mark.parametrize("value", [True, False])
def test_planning_schema_rejects_boolean_schema_versions(value: bool) -> None:
    with pytest.raises(SchemaValidationError) as captured:
        require_schema({"schema_version": value}, SCHEMA_ROOT / "planning-input.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    assert any(item["path"] == "$.schema_version" for item in diagnostics)


@pytest.mark.parametrize("exit_code", ["signal", "1.0", "+ 1", "+12", "", "-9", "0", "none"])
def test_validation_payload_schema_rejects_exit_code_strings(exit_code: str) -> None:
    payload = {
        "schema_version": 4,
        "artifacts": [],
        "executions": [
            {
                "artifact_paths": [],
                "command": "true",
                "elapsed": "0s",
                "evidence": "command completed",
                "executor": "validation-001",
                "exit_code": exit_code,
                "result": "passed",
                "working_directory": "/repo",
            }
        ],
        "limitations": [],
        "status": "passed",
    }

    with pytest.raises(SchemaValidationError) as captured:
        require_schema(payload, SCHEMA_ROOT / "validation-payload.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    assert any(item["path"] == "$.executions[0].exit_code" and item["code"] == "type" for item in diagnostics)


@pytest.mark.parametrize("exit_code", [-9, 0, None])
def test_validation_payload_schema_accepts_supported_exit_codes(exit_code: int | None) -> None:
    require_schema(
        {
            "schema_version": 4,
            "artifacts": [],
            "executions": [
                {
                    "artifact_paths": [],
                    "command": "true",
                    "elapsed": "0s",
                    "evidence": "command completed",
                    "executor": "validation-001",
                    "exit_code": exit_code,
                    "result": "passed",
                    "working_directory": "/repo",
                }
            ],
            "limitations": [],
            "status": "passed",
        },
        SCHEMA_ROOT / "validation-payload.schema.json",
    )


@pytest.mark.parametrize("path", sorted(SCHEMA_ROOT.glob("*.schema.json")), ids=lambda path: path.name)
def test_published_schema_identifies_its_format(path: Path) -> None:
    schema = json.loads(path.read_bytes())
    assert schema["$id"].rsplit("/", 1)[-1] == path.name
    assert schema["title"].strip()
    version = schema["x-format-version"]
    assert type(version) is int
    assert version > 0
    if field := schema.get("properties", {}).get("schema_version"):
        assert field["const"] == version


def test_schema_reference_reports_canonical_version_and_rejects_filename_mismatch(tmp_path: Path) -> None:
    review = _schema_reference(SCHEMA_ROOT / "review-payload.schema.json")
    validation = _schema_reference(SCHEMA_ROOT / "validation-payload.schema.json")
    mismatched = tmp_path / "different.schema.json"
    mismatched.write_text(
        json.dumps({"$id": "https://openai.com/codex/review-graph/validation-payload.schema.json", "required": [], "type": "object"}), encoding="utf-8"
    )

    assert review["version"] == 1
    assert validation["version"] == 4
    with pytest.raises(ValueError, match="filename does not match"):
        _schema_reference(mismatched)


@pytest.mark.parametrize(
    ("section", "identity_field", "missing_field"),
    [("routing_decisions", "catalog_id", "router_id"), ("routing_overrides", "catalog_id", "disposition")],
    ids=["routing-decisions", "routing-overrides"],
)
def test_planning_schema_reports_item_diagnostics(section: str, identity_field: str, missing_field: str) -> None:
    with pytest.raises(SchemaValidationError) as captured:
        require_schema({section: [{identity_field: "rust.errors", "unexpected": True}]}, SCHEMA_ROOT / "planning-input.schema.json")

    diagnostics = captured.value.as_dict()["diagnostics"]
    paths = {item["path"] for item in diagnostics}
    assert f"$.{section}[0].{missing_field}" in paths
    assert f"$.{section}[0].unexpected" in paths


@pytest.mark.parametrize(("attempt", "retry_allowed"), [(1, True), (2, False)])
def test_compile_cli_allows_at_most_one_schema_retry(tmp_path: Path, capsys: pytest.CaptureFixture[str], attempt: int, retry_allowed: bool) -> None:
    request = tmp_path / f"request-{attempt}.json"
    request.write_text(json.dumps({"dispatch": {}, "handoff_attempt": attempt, "payload": {"status": "unknown", "unexpected": True}}), encoding="utf-8")

    result = main(
        [
            "compile-review",
            "--input",
            str(request),
            "--artifact",
            str(tmp_path / f"artifact-{attempt}.md"),
            "--metadata",
            str(tmp_path / f"metadata-{attempt}.json"),
        ]
    )

    diagnostic = json.loads(capsys.readouterr().err)
    assert result == 2
    assert diagnostic["handoff_attempt"] == attempt
    assert diagnostic["maximum_handoff_attempts"] == 2
    assert diagnostic["retry_allowed"] is retry_allowed
    assert len(diagnostic["diagnostics"]) > 2


def test_bootstrap_plan_edits_are_local_to_each_field() -> None:
    capture = {"captured_scope_paths": ["a.py"], "captured_path_line_bounds": {"a.py": 1}}
    template = {"routing_overrides": [], "validation_requirements": [{"commands": ["just ci"]}, {}]}
    plan = bootstrap_document(capture, template)
    first, second = plan["validation_requirements"]
    first["captured_paths"].append("b.py")
    first["commands"].clear()
    first["allowed_artifacts"].append({"path": "output.txt"})
    plan["captured_paths"].clear()
    plan["captured_path_line_bounds"].clear()
    plan["routing_overrides"].append({"reason": "edited"})

    assert first["captured_paths"] == ["a.py", "b.py"]
    assert second["captured_paths"] == plan["captured_scope_paths"] == ["a.py"]
    assert second["allowed_artifacts"] == []
    assert bootstrap_document(capture, template)["validation_requirements"][0]["allowed_artifacts"] == []
    assert capture == {"captured_scope_paths": ["a.py"], "captured_path_line_bounds": {"a.py": 1}}
    assert template == {"routing_overrides": [], "validation_requirements": [{"commands": ["just ci"]}, {}]}


def test_bootstrap_capture_overrides_template_and_defaults_fill_missing_fields() -> None:
    capture = {"capture_mode": "baseline", "captured_scope_paths": ["current.py"]}
    template = {
        "captured_paths": ["stale.py"],
        "release_readiness": True,
        "routing_decisions": [],
        "validation_requirements": [{"captured_paths": ["stale.py"], "required": False}, {}],
    }
    plan = bootstrap_document(capture, template)
    first, second = plan["validation_requirements"]

    assert plan["captured_paths"] == first["captured_paths"] == ["current.py"]
    assert first["required"] is False
    assert second["required"] is True
    assert plan["release_readiness"] is True
    assert plan["scope_mode"] == "baseline"
    assert "routing_overrides" not in plan


def test_next_ready_replays_in_bootstrap_proof_root_and_preserves_control(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git, _repository, template, capture = _baseline_planning_inputs(tmp_path)
    proof = tmp_path / "proof"
    proof.mkdir()
    bundle = proof / "bootstrap.json"
    template_path = proof / "template.json"
    capture_path = proof / "capture.json"
    template_path.write_text(json.dumps(template), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    assert bootstrap_main(["--capture", str(capture_path), "--input", str(template_path), "--output", str(bundle)]) == 0
    assert main(json.loads(capsys.readouterr().out)["next_command"][2:]) == 0
    dispatches = json.loads(capsys.readouterr().out)["output"]["path"]
    control = bundle.with_suffix(".control")
    original = {path: path.read_bytes() for path in control.iterdir()}
    assert control / "identity.json" in original
    args = [
        "next-ready",
        "--input",
        str(bundle),
        "--dispatches",
        dispatches,
        "--journal",
        str(proof / "events.jsonl"),
        "--current-capture",
        str(capture_path),
        "--output-dir",
    ]
    marker = control / "user-stop.json"
    assert main([*args, str(marker / "nested")]) == 2
    assert "shared control markers" in capsys.readouterr().err
    assert not marker.exists()
    assert main([*args, str(proof)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    path = Path(receipt["output"]["path"])
    assert path.parent == proof
    assert path.name.startswith("next-ready.000000.")
    assert receipt["output_generation"] == 0
    assert json.loads(path.read_bytes())["ready_dispatches"]
    assert main([*args, str(proof)]) == 0
    assert json.loads(capsys.readouterr().out)["output"] == receipt["output"]
    assert {path: path.read_bytes() for path in control.iterdir()} == original


def test_bootstrap_binds_capture_and_validation_fingerprints_without_field_renaming(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git, _repository, template, capture = _baseline_planning_inputs(tmp_path)

    document = bootstrap_document(capture, template)
    require_schema(document, SCHEMA_ROOT / "planning-input.schema.json")

    validation = document["validation_requirements"][0]
    assert validation["source_state"] == [capture[field] for field in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")]
    assert validation["captured_paths"] == capture["captured_scope_paths"]
    assert document["captured_paths"] == capture["captured_scope_paths"]

    capture_path = tmp_path / "capture.json"
    template_path = tmp_path / "template.json"
    bundle_path = tmp_path / "bootstrap.json"
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    template_path.write_text(json.dumps(template), encoding="utf-8")
    assert bootstrap_main(["--capture", str(capture_path), "--input", str(template_path), "--output", str(bundle_path)]) == 0

    receipt = json.loads(capsys.readouterr().out)
    assert receipt["output"]["path"] == str(bundle_path)
    assert receipt["next_command"][2] == "materialize-dispatches"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    command = shlex.split(bundle["materialization_input"]["state_verification_command"])
    assert Path(command[0]).is_absolute()
    assert Path(command[1]).is_absolute()
    assert Path(command[1]).stat().st_mode & 0o111
    verification = subprocess.run(command, check=False, capture_output=True)  # noqa: S603 - bootstrap-owned absolute command.
    assert verification.returncode == 0, verification.stderr
    observed = json.loads(verification.stdout)
    assert observed == capture

    assert plan_main(["--input", str(bundle_path)]) == 0
    assert json.loads(capsys.readouterr().out) == bundle["plan"]
    assert main(receipt["next_command"][2:]) == 0
    materialized_receipt = json.loads(capsys.readouterr().out)
    assert json.loads(Path(materialized_receipt["launch_manifest_reference"]["path"]).read_bytes())["nodes"]
    assert Path(materialized_receipt["output"]["path"]).is_file()


@pytest.mark.parametrize(
    ("plan", "stage_plan", "diagnostic"),
    [
        ({"dispatch_allowed": True}, {"dispatch_allowed": True}, "missing current fields"),
        ({"dispatch_allowed": True}, {"dispatch_allowed": 1}, "identical terminal plan"),
    ],
)
def test_planner_rejects_malformed_bundle_plans(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], plan: dict[str, object], stage_plan: dict[str, object], diagnostic: str
) -> None:
    bundle = {"schema_version": 1, "plan": plan, "planning_input": {}, "materialization_input": {"plan": stage_plan}, "lifecycle_input": {"plan": plan}}
    bundle_path = tmp_path / "bootstrap.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    assert plan_main(["--input", str(bundle_path)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    error = json.loads(captured.err)
    assert error["status"] == "rejected"
    assert diagnostic in error["message"]


def test_advance_after_mutation_invalidates_only_baseline_owners_and_dependents(tmp_path: Path) -> None:
    request = _mutation_request(tmp_path)
    old_plan = _graph_plan(request["plan"])

    result = advance_after_mutation(request)

    assert result["status"] == "advanced"
    assert result["repair_epoch"]["recapture_count"] == 1
    assert result["repair_epoch"]["fix_nodes"] == [{"mode": "fix", "node_id": "fix-epoch-001", "serialized": True}]
    assert {item["state"] for item in result["invalidated_nodes"]} == {"awaiting-replan"}
    assert result["newly_touched_paths"] == []
    assert result["repair_epoch"]["changed_paths"] == ["state.rs"]
    assert result["capture"] == request["new_capture"]
    expected_affected = {node.node_id for node in old_plan.actual_worker_nodes if "state.rs" in node.coverage or node.mode in {"validation", "synthesis"}}
    assert {record["node_id"] for record in result["invalidated_nodes"]} == expected_affected
    assert set(result["unaffected_node_ids"]) == {node.node_id for node in old_plan.actual_worker_nodes} - expected_affected
    assert result["unaffected_node_ids"]
    assert result["dispatch_set"]["source_state"] == result["new_source_state"]
    new_node_ids = {node["node_id"] for node in result["new_plan"]["actual_worker_nodes"]}
    new_evidence_ids = {entry["dispatch"]["evidence_id"] for entry in result["dispatch_set"]["dispatches"]}
    assert all(node_id.startswith("repair-epoch-001-") for node_id in new_node_ids)
    assert set(result["stale_evidence_ids"]).isdisjoint(new_evidence_ids)
    expectation = repository_review_proof_expectation(_graph_plan(json.loads(json.dumps(result["new_plan"]))), source_state=tuple(result["new_source_state"]))
    assert expectation.final_synthesis_identity == ("repair-epoch-001-repository-synthesis", "repository-production-review", "synthesis")


def test_mutation_delta_uses_immediately_prior_capture_for_already_dirty_files(tmp_path: Path) -> None:
    request = _mutation_request(tmp_path)
    first = advance_after_mutation(request)
    repository = Path(request["new_capture"]["repository_root"])
    (repository / "state.rs").write_text("pub fn state() { assert!(false); }\n", encoding="utf-8")
    git = shutil.which("git")
    assert git is not None
    next_capture = _scope_data(git, repository, "baseline", None, ())
    assert next_capture["status"] == first["capture"]["status"]
    next_request = {
        **request,
        "authorization_before": "review-and-fix",
        "new_capture": next_capture,
        "plan": json.loads(json.dumps(first["new_plan"])),
        "previous_capture": first["capture"],
        "repair_epoch": 2,
        "source_state": first["new_source_state"],
    }

    result = advance_after_mutation(next_request)

    assert result["repair_epoch"]["changed_paths"] == ["state.rs"]
    assert result["newly_touched_paths"] == []
    with pytest.raises(ValueError, match="immediately prior plan source_state"):
        advance_after_mutation({**next_request, "previous_capture": request["previous_capture"]})


@pytest.mark.parametrize("nearby_contract_owners", [(), ("state.rs",)], ids=["unaffected", "inspected-dependency-changed"])
def test_mutation_reuses_only_unaffected_raw_evidence_without_relabeling_its_source_state(tmp_path: Path, nearby_contract_owners: tuple[str, ...]) -> None:
    request, entry, source = _mutation_with_audit_source(tmp_path, nearby_contract_owners=nearby_contract_owners)
    artifact_path, metadata_path = Path(source["artifact_path"]), Path(source["metadata_path"])
    content, metadata_bytes = artifact_path.read_bytes(), metadata_path.read_bytes()
    dispatch = entry["dispatch"]

    result = advance_after_mutation(request)

    expected_preserved = [] if nearby_contract_owners else [{"node_id": entry["node_id"], "source": source, "evidence_id": dispatch["evidence_id"]}]
    assert result["preserved_evidence"] == expected_preserved
    assert result["preservation_policy"] == "verified-unchanged-audit-inputs"
    assert artifact_path.read_bytes() == content
    assert metadata_path.read_bytes() == metadata_bytes
    assert (entry["node_id"] in {record["node_id"] for record in result["invalidated_nodes"]}) == bool(nearby_contract_owners)
    with pytest.raises(ValueError, match="different source state"):
        build_synthesis_bundle({"source_state": result["new_source_state"], "sources": [source]})
    if nearby_contract_owners:
        assert result["reused_evidence_ids"] == []
    else:
        assert result["reused_evidence_ids"] == [dispatch["evidence_id"]]
        assert dispatch["evidence_id"] not in result["stale_evidence_ids"]
        plan = _graph_plan(json.loads(json.dumps(result["new_plan"])))
        assert not any(node.skill_id == dispatch["skill_id"] and node.coverage == ("tool.py",) for node in plan.actual_worker_nodes)
        bundle = build_synthesis_bundle({"plan": _json_plan(plan), "source_state": result["new_source_state"], "sources": []})
        assert bundle["records"][0]["evidence_id"] == dispatch["evidence_id"]
        assert bundle["records"][0]["reuse"] == {"original_source_state": request["source_state"], "verified_source_state": result["new_source_state"]}


@pytest.mark.parametrize("changed_path", ["state.rs", "tool.py", "AGENTS.md"])
def test_repeated_mutation_retains_or_expires_prior_nonexecutable_reuse(tmp_path: Path, changed_path: str) -> None:
    request, entry, source = _mutation_with_audit_source(tmp_path, instructions=changed_path == "AGENTS.md")
    first = advance_after_mutation(request)
    artifact_bytes = Path(source["artifact_path"]).read_bytes()
    repository = Path(request["new_capture"]["repository_root"])
    assert changed_path in first["capture"]["captured_scope_paths"]
    (repository / changed_path).write_text("// another source change\n", encoding="utf-8")
    git = shutil.which("git")
    assert git is not None
    next_request = {
        **request,
        **json.loads(json.dumps(first["lifecycle_input"])),
        "changed_paths": [changed_path],
        "previous_capture": first["capture"],
        "new_capture": _scope_data(git, repository, "baseline", None, ()),
        "repair_epoch": 2,
    }
    next_request.pop("sources")  # The prior plan owns immutable reused-source locations.
    second = advance_after_mutation(next_request)

    evidence_id = entry["dispatch"]["evidence_id"]
    assert (evidence_id in second["reused_evidence_ids"]) == (changed_path == "state.rs")
    assert (evidence_id in second["stale_evidence_ids"]) == (changed_path != "state.rs")
    fresh_audit = any(
        node["skill_id"] == entry["dispatch"]["skill_id"] and node["coverage"] == ("tool.py",) for node in second["new_plan"]["actual_worker_nodes"]
    )
    assert fresh_audit == (changed_path != "state.rs")
    assert Path(source["artifact_path"]).read_bytes() == artifact_bytes
    if changed_path == "state.rs":
        transition = second["new_plan"]["audit_reuse_transitions"][0]
        assert transition["source_state"] == tuple(request["source_state"])
        assert transition["target_state"] == tuple(second["new_source_state"])


@pytest.mark.parametrize("case", ["artifact", "snapshot", "instructions", "scope", "target", "missing-transition"])
def test_mutation_reuse_rejects_tampered_provenance_before_synthesis(tmp_path: Path, case: str) -> None:
    request, _entry, source = _mutation_with_audit_source(tmp_path)
    result = advance_after_mutation(request)
    document: dict[str, Any] = {**json.loads(json.dumps(result["lifecycle_input"])), "sources": [source]}
    plan = document["plan"]
    if case == "artifact":
        Path(source["artifact_path"]).write_bytes(b"tampered")
    elif case == "snapshot":
        origin = next(item for item in plan["reuse_source_snapshots"] if item["repository_state_fingerprint"] == request["source_state"][2])
        origin["repository_path_fingerprints"] = [[path, "f" * 64 if path == "tool.py" else digest] for path, digest in origin["repository_path_fingerprints"]]
    elif case == "instructions":
        (Path(request["new_capture"]["repository_root"]) / "AGENTS.md").write_text("New mandatory audit instructions.\n", encoding="utf-8")
    elif case == "scope":
        plan["reused_review_identities"][0]["planned_paths"] = ["state.rs"]
    elif case == "target":
        plan["audit_reuse_transitions"][0]["target_state"] = request["source_state"]
    else:
        plan["audit_reuse_transitions"] = []

    with pytest.raises(ValueError, match=r"digest|fingerprint|identity|identities|source state|scope|instructions"):
        build_synthesis_bundle(document)


def test_synthesis_reports_missing_current_reuse_snapshot_without_key_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request, _entry, source = _mutation_with_audit_source(tmp_path)
    result = advance_after_mutation(request)
    document: dict[str, Any] = {**result["lifecycle_input"], "source_state": request["source_state"], "sources": [source]}
    document["plan"]["reuse_source_snapshots"] = []
    input_path = tmp_path / "synthesis.json"
    output_path = tmp_path / "bundle.json"
    input_path.write_text(json.dumps(document), encoding="utf-8")

    assert main(["synthesis-bundle", "--input", str(input_path), "--output", str(output_path)]) == 2
    assert "review_graph_runtime: audit reuse lacks a source snapshot for current source_state" in capsys.readouterr().err
    assert not output_path.exists()


def test_scheduler_verifies_each_reused_audit_once_per_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, _entry, source = _mutation_with_audit_source(tmp_path)
    result = advance_after_mutation(request)
    lifecycle = result["lifecycle_input"]
    document = {**lifecycle, "current_source_state": lifecycle["source_state"]}

    dispatch_set = materialize_dispatches(
        {
            **document,
            "artifact_store": str(tmp_path / "explicit-reuse"),
            "authorization": "review-only",
            "repository_root": request["new_capture"]["repository_root"],
            "sources": [source],
            "state_verification_command": request["state_verification_command"],
        }
    )
    load = runtime._load_evidence_source
    loaded: list[dict[str, Any]] = []

    def track_source(raw: dict[str, Any], *, require_normalized: bool = False) -> runtime.LoadedEvidenceSource:
        loaded.append(raw)
        return load(raw, require_normalized=require_normalized)

    monkeypatch.setattr(runtime, "_load_evidence_source", track_source)
    ready = next_ready_nodes(document, journal_events=(), dispatch_set=dispatch_set)
    assert ready["reused_sources"] == [source]
    assert loaded.count(source) == 1

    Path(source["artifact_path"]).write_bytes(b"altered after the first scheduling decision")
    with pytest.raises(ValueError, match="digest"):
        next_ready_nodes(document, journal_events=(), dispatch_set=dispatch_set)
    assert loaded.count(source) == 2


def test_repair_skips_unchanged_audit_through_scheduling_synthesis_and_final_proof(tmp_path: Path) -> None:
    request, old_entry, old_source = _mutation_with_audit_source(tmp_path)
    original_artifact = Path(old_source["artifact_path"]).read_bytes()
    original_metadata = Path(old_source["metadata_path"]).read_bytes()
    result = advance_after_mutation(request)
    lifecycle = json.loads(json.dumps(result["lifecycle_input"]))
    plan = _graph_plan(lifecycle["plan"])
    dispatches = result["dispatch_set"]
    _prepare_all_fixture_timing(dispatches)
    evidence_id = old_entry["dispatch"]["evidence_id"]
    assert result["reused_evidence_ids"] == [evidence_id]
    # One retained audit leaves the queue; one fresh independent review joins it.
    assert plan.complete_node_count == len(request["plan"]["actual_worker_nodes"])
    assert sum(node.mode == "independent-review" for node in plan.actual_worker_nodes) == 1
    assert not any(item["dispatch"].get("skill_id") == old_entry["dispatch"]["skill_id"] for item in dispatches["dispatches"])
    journal = tmp_path / "repair.jsonl"
    sources: list[dict[str, str]] = []
    executed: list[str] = []
    for _ in range(plan.complete_node_count + 1):
        events, _states, _head = read_execution_journal(journal, plan=plan, source_state=tuple(lifecycle["source_state"]))
        ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=dispatches)
        assert ready["reused_evidence_ids"] == [evidence_id]
        if ready["complete"]:
            break
        assert ready["ready_dispatches"], ready
        for entry in ready["ready_dispatches"]:
            if entry["dispatch"].get("mode") == "synthesis":
                bundle = build_synthesis_bundle({**lifecycle, "sources": sources})
                reused = next(item for item in bundle["records"] if item["evidence_id"] == evidence_id)
                assert reused["reuse"]["original_source_state"] == request["source_state"]
            sources.append(_compile_repair_fixture_entry(entry, lifecycle, journal))
            executed.append(entry["node_id"])
    else:
        pytest.fail("repair graph did not reach completion within its node bound")
    assert len(executed) == plan.complete_node_count
    assert old_entry["node_id"] not in executed

    lifecycle_path, dispatch_path, capture_path, proof_path = (tmp_path / name for name in ("lifecycle.json", "dispatch.json", "capture.json", "proof.json"))
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    dispatch_path.write_text(json.dumps(dispatches), encoding="utf-8")
    capture_path.write_text(json.dumps(result["capture"]), encoding="utf-8")
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                str(lifecycle_path),
                "--dispatches",
                str(dispatch_path),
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
    final = json.loads(proof_path.read_text(encoding="utf-8"))
    assert final["graph_proof_status"] == "complete", final["blockers"]
    assert evidence_id in final["proof"]["accepted_review_evidence_ids"]
    assert evidence_id not in final["proof"]["stale_evidence_ids"]
    assert {item[1] for item in final["proof"]["exact_reused_review_evidence"]} == {evidence_id}
    assert Path(old_source["artifact_path"]).read_bytes() == original_artifact
    assert Path(old_source["metadata_path"]).read_bytes() == original_metadata

    unproven = deepcopy(lifecycle)
    unproven["plan"]["audit_reuse_transitions"] = []
    unproven["plan"]["reuse_source_snapshots"] = []
    rejected = finalize_proof({**unproven, "current_source_state": lifecycle["source_state"], "sources": [*sources, old_source]})
    assert rejected["graph_proof_status"] == "incomplete"
    assert any("different source state" in blocker for blocker in rejected["blockers"])


def test_new_baseline_file_invalidates_its_expanded_owners_not_unrelated_leaves(tmp_path: Path) -> None:
    request = _mutation_request(tmp_path)
    repository = Path(request["new_capture"]["repository_root"])
    (repository / "state.rs").write_text("pub fn state() {}\n", encoding="utf-8")
    (repository / "extra.py").write_text("value = 2\n", encoding="utf-8")
    git = shutil.which("git")
    assert git is not None
    request.update({"changed_paths": ["extra.py"], "new_capture": _scope_data(git, repository, "baseline", None, ())})
    # The coordinator reassesses affected contracts and expands their owned paths.
    for decision in request["planning_template"]["routing_overrides"]:
        if decision["catalog_id"].startswith("python."):
            decision["review_surface"].append("extra.py")
            decision["applicability_evidence"].append("extra.py extends the existing Python contract")

    result = advance_after_mutation(request)

    assert result["newly_touched_paths"] == ["extra.py"]
    assert result["repair_epoch"]["changed_paths"] == ["extra.py"]
    old_plan = _graph_plan(request["plan"])
    invalidated = {record["node_id"] for record in result["invalidated_nodes"]}
    assert {node.node_id for node in old_plan.actual_worker_nodes if node.mode == "audit" and "tool.py" in node.coverage} <= invalidated
    assert not {node.node_id for node in old_plan.actual_worker_nodes if node.mode == "audit" and "state.rs" in node.coverage} & invalidated


def test_mutation_does_not_carry_stale_exact_reuse_assertions_into_new_plan(tmp_path: Path) -> None:
    request = _mutation_request(tmp_path)
    override = request["planning_template"]["routing_overrides"][0]
    override.update({"disposition": "exact-evidence-reused", "evidence_id": "review:old-audit"})
    request["planning_template"]["validation_requirements"][0]["evidence_id"] = "validation:old-validator"

    result = advance_after_mutation(request)

    assert not result["new_plan"]["exact_reused_review_evidence"]
    assert all(mapping["evidence_id"] is None for mapping in result["new_plan"]["validation_evidence_mapping"])
    assert override["disposition"] == "exact-evidence-reused"
    assert override["evidence_id"] == "review:old-audit"


def test_mutation_accepts_removal_from_the_previous_untracked_scope(tmp_path: Path) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    scratch = repository / "scratch.py"
    scratch.write_text("value = 2\n", encoding="utf-8")
    previous_capture = _scope_data(git, repository, "baseline", None, ())
    plan = plan_from_document(
        bootstrap_document(previous_capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository
    )
    scratch.unlink()

    result = advance_after_mutation(
        {
            "artifact_store": str(tmp_path / "proof-store"),
            "authorization_after": "review-and-fix",
            "authorization_before": "review-and-fix",
            "changed_paths": ["scratch.py"],
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "plan": _json_plan(plan),
            "planning_template": template,
            "previous_capture": previous_capture,
            "repair_epoch": 1,
            "source_state": [previous_capture[field] for field in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )

    assert result["repair_epoch"]["changed_paths"] == ["scratch.py"]
    assert result["newly_touched_paths"] == []
    assert not any(node["mode"] == "independent-review" for node in result["new_plan"]["actual_worker_nodes"])
    invalidated = {record["node_id"] for record in result["invalidated_nodes"]}
    assert {node.node_id for node in plan.actual_worker_nodes if "scratch.py" in node.coverage} <= invalidated
    assert not {node.node_id for node in plan.actual_worker_nodes if node.mode == "audit" and node.coverage == ("state.rs",)} & invalidated


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("missing-previous", "previous_capture"),
        ("missing-path-identities", "repository_path_fingerprints"),
        ("undeclared-change", "immediately prior capture delta"),
        ("git-index-change", "mutated the Git index"),
        ("different-boundary", "cannot change capture boundaries"),
    ],
)
def test_mutation_rejects_unproven_delta_before_publishing(tmp_path: Path, case: str, message: str) -> None:
    request = _mutation_request(tmp_path)
    if case == "missing-previous":
        request.pop("previous_capture")
    elif case == "missing-path-identities":
        request["previous_capture"].pop("repository_path_fingerprints")
    elif case == "undeclared-change":
        request["changed_paths"] = ["LICENSE"]
    elif case == "git-index-change":
        request["new_capture"]["index_fingerprint"] = "f" * 64
    else:
        request["new_capture"]["requested_paths"] = ["state.rs"]

    with pytest.raises((ValueError, TypeError), match=message):
        advance_after_mutation(request)
    assert not Path(request["artifact_store"]).exists()


def test_compile_review_enforces_validator_owned_command_policy() -> None:
    dispatch = _dispatch()
    dispatch["command_policy"] = {
        "authorized_duplicate_commands": [],
        "prohibited_commands": ["just check-fast"],
        "validator_owned_commands": ["just check-fast"],
    }
    with pytest.raises(ValueError, match="owned by planned validators"):
        compile_review(
            {
                "dispatch": dispatch,
                "payload": {
                    "command_policy_attested": True,
                    "commands_executed": ["just check-fast"],
                    "files_inspected": ["src/error.rs"],
                    "findings": [],
                    "handoffs": [],
                    "limitations": [],
                    "scope_limitations": [],
                    "nearby_contract_owners": [],
                    "status": "no-findings",
                    "validation_requirements": [],
                },
            }
        )


def test_compile_review_rejects_numeric_command_policy_attestation_without_policy() -> None:
    with pytest.raises(ValueError, match="must attest to the dispatched command policy"):
        compile_review(
            {
                "dispatch": _dispatch(),
                "payload": {
                    "changes": [],
                    "command_policy_attested": 1,
                    "commands_executed": [],
                    "files_inspected": ["src/error.rs"],
                    "findings": [],
                    "handoffs": [],
                    "limitations": [],
                    "scope_limitations": [],
                    "nearby_contract_owners": [],
                    "status": "no-findings",
                    "validation_requirements": [],
                },
            }
        )


def test_compile_review_records_explicitly_authorized_duplicate_validation() -> None:
    dispatch = _dispatch()
    dispatch["command_policy"] = {
        "authorized_duplicate_commands": ["just check-fast"],
        "prohibited_commands": [],
        "validator_owned_commands": ["just check-fast"],
    }
    content, metadata = compile_review(
        {
            "dispatch": dispatch,
            "payload": {
                "changes": [],
                "command_policy_attested": True,
                "commands_executed": ["just check-fast"],
                "files_inspected": ["src/error.rs"],
                "findings": [],
                "handoffs": [],
                "limitations": [],
                "scope_limitations": [],
                "nearby_contract_owners": [],
                "status": "no-findings",
                "validation_requirements": [],
            },
        }
    )

    assert content.startswith(b"# Review Node Result")
    assert metadata["normalized_record"]["commands_executed"] == ["just check-fast"]


@pytest.mark.parametrize(
    ("binding", "unavailable_id"),
    [
        ({"handoff_catalog_ids": ["rust.errors"]}, "rust-error-variants"),
        ({"handoff_destinations": [{"catalog_id": "rust.errors", "skill_id": "rust-error-variants"}]}, "python.style"),
    ],
)
def test_compile_review_rejects_non_catalog_handoff_identity(binding: dict[str, object], unavailable_id: str) -> None:
    dispatch = {**_dispatch(), **binding}
    with pytest.raises(ValueError, match="unknown handoff catalog IDs"):
        compile_review(
            {
                "dispatch": dispatch,
                "payload": {
                    "changes": [],
                    "command_policy_attested": True,
                    "commands_executed": [],
                    "files_inspected": ["src/error.rs"],
                    "findings": [],
                    "handoffs": [
                        {
                            "catalog_id": unavailable_id,
                            "observed_trigger": "destination is absent from the dispatch's catalog",
                            "reason": "exercise the catalog boundary",
                            "scope": ["src/error.rs"],
                        }
                    ],
                    "limitations": [],
                    "scope_limitations": [],
                    "nearby_contract_owners": [],
                    "status": "no-findings",
                    "validation_requirements": [],
                },
            }
        )


@pytest.mark.parametrize("field", ["dependency_policy", "execution_strategy"])
def test_restored_unit_rejects_unrecognized_policy(field: str) -> None:
    plan = _json_plan(_sparse_plan())
    units = cast("list[dict[str, Any]]", plan["coalesced_validation_units"])
    units[0][field] = "unknown"
    with pytest.raises(ValueError, match=r"policy|strategy"):
        _graph_plan(plan)


def test_runtime_cli_writes_verified_review_artifacts(tmp_path: Path) -> None:
    request = tmp_path / "request.json"
    artifact = tmp_path / "review.md"
    metadata = tmp_path / "review.json"
    request.write_text(
        json.dumps(
            {
                "dispatch": _dispatch(),
                "payload": {
                    "changes": [],
                    "command_policy_attested": True,
                    "commands_executed": [],
                    "files_inspected": ["src/error.rs"],
                    "findings": [],
                    "handoffs": [],
                    "limitations": [],
                    "scope_limitations": [],
                    "nearby_contract_owners": [],
                    "status": "no-findings",
                    "validation_requirements": [],
                },
            }
        ),
        encoding="utf-8",
    )

    metadata.write_bytes(b"prior")
    assert main(["compile-review", "--input", str(request), "--artifact", str(artifact), "--metadata", str(metadata)]) == 2
    assert metadata.read_bytes() == b"prior"
    assert not artifact.exists()
    metadata.unlink()
    result = main(["compile-review", "--input", str(request), "--artifact", str(artifact), "--metadata", str(metadata)])

    assert result == 0
    assert artifact.read_bytes().startswith(b"# Review Node Result\n")
    assert json.loads(metadata.read_text(encoding="utf-8"))["evidence"]["evidence_id"] == "review:audit-errors"
    assert main(["compile-review", "--input", str(request), "--artifact", str(artifact), "--metadata", str(metadata)]) == 0

    artifact.write_text("tampered\n", encoding="utf-8")
    assert main(["compile-review", "--input", str(request), "--artifact", str(artifact), "--metadata", str(metadata)]) == 2


def test_compile_validation_builds_verified_artifact_from_execution_payload(tmp_path: Path) -> None:
    unit = {
        "allowed_artifacts": [],
        "artifact_owner": "rust",
        "baseline": True,
        "canonical_recipe": "just check-fast",
        "capture_command": "capture_scope.py --mode branch",
        "captured_paths": ["src/error.rs"],
        "commands": ["just check-fast"],
        "dependency_policy": "stop-on-failure",
        "environment": "clean repository environment",
        "evidence_ids": [],
        "execution_strategy": "sequential",
        "features": [],
        "independence_basis": "none",
        "meaningful_skips": [],
        "mutation_lock": "repository read-only",
        "node_id": "validation-rust",
        "planning_blocker": None,
        "platform": "current host",
        "request": "validate typed error changes",
        "requested_scope": "branch",
        "required": True,
        "requirement_ids": ["rust-tests"],
        "requirement_plans": [
            [
                "rust-tests",
                "justfile check-fast",
                "typed error behavior requires focused tests",
                "non-mutating under validation-only",
                "focused tests pass",
                "300s",
                None,
            ]
        ],
        "source_state": ["scope", "worktree", "repository"],
        "toolchain": "repository toolchain",
        "working_directories": [str(SKILL_ROOT.parents[2])],
    }
    content, metadata = _compile_timed_fixture(
        {
            "dispatch": {
                "after_state": ["scope", "worktree", "repository"],
                "artifact_id": "artifact://validation-rust",
                "before_state": ["scope", "worktree", "repository"],
                "evidence_id": "validation:rust",
                "execution_location": "worker",
                "execution_profile": "grouped",
                "fresh_context": True,
                "reference_paths": [str(VALIDATOR_CONTRACT)],
                "skill_path": str(VALIDATOR_SKILL),
                "state_verification_command": "capture_scope.py --mode branch",
                "validation_unit": unit,
                "worker_created": True,
            },
            "payload": {
                "schema_version": 4,
                "artifacts": [],
                "executions": [
                    {
                        "artifact_paths": [],
                        "command": "just check-fast",
                        "elapsed": "3s",
                        "evidence": "command exited successfully",
                        "executor": "worker validation-rust",
                        "exit_code": 0,
                        "result": "passed",
                        "working_directory": str(SKILL_ROOT.parents[2]),
                    }
                ],
                "limitations": [],
                "status": "passed",
            },
        },
        store=tmp_path,
    )

    assert content.startswith(b"# Validation Result\n")
    assert b"Canonical worker payload" in content
    assert metadata["evidence"]["status"] == "passed"


def test_validation_workspace_audit_rejects_successful_run_with_unexpected_outputs() -> None:
    unit = ValidationUnit(
        node_id="validation-package",
        requirement_ids=("python-package",),
        source_state=("scope", "worktree", "repository"),
        commands=("uv build",),
        working_directories=(str(SKILL_ROOT.parents[2]),),
        environment="locked",
        toolchain="Python",
        features=("wheel",),
        platform="current",
        artifact_owner="python-dist",
        mutation_lock="isolated-output",
        request="build package",
        requested_scope="branch",
        capture_command="capture_scope.py --mode branch",
        captured_paths=("pyproject.toml",),
        requirement_plans=(("python-package", "graph", "package changed", "isolated", "wheel built", "30s", None),),
        dependency_policy="stop-on-failure",
        meaningful_skips=(),
        execution_strategy="sequential",
        independence_basis="none",
        planning_blocker=None,
        allowed_artifacts=(
            ValidationArtifact(path="dist", kind="build", repository_status="ignored", status_source="repository-rule", status_rule=".gitignore:1:dist/"),
        ),
        canonical_recipe="uv build",
        evidence_ids=(),
        required=True,
        baseline=False,
        expected_workspace_effects=("dist",),
    )
    digest = "sha256:" + "a" * 64
    dispatch = {
        "repository_root": str(SKILL_ROOT.parents[2]),
        "workspace_after": [
            {"digest": digest, "path": "dist/package.whl", "snapshot_mode": "content-sha256-v1", "status": "ignored"},
            {"digest": digest, "path": "src/generated.c", "snapshot_mode": "content-sha256-v1", "status": "tracked"},
        ],
        "workspace_before": [],
    }

    with pytest.raises(ValueError, match="unexpected workspace paths"):
        _validation_workspace_audit(dispatch, unit)

    dispatch["workspace_after"] = [{"digest": digest, "path": "dist/package.whl", "snapshot_mode": "content-sha256-v1", "status": "ignored"}]
    audit = _validation_workspace_audit(dispatch, unit)
    assert audit["changed_paths"] == ["dist/package.whl"]
    replacement = {"digest": "sha256:" + "b" * 64, "path": "dist/package.whl", "snapshot_mode": "content-sha256-v1", "status": "ignored"}
    changed = _validation_workspace_audit({**dispatch, "workspace_after": [replacement]}, unit)
    assert changed["after_records_digest"] != audit["after_records_digest"]

    dispatch["workspace_after"] = [{"digest": digest, "exists": False, "path": "dist/package.whl", "snapshot_mode": "content-sha256-v1", "status": "ignored"}]
    with pytest.raises(ValueError, match="inconsistent existence and snapshot identity"):
        _validation_workspace_audit(dispatch, unit)


def test_git_path_status_accepts_only_tracked_gitignore_rules(tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git is not None
    repository = tmp_path / "repository"
    repository.mkdir()
    _run_test_git(git, "init", str(repository))
    (repository / ".gitignore").write_text("generated/\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "add", ".gitignore")
    (repository / ".git" / "info" / "exclude").write_text("local-output/\n", encoding="utf-8")
    global_excludes = tmp_path / "global-excludes"
    global_excludes.write_text("global-output/\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "config", "core.excludesFile", str(global_excludes))

    assert _git_path_status(repository, repository / "generated" / "result.json") == "ignored"
    assert _git_path_status(repository, repository / "local-output" / "result.json") == "untracked"
    assert _git_path_status(repository, repository / "global-output" / "result.json") == "untracked"
    assert _git_path_status(repository, repository / "ordinary-output" / "result.json") == "untracked"


def test_runtime_snapshots_preserve_validation_artifact_digest_mode(tmp_path: Path) -> None:
    """Create an output between workspace observations and check that the evidence identifies how its directory digest was computed."""
    repository_root = tmp_path / "repository"
    isolation_root = tmp_path / "isolation"
    artifact_path = isolation_root / "target"
    nested_artifact_path = artifact_path / "debug" / "deps" / "result.json"
    repository_root.mkdir()
    (isolation_root / "work").mkdir(parents=True)
    unit = ValidationUnit(
        node_id="validation-runtime-artifact",
        requirement_ids=("runtime-artifact",),
        source_state=("scope", "worktree", "repository"),
        commands=("build",),
        working_directories=(str(isolation_root / "work"),),
        environment="locked",
        toolchain="test",
        features=(),
        platform="current",
        artifact_owner="validator",
        mutation_lock="isolated-output",
        request="produce one result",
        requested_scope="branch",
        capture_command="capture_scope.py --mode branch",
        captured_paths=("src/lib.rs",),
        requirement_plans=(("runtime-artifact", "graph", "build changed", "isolated", "result exists", "30s", None),),
        dependency_policy="stop-on-failure",
        meaningful_skips=(),
        execution_strategy="sequential",
        independence_basis="none",
        planning_blocker=None,
        allowed_artifacts=(
            ValidationArtifact(path=str(artifact_path), kind="report", repository_status="outside-repository", status_source="isolated-output-directory"),
        ),
        canonical_recipe="build",
        evidence_ids=(),
        required=True,
        baseline=False,
        expected_workspace_effects=(str(artifact_path),),
        requires_isolation=True,
        isolation_root=str(isolation_root),
    )
    dispatch = {
        "after_state": ["scope", "worktree", "repository"],
        "artifact_id": "artifact://validation-runtime-artifact",
        "before_state": ["scope", "worktree", "repository"],
        "evidence_id": "validation:runtime-artifact",
        "execution_location": "worker",
        "execution_profile": "grouped",
        "fresh_context": True,
        "reference_paths": [str(VALIDATOR_CONTRACT)],
        "repository_root": str(repository_root),
        "skill_path": str(VALIDATOR_SKILL),
        "state_verification_command": "capture_scope.py --mode branch",
        "validation_unit": json.loads(json.dumps(asdict(unit))),
        "worker_created": True,
    }
    before = capture_workspace_snapshot(dispatch)
    nested_artifact_path.parent.mkdir(parents=True)
    nested_artifact_path.write_text('{"passed":true}\n', encoding="utf-8")
    after = capture_workspace_snapshot(dispatch)
    dispatch["workspace_before"] = before["records"]
    dispatch["workspace_after"] = after["records"]
    payload = {
        "schema_version": 4,
        "executions": [
            {
                "artifact_paths": [str(artifact_path)],
                "command": "build",
                "elapsed": "1s",
                "evidence": "result created",
                "executor": "worker validation-runtime-artifact",
                "exit_code": 0,
                "result": "passed",
                "working_directory": str(isolation_root / "work"),
            }
        ],
        "limitations": [],
        "status": "passed",
    }

    _content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload}, store=tmp_path)

    assert before["records"][0]["exists"] is False
    assert after["records"][0]["exists"] is True
    assert metadata["normalized_record"]["artifacts"][0]["artifact_digest"] == after["records"][0]["digest"]
    assert metadata["normalized_record"]["artifacts"][0]["artifact_digest_mode"] == "bounded-directory-metadata-v3"
    assert metadata["workspace_audit"]["snapshot_modes"] == {str(artifact_path): "bounded-directory-metadata-v3"}


def test_runtime_snapshot_bounds_known_build_trees_without_reading_file_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    build_root = tmp_path / "isolated" / "target"
    payload_path = build_root / "debug" / "deps" / "large-artifact"
    repository_root.mkdir()
    payload_path.parent.mkdir(parents=True)
    payload_path.write_bytes(b"artifact bytes must not be read")
    plan = _sparse_plan()
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(), expected_workspace_effects=(str(build_root),))
    original_open = Path.open

    def guarded_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        """Permit metadata inspection but detect an attempted read of the build payload."""
        if "r" in mode and path == payload_path:
            msg = "bounded workspace snapshots must not hash cache/build file contents"
            raise AssertionError(msg)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    snapshot = capture_workspace_snapshot({"repository_root": str(repository_root), "validation_unit": json.loads(json.dumps(asdict(unit)))})

    assert snapshot["records"] == [
        {
            "digest": snapshot["records"][0]["digest"],
            "exists": True,
            "path": str(build_root),
            "snapshot_mode": "bounded-directory-metadata-v3",
            "status": "outside-repository",
        }
    ]


def test_bounded_workspace_snapshot_selects_entries_deterministically_before_truncation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    build_root = tmp_path / "target"
    repository_root.mkdir()
    build_root.mkdir()
    for ordinal in range(300):
        (build_root / f"artifact-{ordinal:03d}").write_text(str(ordinal), encoding="utf-8")
    plan = _sparse_plan()
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(), expected_workspace_effects=(str(build_root),))
    dispatch = {"repository_root": str(repository_root), "validation_unit": json.loads(json.dumps(asdict(unit)))}
    real_scandir = os.scandir
    with real_scandir(build_root) as stream:
        entries = list(stream)

    class OrderedScandir:
        def __init__(self, ordered_entries: list[os.DirEntry[str]]) -> None:
            self.ordered_entries = ordered_entries

        def __enter__(self) -> object:
            return iter(self.ordered_entries)

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(os, "scandir", lambda _path: OrderedScandir(entries))
    forward = capture_workspace_snapshot(dispatch)
    monkeypatch.setattr(os, "scandir", lambda _path: OrderedScandir(list(reversed(entries))))
    reverse = capture_workspace_snapshot(dispatch)

    assert forward["records"][0]["digest"] == reverse["records"][0]["digest"]


@pytest.mark.parametrize("change", ["name", "metadata"])
def test_bounded_workspace_snapshot_hashes_changes_outside_diagnostic_sample(tmp_path: Path, change: str) -> None:
    repository_root = tmp_path / "repository"
    build_root = tmp_path / "target"
    repository_root.mkdir()
    build_root.mkdir()
    for ordinal in range(300):
        (build_root / f"artifact-{ordinal:03d}").write_text(str(ordinal), encoding="utf-8")
    fixed_timestamp_ns = 1_700_000_000_000_000_000
    os.utime(build_root, ns=(fixed_timestamp_ns, fixed_timestamp_ns))
    plan = _sparse_plan()
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(), expected_workspace_effects=(str(build_root),))
    dispatch = {"repository_root": str(repository_root), "validation_unit": json.loads(json.dumps(asdict(unit)))}
    before = capture_workspace_snapshot(dispatch)

    path = build_root / "artifact-299"
    if change == "name":
        path.rename(build_root / "artifact-399")
    else:
        path.write_text("changed outside the diagnostic sample", encoding="utf-8")
    os.utime(build_root, ns=(fixed_timestamp_ns, fixed_timestamp_ns))
    after = capture_workspace_snapshot(dispatch)

    assert before["records"][0]["digest"] != after["records"][0]["digest"]


def test_recursive_workspace_snapshot_bounds_nested_build_trees_without_reading_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    workspace_root = tmp_path / "artifacts"
    bounded_root = workspace_root / "target"
    bounded_payload = bounded_root / "large-artifact"
    ordinary_payload = workspace_root / "ordinary.txt"
    repository_root.mkdir()
    bounded_root.mkdir(parents=True)
    bounded_payload.write_bytes(b"bounded bytes must not be read")
    ordinary_payload.write_bytes(b"ordinary bytes remain content hashed")
    plan = _sparse_plan()
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(), expected_workspace_effects=(str(workspace_root),))
    dispatch = {"repository_root": str(repository_root), "validation_unit": json.loads(json.dumps(asdict(unit)))}
    original_open = Path.open
    read_paths: list[Path] = []

    def guarded_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        """Record file reads and fail on any payload below the bounded workspace root."""
        if "r" in mode:
            read_paths.append(path)
            if path.is_relative_to(bounded_root):
                msg = "recursive workspace snapshots must not hash nested cache/build file contents"
                raise AssertionError(msg)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    before = capture_workspace_snapshot(dispatch)
    bounded_payload.write_bytes(b"changed bounded metadata")
    after_bounded_change = capture_workspace_snapshot(dispatch)
    ordinary_payload.write_bytes(b"changed ordinary content")
    after_ordinary_change = capture_workspace_snapshot(dispatch)

    assert before["records"][0]["snapshot_mode"] == "recursive-content-sha256-v2"
    assert ordinary_payload in read_paths
    assert bounded_payload not in read_paths
    assert before["records"][0]["digest"] != after_bounded_change["records"][0]["digest"]
    assert after_bounded_change["records"][0]["digest"] != after_ordinary_change["records"][0]["digest"]


@pytest.mark.parametrize(("entry_kind", "content_change_detected"), [("file", True), ("directory-symlink", False)])
def test_recursive_workspace_digest_preserves_non_directory_bounded_names(tmp_path: Path, entry_kind: str, content_change_detected: bool) -> None:
    workspace_root = tmp_path / "artifacts"
    workspace_root.mkdir()
    entry = workspace_root / "target"
    if entry_kind == "file":
        entry.write_bytes(b"initial")
        changed_path = entry
    else:
        external_root = tmp_path / "external"
        external_root.mkdir()
        changed_path = external_root / "payload"
        changed_path.write_bytes(b"initial")
        entry.symlink_to(external_root, target_is_directory=True)
    exists, before, before_mode = _workspace_content_digest(workspace_root)

    changed_path.write_bytes(b"changed")
    _exists, after, after_mode = _workspace_content_digest(workspace_root)

    assert exists
    assert before_mode == after_mode == "recursive-content-sha256-v2"
    assert (before != after) is content_change_detected


def test_isolated_validation_workspace_audit_binds_artifacts_and_changes_to_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "repository"
    isolation_root = tmp_path / "isolation"
    unrelated_root = tmp_path / "unrelated"
    artifact_root = isolation_root / "artifacts"
    digest = "sha256:" + "a" * 64
    unit = ValidationUnit(
        node_id="validation-isolated",
        requirement_ids=("isolated",),
        source_state=("scope", "worktree", "repository"),
        commands=("build",),
        working_directories=(str(isolation_root / "work"),),
        environment="locked",
        toolchain="Python",
        features=(),
        platform="current",
        artifact_owner="isolated",
        mutation_lock="isolated-output",
        request="build outside the repository",
        requested_scope="branch",
        capture_command="capture_scope.py --mode branch",
        captured_paths=("pyproject.toml",),
        requirement_plans=(("isolated", "graph", "package changed", "isolated", "artifact built", "30s", None),),
        dependency_policy="stop-on-failure",
        meaningful_skips=(),
        execution_strategy="sequential",
        independence_basis="none",
        planning_blocker=None,
        allowed_artifacts=(
            ValidationArtifact(path=str(artifact_root), kind="build", repository_status="outside-repository", status_source="isolated-output-directory"),
        ),
        canonical_recipe="build",
        evidence_ids=(),
        required=True,
        baseline=False,
        requires_isolation=True,
        isolation_root=str(isolation_root),
    )
    artifact_path = artifact_root / "package.whl"
    dispatch = {
        "repository_root": str(repository_root),
        "workspace_after": [{"digest": digest, "path": str(artifact_path), "snapshot_mode": "content-sha256-v1", "status": "outside-repository"}],
        "workspace_before": [],
    }

    assert _validation_workspace_audit(dispatch, unit)["changed_paths"] == [str(artifact_path)]

    unrelated_artifact = replace(unit.allowed_artifacts[0], path=str(unrelated_root / "artifacts"))
    with pytest.raises(ValueError, match="artifacts must be under the dispatched isolation root"):
        _validation_workspace_audit({**dispatch, "workspace_after": []}, replace(unit, allowed_artifacts=(unrelated_artifact,)))

    unrelated_path = unrelated_root / "package.whl"
    with pytest.raises(ValueError, match="changed workspace paths must be under the dispatched isolation root"):
        _validation_workspace_audit(
            {
                **dispatch,
                "workspace_after": [{"digest": digest, "path": str(unrelated_path), "snapshot_mode": "content-sha256-v1", "status": "outside-repository"}],
            },
            replace(unit, allowed_artifacts=(), expected_workspace_effects=(str(unrelated_path),)),
        )


def test_plan_from_document_accepts_sparse_routing_and_derives_synthesis() -> None:
    plan = _sparse_plan()

    assert plan.routing_catalog_closed
    assert "rust.invariants" in plan.selected_review_requirements
    assert {"rust-synthesis", "repository-synthesis"} <= set(plan.synthesis_nodes)
    decisions = {decision.catalog_id: decision for decision in plan.routing_decisions}
    assert decisions["rust.invariants"].disposition == "selected"
    assert decisions["rust.errors"].disposition == "not-applicable"
    validator = next(node for node in plan.actual_worker_nodes if node.skill_id == "review-validator")
    assert tuple(path for path, _digest in validator.reference_digests) == (str(VALIDATOR_CONTRACT),)


def test_synthesis_bundle_is_order_independent_and_hashed(tmp_path: Path) -> None:
    _plan, sources = _compile_materialized_evidence(tmp_path)
    first = build_synthesis_bundle({"source_state": ["scope", "worktree", "repository"], "sources": sources})
    second = build_synthesis_bundle({"source_state": ["scope", "worktree", "repository"], "sources": list(reversed(sources))})

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first["bundle_digest"].startswith("sha256:")
    expected_ids = sorted(json.loads(Path(source["metadata_path"]).read_text(encoding="utf-8"))["evidence"]["evidence_id"] for source in sources)
    assert [record["evidence_id"] for record in first["records"]] == expected_ids


def test_synthesis_bundle_rejects_caller_authored_records() -> None:
    with pytest.raises(ValueError, match="requires compiler evidence sources"):
        build_synthesis_bundle({"records": [{"evidence_id": "review:untrusted"}], "source_state": ["scope", "worktree", "repository"]})


@pytest.mark.parametrize("document", [[], None, True, 123, "catalog"])
def test_catalog_rejects_non_object_root(document: object, tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="routing catalog must be an object"):
        load_routing_catalog(path, skill_roots=(SKILL_ROOT,))


@pytest.mark.parametrize("patterns", ["**/*.lock", [""], [None], [123], {}])
@pytest.mark.parametrize("field", ["path_patterns", "excluded_path_patterns", "path_groups", "excluded_path_groups"])
def test_catalog_rejects_malformed_projection_patterns(patterns: object, field: str, tmp_path: Path) -> None:
    document = json.loads(ROUTING_CATALOG.read_text(encoding="utf-8"))
    document["entries"][0][field] = patterns
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        load_routing_catalog(path, skill_roots=(SKILL_ROOT,))


def test_catalog_cannot_silently_drop_a_missing_path_group(tmp_path: Path) -> None:
    document = json.loads(ROUTING_CATALOG.read_text(encoding="utf-8"))
    document["entries"][0]["path_groups"] = ["missing"]
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown or empty routing path group: missing"):
        load_routing_catalog(path, skill_roots=(SKILL_ROOT,))


@pytest.mark.parametrize("source", ["REFERENCES.md", "BIBLIOGRAPHY.md", "docs/CITATIONS.md", "paper/sources.bib"])
def test_baseline_plan_assigns_bibliography_to_citation_audit(source: str) -> None:
    document = _sparse_plan_document()
    document["captured_paths"] = [source]
    document["consulted_routers"] = ["review-graph", "docs-review-orchestrator"]
    document["routing_overrides"] = _assessed_fixture_candidates(
        [source],
        ["review-graph", "docs-review-orchestrator"],
        {"docs.citations": "Bibliography identities and attribution changed", "docs.repository": "Bibliography navigation changed"},
    )
    requirement = cast("dict[str, Any]", document["validation_requirements"][0])
    requirement["captured_paths"] = [source]

    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))

    citation_decision = next(decision for decision in plan.routing_decisions if decision.catalog_id == "docs.citations")
    citation_node_id = dict(plan.requirement_to_node)["docs.citations"]
    citation_node = next(node for node in plan.actual_worker_nodes if node.node_id == citation_node_id)
    assert citation_decision.disposition == "selected"
    assert citation_decision.review_surface == (source,)
    assert source in citation_node.coverage


def test_readme_citation_claim_can_semantically_route_to_citation_audit() -> None:
    document = _sparse_plan_document()
    document["captured_paths"] = ["README.md"]
    document["consulted_routers"] = ["review-graph", "docs-review-orchestrator"]
    document["routing_overrides"] = _assessed_fixture_candidates(
        ["README.md"],
        ["review-graph", "docs-review-orchestrator"],
        {"docs.citations": "README.md contains public DOI and citation guidance", "docs.repository": "README release navigation changed"},
    )
    requirement = cast("dict[str, Any]", document["validation_requirements"][0])
    requirement["captured_paths"] = ["README.md"]

    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    citation_entry = next(entry for entry in catalog if entry.catalog_id == "docs.citations")
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))

    assert any("README citation" in trigger for trigger in citation_entry.semantic_triggers)
    citation_decision = next(decision for decision in plan.routing_decisions if decision.catalog_id == "docs.citations")
    assert citation_decision.disposition == "selected"
    assert citation_decision.review_surface == ("README.md",)


@pytest.mark.parametrize("mode", ["branch", "staged", "worktree", "baseline"])
def test_readme_citations_remain_owned_with_semantic_decisions_in_each_capture_scope(tmp_path: Path, mode: str) -> None:
    git = shutil.which("git")
    assert git is not None
    repository = tmp_path / "repository"
    repository.mkdir()
    _run_test_git(git, "init", str(repository))
    _run_test_git(git, "-C", str(repository), "config", "user.email", "review@example.com")
    _run_test_git(git, "-C", str(repository), "config", "user.name", "Review Test")
    (repository / "docs").mkdir()
    (repository / "README.md").write_text("Project concept DOI and citation guidance.\n", encoding="utf-8")
    (repository / "docs/RELEASING.md").write_text("Release instructions.\n", encoding="utf-8")
    (repository / "CITATION.cff").write_text("# Unchanged project citation metadata.\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "add", ".")
    _run_test_git(git, "-C", str(repository), "commit", "-m", "initial")
    (repository / "README.md").write_text("Release updater preserves the concept DOI and citation guidance.\n", encoding="utf-8")
    (repository / "docs/RELEASING.md").write_text("Updated release instructions.\n", encoding="utf-8")
    if mode == "staged":
        _run_test_git(git, "-C", str(repository), "add", "README.md", "docs/RELEASING.md")
    capture = _scope_data(git, repository, mode, "HEAD" if mode == "branch" else None, ())
    template = _sparse_plan_document()
    template.pop("scope_mode")
    template.update({"consulted_routers": ["review-graph", "docs-review-orchestrator"], "routing_overrides": [], "concrete_change_target": mode != "baseline"})
    if mode != "baseline":
        template["change_target"] = "git diff " + ("--cached " if mode == "staged" else "") + "HEAD -- README.md docs/RELEASING.md"
    template["routing_overrides"] = _assessed_fixture_candidates(
        cast("list[str]", capture["captured_scope_paths"]),
        ["review-graph", "docs-review-orchestrator"],
        {"docs.citations": "Changed release documentation preserves concept DOI and citation guidance", "docs.repository": "Release instructions changed"},
    )
    template["validation_requirements"][0].update(
        {"baseline": True, "requested_scope": mode, "commands": ["just ci"], "canonical_recipe": "just ci", "working_directories": [str(repository)]}
    )
    capture_path, template_path, output_path = (tmp_path / name for name in ("capture.json", "template.json", "bootstrap.json"))
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    template_path.write_text(json.dumps(template), encoding="utf-8")

    assert bootstrap_main(["--capture", str(capture_path), "--input", str(template_path), "--output", str(output_path)]) == 0

    bundle = json.loads(output_path.read_text(encoding="utf-8"))
    unit = bundle["plan"]["coalesced_validation_units"][0]
    assert unit["baseline"] is True
    assert unit["commands"] == ["just ci"]
    assert bundle["planning_input"]["validation_requirements"][0]["requested_scope"] == mode
    expected_paths = ["README.md", "docs/RELEASING.md"]
    if mode == "baseline":
        expected_paths.insert(0, "CITATION.cff")
    assert capture["captured_scope_paths"] == expected_paths
    projection = build_routing_projection_document(bundle["planning_input"], catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    assert next(entry for entry in projection["entries"] if entry["catalog_id"] == "docs.citations")["matched_paths"] == expected_paths
    dispatches = materialize_dispatches(bundle["materialization_input"])
    citation = next(entry for entry in dispatches["dispatches"] if "docs.citations" in entry["dispatch"]["requirement_ids"])
    assert citation["dispatch"]["owned_paths"] == expected_paths


def test_missing_baseline_validator_explains_the_field_without_changing_review_scope(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture = _captured_rust_repository(tmp_path, branch=True)
    template = _sparse_plan_document()
    template.update(scope_mode="branch", concrete_change_target=True, change_target=f"git diff {capture['base_ref']}...HEAD -- {STATE_FIXTURE}")
    template["validation_requirements"][0].update(baseline=False, requested_scope="branch", working_directories=[capture["repository_root"]])
    capture_path, template_path, output_path = (tmp_path / name for name in ("capture.json", "template.json", "bootstrap.json"))
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    template_path.write_text(json.dumps(template), encoding="utf-8")

    assert bootstrap_main(["--capture", str(capture_path), "--input", str(template_path), "--output", str(output_path)]) == 2

    diagnostic = capsys.readouterr()
    assert diagnostic.out == ""
    assert "validation_requirements[i].baseline=true" in diagnostic.err
    assert "keep requested_scope=branch" in diagnostic.err
    assert not output_path.exists()


def test_mixed_lockfile_fixture_preserves_explicit_semantic_choices_and_coalesces_aliases() -> None:
    fixture = Path(__file__).with_name("fixtures") / "sparse_mixed_lockfiles.json"
    document = json.loads(fixture.read_text(encoding="utf-8"))
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    projection = build_routing_projection_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))

    matched_leaf_ids = {entry["catalog_id"] for entry in projection["entries"] if entry["target_kind"] == "leaf" and entry["matched_paths"]}
    selected_ids = {decision.catalog_id for decision in plan.routing_decisions if decision.disposition == "selected"}
    assert matched_leaf_ids <= selected_ids
    assert {"rust.cargo", "python.build", "docs.repository", "docs.rust-api", "rust.api-docs"} <= selected_ids
    requirement_nodes = dict(plan.requirement_to_node)
    assert requirement_nodes["rust.api-docs"] == requirement_nodes["docs.rust-api"]
    alias_node = requirement_nodes["rust.api-docs"]
    assert alias_node in next(node for node in plan.actual_worker_nodes if node.node_id == "rust-synthesis").predecessors
    assert alias_node in next(node for node in plan.actual_worker_nodes if node.node_id == "repository-synthesis").predecessors


def test_validation_coalescing_ignores_narrative_differences_without_losing_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    document = _sparse_plan_document()
    requirements = cast("list[dict[str, Any]]", document["validation_requirements"])
    second = deepcopy(requirements[0])
    second.update(
        {
            "meaningful_skips": ["network-only integration check"],
            "request": "validate the same command for a second routed requirement",
            "requirement_id": "routed-validation",
            "selection_reason": "routed specialist requires the repository baseline",
        }
    )
    requirements.append(second)

    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))

    assert len(plan.coalesced_validation_units) == 1
    unit = plan.coalesced_validation_units[0]
    assert unit.requirement_ids == ("baseline-validation", "routed-validation")
    digests: list[str] = []

    def observe_digest(candidate: ValidationUnit) -> str:
        digests.append(candidate.node_id)
        return _planned_validation_digest(candidate)

    monkeypatch.setattr(runtime, "_planned_validation_digest", observe_digest)
    _validation_reconciliation(plan, [])
    assert digests == [unit.node_id]
    assert unit.meaningful_skips == ("network-only integration check",)
    assert unit.requirement_requests == (
        ("baseline-validation", "validate compact routing fixture"),
        ("routed-validation", "validate the same command for a second routed requirement"),
    )


def _assert_planned_validation_policy(audit_dispatch: dict[str, Any], validation_dispatch: dict[str, Any]) -> None:
    """Check that the worker schema requires command attestation and identifies the planned validation."""
    assert "command_policy_attested" in audit_dispatch["payload_schema"]["required_fields"]
    assert audit_dispatch["command_policy"]["validator_owned_commands"] == ["true"]
    planned_validation = audit_dispatch["command_policy"]["planned_validation_units"]
    assert len(planned_validation) == 1
    assert planned_validation[0]["requirement_ids"] == ["baseline-validation"]
    assert planned_validation[0]["validation_unit_id"] == validation_dispatch["validation_unit"]["node_id"]
    identity_ref = planned_validation[0]["execution_identity_reference"]
    identity_bytes = Path(identity_ref["path"]).read_bytes()
    assert identity_ref["digest"] == fixture_digest(identity_bytes)
    identity = json.loads(identity_bytes)
    assert identity["working_directories"] == validation_dispatch["validation_unit"]["working_directories"]
    assert planned_validation[0]["execution_summary"]["working_directories"] == identity["working_directories"]
    assert planned_validation[0]["planned_validation_digest"].startswith("sha256:")
    validation_requirement_shape = audit_dispatch["payload_schema"]["required_shape"]["validation_requirements"][0]
    assert {tuple(sorted(shape)) for shape in validation_requirement_shape["oneOf"]} == {
        ("commands", "dependency_policy", "environment", "expected_evidence", "owner", "reason", "requirement_id", "working_directory"),
        ("dependency_policy", "doi_check", "environment", "expected_evidence", "owner", "reason", "requirement_id", "working_directory"),
        ("expected_evidence", "owner", "planned_validation_digest", "reason", "requirement_id"),
    }


def _assert_materialized_worker_persistence(entry: dict[str, Any]) -> None:
    """Verify the persisted worker paths and the publication command exposed in its prompt."""
    worker_input = Path(entry["worker_input_path"])
    assert worker_input.is_absolute()
    assert json.loads(worker_input.read_text(encoding="utf-8")) == entry
    assert worker_input.stat().st_mode & 0o777 == 0o444
    persistence = entry["dispatch"]["worker_payload_persistence"]
    command = persistence["command"]
    assert Path(command[0]).is_absolute()
    assert Path(command[0]).is_file()
    assert command[1] == str(Path(runtime.__file__).resolve())
    assert command[2:] == ["persist-worker-payload", "--input", entry["worker_payload_contract_path"], "--payload-stdin"]
    assert persistence["input_mode"] == "stdin"
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
    assert persistence["review_command"] == [command[0], command[1], "review-worker-payload-write", "--input", entry["worker_payload_contract_path"]]
    assert persistence["publish_command"] == [command[0], command[1], "publish-worker-payload", "--input", entry["worker_payload_contract_path"]]
    view = json.loads(Path(entry["worker_execution_path"]).read_bytes())
    assert view["review_command"] == persistence["review_command"]
    assert "worker_payload_persistence.review_command" in entry["worker_prompt"]
    assert "worker_payload_persistence.publish_command" in entry["worker_prompt"]


def test_dispatch_materialization_and_ready_nodes_are_plan_derived(tmp_path: Path) -> None:
    plan = _sparse_plan()
    result = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )

    assert len(result["dispatches"]) == plan.complete_node_count
    by_id = {entry["node_id"]: entry for entry in result["dispatches"]}
    synthesis = by_id["repository-synthesis"]["dispatch"]
    expected_predecessors = [
        ("validation:" if predecessor.startswith("validation-") else "review:") + predecessor
        for predecessor in next(node for node in plan.actual_worker_nodes if node.node_id == "repository-synthesis").predecessors
    ]
    assert synthesis["predecessor_evidence_ids"] == expected_predecessors
    _assert_compact_dispatches(result["dispatches"])
    assert by_id[next(node.node_id for node in plan.actual_worker_nodes if node.mode == "validation")]["result_contract"] == "compact-validation"
    assert {entry["compiler_operation"] for entry in result["dispatches"]} == {"compile-review", "compile-validation"}
    assert {entry["journal_operation"] for entry in result["dispatches"]} == {"journal-append"}
    audit_dispatch = next(entry["dispatch"] for entry in result["dispatches"] if entry["result_contract"] == "compact-review")
    validation_dispatch = next(entry["dispatch"] for entry in result["dispatches"] if entry["result_contract"] == "compact-validation")
    assert audit_dispatch["payload_schema"]["id"].endswith("review-payload.schema.json")
    assert validation_dispatch["payload_schema"]["id"].endswith("validation-payload.schema.json")
    assert validation_dispatch["payload_schema"]["version"] == 4
    _assert_planned_validation_policy(audit_dispatch, validation_dispatch)
    assert str(SKILL_ROOT.parents[2] / "AGENTS.md") in audit_dispatch["instruction_paths"]
    assert all(entry["worker_prompt"] for entry in result["dispatches"])
    assert all("worker_payload_persistence.publish_command" in entry["worker_prompt"] for entry in result["dispatches"])
    assert all(Path(entry["worker_payload_contract_path"]).is_file() for entry in result["dispatches"])
    for entry in result["dispatches"]:
        _assert_materialized_worker_persistence(entry)

    lifecycle_document = {
        "current_source_state": ["scope", "worktree", "repository"],
        "plan": _json_plan(plan),
        "source_state": ["scope", "worktree", "repository"],
    }
    _prepare_all_fixture_timing(result)
    initial = next_ready_nodes(lifecycle_document, journal_events=(), dispatch_set=result)
    assert set(initial["ready_node_ids"]) == {node.node_id for node in plan.actual_worker_nodes if not node.predecessors}
    assert {entry["node_id"] for entry in initial["ready_dispatches"]} == set(initial["ready_node_ids"])
    assert all(json.loads(Path(entry["worker_input_path"]).read_text(encoding="utf-8")) == entry for entry in initial["ready_dispatches"])
    stale = dict(lifecycle_document)
    stale["current_source_state"] = ["scope", "worktree", "changed-repository"]
    with pytest.raises(ValueError, match="current recapture differs"):
        next_ready_nodes(stale, journal_events=(), dispatch_set=result)

    journal = tmp_path / "execution.jsonl"
    started = initial["ready_node_ids"][0]
    append_journal_event(journal, lifecycle_document, JournalEventRequest(started, "in-flight"))
    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    after_start = next_ready_nodes(lifecycle_document, journal_events=events, dispatch_set=result)
    assert started not in after_start["ready_node_ids"]
    assert after_start["lifecycle"]["in_flight_node_ids"] == [started]


def test_worker_publishes_payload_from_only_runtime_emitted_input(tmp_path: Path) -> None:
    document, dispatches = _worker_input_fixture(tmp_path)
    ready = next_ready_nodes({**document, "current_source_state": document["source_state"]}, journal_events=(), dispatch_set=dispatches)
    entry = next(item for item in ready["ready_dispatches"] if item["dispatch"].get("mode") == "audit")
    worker_directory = tmp_path / "empty-worker-directory"
    worker_directory.mkdir()
    worker = str(Path(__file__).with_name("publication_fixture.py"))
    result = subprocess.run(  # noqa: S603 - isolated protocol fixture, no review/validation commands executed.
        [sys.executable, "-I", worker, entry["worker_input_path"]], cwd=worker_directory, capture_output=True, text=True, timeout=30, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.encode() == Path(entry["worker_payload_path"]).read_bytes()
    payload = json.loads(result.stdout)
    assert payload["files_inspected"] == entry["dispatch"]["owned_paths"]
    assert payload["status"] == "no-findings"
    assert not list(Path(entry["worker_payload_path"]).parent.glob("*.candidate.*"))
    assert not list(worker_directory.iterdir())


def test_compile_node_destination_error_cannot_publish_evidence_or_acceptance(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    _publish_worker_bytes(entry, json.dumps(_compact_audit_payload(entry)).encode())
    lifecycle_path, dispatch_path, capture_path = _compile_cli_paths(tmp_path, document, dispatches)
    journal = tmp_path / "execution.jsonl"

    result = main(
        [
            "compile-node",
            "--input",
            str(lifecycle_path),
            "--dispatches",
            str(dispatch_path),
            "--node-id",
            entry["node_id"],
            "--before-capture",
            str(capture_path),
            "--after-capture",
            str(capture_path),
            "--journal",
            str(journal),
            "--output",
            entry["artifact_path"],
        ]
    )

    assert result == 2
    assert "operation-result path" in capsys.readouterr().err
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    assert not journal.exists()
    assert not tuple(Path(entry["worker_payload_path"]).parent.glob("*.sealed.json"))


def test_ledger_must_not_write_through_a_hard_link(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    original = repository / "empty"
    original.touch()
    ledger = tmp_path / "usage.jsonl"
    ledger.hardlink_to(original)
    with pytest.raises(ValueError, match="single link"):
        runtime.measure_call(lambda: 0, ledger, stage="test", scope_digest="scope", repository_root=repository)
    assert original.read_bytes() == b""


def test_materialization_with_sibling_result_rolls_back_sync_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl  # noqa: PLC0415 - coordinator uses POSIX directory locks.

    store, output = tmp_path / "proof", tmp_path / "result"
    lock = fcntl.flock
    sync = runtime._fsync_directory

    def nonblocking(descriptor: int, operation: int) -> None:
        lock(descriptor, operation | fcntl.LOCK_NB)

    def fail_after_rename(path: Path) -> None:
        if path == tmp_path and store.exists():
            assert output.is_file()
            msg = "store sync failed"
            raise OSError(msg)
        sync(path)

    monkeypatch.setattr(fcntl, "flock", nonblocking)
    monkeypatch.setattr(runtime, "_fsync_directory", fail_after_rename)
    with pytest.raises(OSError, match="store sync failed"):
        runtime._publish_materialization_with_result(store, {store / "receipt": (b"ours", 0o444)}, output, {})
    assert not store.exists()
    assert not output.exists()
    monkeypatch.undo()
    runtime._publish_materialization_with_result(store, {store / "receipt": (b"ours", 0o444)}, output, {})
    assert (store / "receipt").read_bytes() == b"ours"
    assert json.loads(output.read_bytes()) == {}


def test_materialization_failure_releasing_publication_lock_allows_corrected_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, output = tmp_path / "proof", tmp_path / "result"
    receipt = store / "receipt"
    lock = files._publication_lock

    @contextmanager
    def fail_after_release(parent: Path) -> Generator[None]:
        with lock(parent):
            yield
        if parent == tmp_path and receipt.exists():
            msg = "publication lock release failed"
            raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(files, "_publication_lock", fail_after_release)
        with pytest.raises(OSError, match="publication lock release failed"):
            runtime._publish_materialization_with_result(store, {receipt: (b"ours", 0o444)}, output, {})
    assert not store.exists()
    assert not output.exists()
    runtime._publish_materialization_with_result(store, {receipt: (b"corrected", 0o444)}, output, {"retry": True})
    assert receipt.read_bytes() == b"corrected"
    assert json.loads(output.read_bytes()) == {"retry": True}


def test_replay_cannot_accept_a_store_pending_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, output = tmp_path / "proof", tmp_path / "result"
    pending = {store / "receipt": (b"ours", 0o444)}
    lock = files._publication_lock
    replays: list[str] = []

    @contextmanager
    def overlap_after_release(parent: Path) -> Generator[None]:
        with lock(parent):
            yield
        if parent == tmp_path and store.exists() and not replays:
            replays.append("started")
            try:
                runtime._publish_materialization_with_result(store, pending, output, {})
            except BlockingIOError:
                replays.append("busy")
            else:
                replays.append("accepted")
            msg = "failed release"
            raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(files, "_publication_lock", overlap_after_release)
        with pytest.raises(OSError, match="failed release"):
            runtime._publish_materialization_with_result(store, pending, output, {})
    assert replays == ["started", "busy"]
    assert not store.exists()
    assert not output.exists()
    for _ in range(2):
        runtime._publish_materialization_with_result(store, pending, output, {})
        assert (store / "receipt").read_bytes() == b"ours"
        assert json.loads(output.read_bytes()) == {}


def test_final_guard_cleanup_preserves_an_accepted_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    store, output = tmp_path / "proof", tmp_path / "result"
    pending = {store / "receipt": (b"ours", 0o444)}
    lock = runtime.directory_lock
    accepted: list[bytes] = []

    @contextmanager
    def fail_after_replay(path: Path, *, probe: bool = False) -> Generator[None]:
        with lock(path, probe=probe):
            yield
        if not probe:
            with monkeypatch.context() as replay:
                replay.setattr(runtime, "directory_lock", lock)
                runtime._publish_materialization_with_result(store, pending, output, {})
                accepted.append(output.read_bytes())
            msg = "guard close failed"
            raise OSError(msg)

    monkeypatch.setattr(runtime, "directory_lock", fail_after_replay)
    runtime._publish_materialization_with_result(store, pending, output, {})
    assert "guard close failed" in capsys.readouterr().err
    assert accepted == [output.read_bytes()]
    assert (store / "receipt").read_bytes() == b"ours"


def test_store_cleanup_preserves_member_replaced_after_detaching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = tmp_path / "proof"
    receipt = store / "receipt"
    publication = runtime._publish_materialized_writes(store, {receipt: (b"ours", 0o444)})
    assert publication is not None
    replacement = tmp_path / "other"
    replacement.write_bytes(b"other writer")
    unchanged = files._unchanged_publication

    def replace_after_check(path: Path, identity: os.stat_result, expected: bytes) -> bool:
        result = unchanged(path, identity, expected)
        if path.name == "receipt" and path.parent != store and replacement.exists():
            replacement.replace(path)
        return result

    monkeypatch.setattr(files, "_unchanged_publication", replace_after_check)
    failure = OSError("publication failed")
    files.rollback_store(store, *publication, failure)
    assert not replacement.exists()
    assert [path.read_bytes() for path in tmp_path.rglob("receipt")] == [b"other writer"]
    assert any("retained" in note for note in failure.__notes__)


def test_materialization_interrupted_rename_rolls_back_store_and_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, output = tmp_path / "proof", tmp_path / "result"
    pending = {store / "receipt": (b"ours", 0o444)}
    rename = Path.rename

    def interrupt_after_rename(source: Path, target: Path) -> Path:
        destination = rename(source, target)
        if destination == store:
            raise KeyboardInterrupt
        return destination

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_after_rename)
        with pytest.raises(KeyboardInterrupt):
            runtime._publish_materialization_with_result(store, pending, output, {})
    assert not output.exists()
    assert not store.exists()
    runtime._publish_materialization_with_result(store, pending, output, {})
    assert (store / "receipt").read_bytes() == b"ours"
    assert json.loads(output.read_bytes()) == {}


def test_failed_store_sync_preserves_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = tmp_path / "store"
    sync = runtime._fsync_directory

    def replace_during_sync(path: Path) -> None:
        if path == tmp_path:
            store.rename(tmp_path / "original")
            store.mkdir()
            (store / "receipt").write_bytes(b"concurrent")
            msg = "store sync failed"
            raise OSError(msg)
        sync(path)

    monkeypatch.setattr(runtime, "_fsync_directory", replace_during_sync)
    with pytest.raises(OSError, match="store sync failed") as failure:
        runtime._publish_materialized_writes(store, {store / "receipt": (b"ours", 0o444)})
    assert (store / "receipt").read_bytes() == b"concurrent"
    assert any("Preserved" in note for note in failure.value.__notes__)


@pytest.mark.parametrize("changed", ["result", "member", "store"])
def test_review_control_rollback_preserves_identical_replacements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str) -> None:
    args = Namespace(journal=tmp_path / "journal", dispatches=tmp_path / "dispatches", current_capture=tmp_path / "capture")
    result, store, marker = tmp_path / "result", tmp_path / "store", tmp_path / "marker"
    member = store / "receipt"
    target = {"result": result, "member": member, "store": store}[changed]
    replacement = tmp_path / "replacement"
    sync = runtime._fsync_directory
    replaced = []

    def replace_during_sync(path: Path) -> None:
        if path == tmp_path and target.exists() and not replaced:
            if target == store:
                target.rename(tmp_path / "original")
                replacement.mkdir()
                (replacement / "receipt").write_bytes(b"ours")
            else:
                replacement.write_bytes(target.read_bytes())
            replaced.append(replacement.stat())
            replacement.replace(target)
        sync(path)

    write = runtime._write_bytes_atomically_once

    def fail_marker(path: Path, content: bytes, **kwargs: Any) -> bool:
        if path == marker:
            msg = "marker unavailable"
            raise OSError(msg)
        return write(path, content, **kwargs)

    monkeypatch.setattr(runtime, "_fsync_directory", replace_during_sync)
    monkeypatch.setattr(runtime, "_write_bytes_atomically_once", fail_marker)
    with pytest.raises(OSError, match="marker unavailable"):
        runtime._publish_review_control_transaction(
            args,
            store,
            {member: (b"ours", 0o444)},
            {"status": "stopped"},
            marker_content=None,
            operation_output_path=result,
            control_marker=marker,
            control_marker_content=b"stop",
        )
    assert os.path.samestat(target.stat(), replaced[0])
    assert not (store if changed == "result" else result).exists()


@pytest.mark.parametrize("changed", ["result", "store", "member"])
def test_review_control_rollback_keeps_concurrent_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str) -> None:
    args = Namespace(journal=tmp_path / "journal", dispatches=tmp_path / "dispatches", current_capture=tmp_path / "capture")
    result, store, marker = tmp_path / "result", tmp_path / "store", tmp_path / "marker"
    member = store / "receipt"
    write = runtime._write_bytes_atomically_once

    def fail_marker(path: Path, content: bytes, **kwargs: Any) -> bool:
        if path != marker:
            return write(path, content, **kwargs)
        if changed == "store":
            store.rename(tmp_path / "original")
            store.mkdir()
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"concurrent")
        replacement.replace(result if changed == "result" else member)
        msg = "marker unavailable"
        raise OSError(msg)

    monkeypatch.setattr(runtime, "_write_bytes_atomically_once", fail_marker)
    with pytest.raises(OSError, match="marker unavailable") as failed:
        runtime._publish_review_control_transaction(
            args,
            store,
            {member: (b"ours", 0o444)},
            {"status": "stopped"},
            marker_content=None,
            operation_output_path=result,
            control_marker=marker,
            control_marker_content=b"stop",
        )
    assert (result if changed == "result" else member).read_bytes() == b"concurrent"
    assert not (store if changed == "result" else result).exists()
    assert any("Preserved" in note for note in failed.value.__notes__)


def _compile_attempt(tmp_path: Path) -> tuple[dict[str, Any], Path, Path, list[str]]:
    document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    _publish_worker_bytes(entry, json.dumps(_compact_audit_payload(entry)).encode())
    lifecycle_path, dispatch_path, capture_path = _compile_cli_paths(tmp_path, document, dispatches)
    journal = tmp_path / "execution.jsonl"
    output_path = tmp_path / "compile-result.json"
    arguments = [
        "compile-node",
        "--input",
        str(lifecycle_path),
        "--dispatches",
        str(dispatch_path),
        "--node-id",
        entry["node_id"],
        "--before-capture",
        str(capture_path),
        "--after-capture",
        str(capture_path),
        "--journal",
        str(journal),
        "--output",
        str(output_path),
    ]

    return entry, journal, output_path, arguments


@pytest.mark.parametrize(("flag", "value"), [("--status", "blocked"), ("--limitation", "unreported limitation")])
def test_compile_node_rejects_conflicting_review_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str, value: str) -> None:
    entry, journal, output, arguments = _compile_attempt(tmp_path)
    assert main([*arguments, flag, value]) == 2
    assert "canonical" in capsys.readouterr().err
    assert not any(path.exists() for path in (journal, output, Path(entry["artifact_path"]), Path(entry["metadata_path"])))
    assert main(arguments) == 0
    assert json.loads(output.read_bytes())["journal_event"]["status"] == "accepted"


def test_compile_node_reserves_shared_stop_marker(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry, journal, _output, arguments = _compile_attempt(tmp_path)
    document = json.loads(Path(arguments[2]).read_bytes())
    binding = runtime._graph_plan(document["plan"]).review_lifecycle.run_control
    assert binding is not None
    user, _budget = runtime.control_marker_paths(binding)
    assert main([*arguments[:-1], str(user)]) == 2
    assert "control" in capsys.readouterr().err
    assert not user.exists()
    assert not journal.exists()
    assert not Path(entry["artifact_path"]).exists()
    assert main(arguments) == 0


@pytest.mark.parametrize("destination", ["output", "artifact_path", "metadata_path"])
def test_compile_node_rejects_dangling_destinations(tmp_path: Path, destination: str) -> None:
    entry, journal, output, arguments = _compile_attempt(tmp_path)
    link = output if destination == "output" else Path(entry[destination])
    link.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside" / "result"
    link.symlink_to(target)
    assert main(arguments) == 2
    assert link.readlink() == target
    assert not target.parent.exists()
    assert not journal.exists()


@pytest.mark.parametrize("swap_journal", [False, True])
def test_compile_node_rollback_preserves_replacements(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, *, swap_journal: bool
) -> None:
    entry, journal, output, arguments = _compile_attempt(tmp_path)
    persist = runtime._persist_journal_event

    def replace_after_append(stream: Any, path: Path, event: dict[str, Any], *, existing_size: int) -> None:
        persist(stream, path, event, existing_size=existing_size)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"other result")
        replacement.replace(output)
        if swap_journal:
            replacement.write_bytes(b"other journal")
            replacement.replace(journal)
        msg = "failure after append"
        raise OSError(msg)

    monkeypatch.setattr(runtime, "_persist_journal_event", replace_after_append)
    assert main(arguments) == 2
    error = capsys.readouterr().err
    assert "failure after append" in error
    assert output.read_bytes() == b"other result"
    assert str(output) in error
    if swap_journal:
        assert journal.read_bytes() == b"other journal"
        assert str(journal) in error
    else:
        assert not journal.exists()
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()


def test_compile_node_rejects_hard_linked_journal_before_append(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry, journal, output_path, arguments = _compile_attempt(tmp_path)
    original = tmp_path / "empty.txt"
    original.touch()
    journal.hardlink_to(original)

    assert main(arguments) == 2
    assert "single link" in capsys.readouterr().err
    assert original.read_bytes() == b""
    assert journal.samefile(original)
    assert not output_path.exists()
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    assert not tuple(Path(entry["worker_payload_path"]).parent.glob("*.sealed.json"))

    journal.unlink()
    assert main(arguments) == 0
    assert len(journal.read_bytes().splitlines()) == 1
    assert original.read_bytes() == b""


def test_standalone_journal_cannot_append_through_an_external_hard_link(tmp_path: Path) -> None:
    git, root, _template, _capture = _baseline_planning_inputs(tmp_path)
    original = root / "empty.txt"
    original.touch()
    _run_test_git(git, "-C", str(root), "add", original.name)
    journal = tmp_path / "execution.jsonl"
    journal.hardlink_to(original)
    plan = _sparse_plan()
    document = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    request = next(JournalEventRequest(node.node_id, "in-flight") for node in plan.actual_worker_nodes if not node.predecessors)
    with pytest.raises(ValueError, match="single link"):
        append_journal_event(journal, document, request)
    assert original.read_bytes() == b""
    assert journal.samefile(original)

    journal.unlink()
    append_journal_event(journal, document, request)
    assert len(journal.read_bytes().splitlines()) == 1
    assert original.read_bytes() == b""


def test_compile_node_partial_journal_failure_rolls_back_outputs_and_retries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, journal, output_path, arguments = _compile_attempt(tmp_path)

    def fail_during_append(stream: Any, _path: Path, _event: dict[str, Any], *, existing_size: int) -> None:
        """Flush a truncated JSON record after the old journal boundary before raising the write fault."""
        stream.seek(existing_size)
        stream.write(b'{"partial":')
        stream.flush()
        message = "simulated journal append failure"
        raise OSError(message)

    with monkeypatch.context() as patch:
        patch.setattr("review_graph_runtime._persist_journal_event", fail_during_append)
        assert main(arguments) == 2

    assert "simulated journal append failure" in capsys.readouterr().err
    assert not journal.exists()
    assert not output_path.exists()
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    assert not tuple(Path(entry["worker_payload_path"]).parent.glob("*.sealed.json"))

    journal_alias = tmp_path / "journal-alias.jsonl"
    journal_alias.symlink_to(journal)
    arguments[arguments.index("--journal") + 1] = str(journal_alias)
    assert main(arguments) == 0
    assert output_path.is_file()
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1
    assert not (tmp_path / "journal-alias.jsonl.lock").exists()


def test_fresh_context_publication_rejects_reads_of_sibling_worker_evidence(tmp_path: Path) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    audits = [item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review"]
    assert len(audits) >= 2
    entry, sibling = audits[:2]
    command = f"cat {sibling['worker_payload_path']}"
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    with pytest.raises(ValueError, match="fresh-context review read another node"):
        publish_worker_payload_bytes(contract, json.dumps(_compact_audit_payload(entry, commands=(command,))).encode())
    journal = tmp_path / "execution.jsonl"

    assert not Path(entry["worker_payload_path"]).exists()
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    assert not journal.exists()


@pytest.mark.parametrize("tamper", ["content", "missing", "symlink"])
def test_ready_nodes_reject_missing_or_substituted_worker_inputs(tmp_path: Path, tamper: str) -> None:
    document, dispatches = _worker_input_fixture(tmp_path)
    worker_input = Path(dispatches["dispatches"][0]["worker_input_path"])
    original = worker_input.read_bytes()
    if tamper == "content":
        worker_input.chmod(0o600)
        worker_input.write_bytes(b'{"dispatch": {"node_id": "substituted"}}\n')
    else:
        worker_input.unlink()
        if tamper == "symlink":
            substitute = tmp_path / "substitute.json"
            substitute.write_bytes(original)
            worker_input.symlink_to(substitute)

    with pytest.raises(ValueError, match=r"worker input differs|regular non-symlink file"):
        next_ready_nodes({**document, "current_source_state": document["source_state"]}, journal_events=(), dispatch_set=dispatches)


def test_worker_input_publication_is_immutable_and_replayable(tmp_path: Path) -> None:
    document, dispatches = _worker_input_fixture(tmp_path)
    worker_input = Path(dispatches["dispatches"][0]["worker_input_path"])
    original = worker_input.read_bytes()

    assert materialize_dispatches(document) == dispatches
    assert worker_input.read_bytes() == original
    worker_input.chmod(0o600)
    worker_input.write_bytes(b"preexisting different input\n")
    with pytest.raises(ValueError, match="refusing to overwrite non-identical immutable artifact"):
        materialize_dispatches(document)
    assert worker_input.read_bytes() == b"preexisting different input\n"


def test_public_symbolic_source_state_materializes_from_the_plan_bound_capture(tmp_path: Path) -> None:
    plan = _sparse_plan()
    captured = ("captured-scope", "captured-worktree", "captured-repository")
    plan = replace(plan, coalesced_validation_units=tuple(replace(unit, source_state=captured) for unit in plan.coalesced_validation_units))
    example = json.loads((SKILL_ROOT / "review-graph" / "references" / "runtime-operation-examples-v1.json").read_text(encoding="utf-8"))
    source_state = example["materialize-dispatches"]["source_state"]

    materialized = materialize_dispatches(
        {
            "artifact_store": str(tmp_path / "proof"),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": source_state,
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )

    assert materialized["source_state"] == list(captured)
    assert all(entry["dispatch"]["source_state"] == list(captured) for entry in materialized["dispatches"])


def test_failed_materialization_leaves_store_empty_and_corrected_retry_succeeds(tmp_path: Path) -> None:
    plan = _sparse_plan()
    artifact_store = tmp_path / "proof"
    request = {
        "artifact_store": str(artifact_store),
        "authorization": "review-only",
        "plan": _json_plan(plan),
        "repository_root": str(SKILL_ROOT.parents[2]),
        "source_state": ["wrong-scope", "wrong-worktree", "wrong-repository"],
        "state_verification_command": "capture_scope.py --mode baseline",
    }

    with pytest.raises(ValueError, match="validation unit source state differs"):
        materialize_dispatches(request)

    assert not artifact_store.exists()
    corrected = materialize_dispatches({**request, "source_state": ["scope", "worktree", "repository"]})
    assert corrected["dispatches"]
    assert artifact_store.is_dir()


def test_materialize_cli_output_failure_leaves_no_store_and_corrected_retry_succeeds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact_store = tmp_path / "proof"
    request = {
        "artifact_store": str(artifact_store),
        "authorization": "review-only",
        "plan": _json_plan(_sparse_plan()),
        "repository_root": str(SKILL_ROOT.parents[2]),
        "source_state": ["scope", "worktree", "repository"],
        "state_verification_command": "capture_scope.py --mode baseline",
    }
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(request), encoding="utf-8")

    assert main(["materialize-dispatches", "--input", str(input_path), "--output", str(artifact_store)]) == 2
    assert "operation-result path must be outside" in capsys.readouterr().err
    assert not artifact_store.exists()

    output_path = tmp_path / "materialized.json"
    assert main(["materialize-dispatches", "--input", str(input_path), "--output", str(output_path)]) == 0
    assert json.loads(output_path.read_text(encoding="utf-8"))["dispatches"]
    assert artifact_store.is_dir()


def test_store_failure_preserves_replaced_operation_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "result.json"

    def interrupt(*_args: object) -> None:
        replacement = tmp_path / "other"
        replacement.write_bytes(b"other writer")
        replacement.replace(output)
        msg = "store failure"
        raise OSError(msg)

    monkeypatch.setattr(runtime, "_commit_materialization", interrupt)
    with pytest.raises(OSError, match="store failure"):
        runtime._publish_materialization_with_result(tmp_path / "proof", {}, output, {})
    assert output.read_bytes() == b"other writer"


def test_materialize_cli_store_failure_rolls_back_new_operation_result(tmp_path: Path) -> None:
    artifact_store = tmp_path / "proof"
    artifact_store.mkdir()
    preserved_file = artifact_store / "preexisting.txt"
    preserved_file.write_text("preserve me\n", encoding="utf-8")
    request = {
        "artifact_store": str(artifact_store),
        "authorization": "review-only",
        "plan": _json_plan(_sparse_plan()),
        "repository_root": str(SKILL_ROOT.parents[2]),
        "source_state": ["scope", "worktree", "repository"],
        "state_verification_command": "capture_scope.py --mode baseline",
    }
    input_path = tmp_path / "input.json"
    output_path = tmp_path / "materialized.json"
    input_path.write_text(json.dumps(request), encoding="utf-8")

    assert main(["materialize-dispatches", "--input", str(input_path), "--output", str(output_path)]) == 2
    assert not output_path.exists()
    assert tuple(artifact_store.iterdir()) == (preserved_file,)
    assert preserved_file.read_text(encoding="utf-8") == "preserve me\n"


def test_late_materialization_failure_publishes_nothing_before_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_store = tmp_path / "proof"
    request = {
        "artifact_store": str(artifact_store),
        "authorization": "review-only",
        "plan": _json_plan(_sparse_plan()),
        "repository_root": str(SKILL_ROOT.parents[2]),
        "source_state": ["scope", "worktree", "repository"],
        "state_verification_command": "capture_scope.py --mode baseline",
    }
    calls = 0

    def fail_after_one_dispatch(contract: str, dispatch: dict[str, Any]) -> str:
        """Render the first worker prompt successfully and fail while preparing the second."""
        nonlocal calls
        calls += 1
        if calls == 2:
            message = "simulated late materialization failure"
            raise ValueError(message)
        return _worker_prompt(contract, dispatch)

    monkeypatch.setattr("review_graph_runtime._worker_prompt", fail_after_one_dispatch)
    with pytest.raises(ValueError, match="simulated late materialization failure"):
        materialize_dispatches(request)

    assert not artifact_store.exists()
    monkeypatch.undo()
    corrected = materialize_dispatches(request)
    assert corrected["dispatches"]
    assert artifact_store.is_dir()


def test_validator_prompt_exposes_nested_required_shape_and_minimal_response_compiles(tmp_path: Path) -> None:
    plan = _sparse_plan()
    materialized = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    entry = next(item for item in materialized["dispatches"] if item["result_contract"] == "compact-validation")
    dispatch = deepcopy(entry["dispatch"])
    execution_shape = dispatch["payload_schema"]["required_shape"]["executions"][0]
    unit = dispatch["validation_unit"]
    payload = {
        "schema_version": 4,
        "executions": [
            {
                "artifact_paths": [],
                "command": command,
                "elapsed": "0s",
                "evidence": "command completed",
                "executor": f"worker {dispatch['node_id']}",
                "exit_code": 0,
                "result": "passed",
                "working_directory": working_directory,
            }
            for command, working_directory in zip(unit["commands"], unit["working_directories"], strict=True)
        ],
        "limitations": [],
        "status": "passed",
    }
    dispatch.update({"after_state": ["scope", "worktree", "repository"], "before_state": ["scope", "worktree", "repository"]})

    assert set(execution_shape) == {"artifact_paths", "command", "elapsed", "evidence", "executor", "exit_code", "result", "working_directory"}
    assert "dispatch.payload_schema" in entry["worker_prompt"]
    require_schema(payload, SCHEMA_ROOT / "validation-payload.schema.json")
    content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
    assert content.startswith(b"# Validation Result\n")
    assert metadata["evidence"]["status"] == "passed"


def test_late_handoff_replan_reserves_reused_ids_and_binds_surface_readiness(tmp_path: Path) -> None:
    plan = _late_handoff_replan()
    audit = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    validation = next(node for node in plan.actual_worker_nodes if node.mode == "validation")
    rust_synthesis = next(node for node in plan.actual_worker_nodes if node.node_id == "rust-synthesis")
    python_synthesis = next(node for node in plan.actual_worker_nodes if node.node_id == "python-synthesis")
    repository_synthesis = next(node for node in plan.actual_worker_nodes if node.node_id == "repository-synthesis")

    assert audit.node_id == "audit-003"
    assert validation.node_id in rust_synthesis.predecessors
    assert {audit.node_id, validation.node_id} <= set(python_synthesis.predecessors)
    assert {rust_synthesis.node_id, python_synthesis.node_id, validation.node_id} <= set(repository_synthesis.predecessors)

    materialized = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    dispatches = {entry["node_id"]: entry["dispatch"] for entry in materialized["dispatches"]}
    assert {"review:audit-001", "review:audit-002"} <= set(dispatches["rust-synthesis"]["predecessor_evidence_ids"])
    assert {"review:audit-001", "review:audit-002"} <= set(dispatches["repository-synthesis"]["predecessor_evidence_ids"])
    assert f"review:{audit.node_id}" in dispatches["python-synthesis"]["predecessor_evidence_ids"]
    assert f"validation:{validation.node_id}" in dispatches["python-synthesis"]["predecessor_evidence_ids"]


@pytest.mark.parametrize("precreate_zero_byte_journal", [False, True])
def test_first_next_ready_accepts_missing_or_zero_byte_journal(tmp_path: Path, capsys: pytest.CaptureFixture[str], precreate_zero_byte_journal: bool) -> None:
    plan = _sparse_plan()
    lifecycle = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(tmp_path / "artifacts"),
            "authorization": "review-only",
            "plan": lifecycle["plan"],
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": lifecycle["source_state"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    capture = {"captured_worktree_fingerprint": "worktree", "repository_state_fingerprint": "repository", "scope_fingerprint": "scope"}
    input_path = tmp_path / "lifecycle.json"
    dispatch_path = tmp_path / "dispatches.json"
    capture_path = tmp_path / "capture.json"
    input_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    dispatch_path.write_text(json.dumps(dispatch_set), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    output_directory = tmp_path / "missing" / "ready"
    journal_path = tmp_path / "execution.jsonl"
    if precreate_zero_byte_journal:
        journal_path.touch()

    result = main(
        [
            "next-ready",
            "--input",
            str(input_path),
            "--journal",
            str(journal_path),
            "--dispatches",
            str(dispatch_path),
            "--current-capture",
            str(capture_path),
            "--output-dir",
            str(output_directory),
        ]
    )

    assert result == 0
    response = capsys.readouterr()
    assert response.err == ""
    receipt = json.loads(response.out)
    assert receipt["output_generation"] == 0
    assert Path(receipt["output"]["path"]).parent == output_directory
    assert Path(receipt["output"]["path"]).name.startswith("next-ready.000000.")
    ready = json.loads(Path(receipt["output"]["path"]).read_text(encoding="utf-8"))
    assert ready["ready_dispatches"]
    for entry in ready["ready_dispatches"]:
        worker_input = json.loads(Path(entry["worker_input_path"]).read_text(encoding="utf-8"))
        assert worker_input == entry
    assert journal_path.exists() is precreate_zero_byte_journal
    if precreate_zero_byte_journal:
        assert journal_path.read_bytes() == b""


def test_next_ready_compact_references_worker_inputs_without_embedding_dispatches(tmp_path: Path) -> None:
    document, dispatch_set = _worker_input_fixture(tmp_path)
    _prepare_all_fixture_timing(dispatch_set)
    lifecycle_path, dispatch_path, capture_path = _compile_cli_paths(tmp_path, document, dispatch_set)
    output_path = tmp_path / "next-ready.json"

    assert (
        main(
            [
                "next-ready",
                "--input",
                str(lifecycle_path),
                "--journal",
                str(tmp_path / "missing.jsonl"),
                "--dispatches",
                str(dispatch_path),
                "--current-capture",
                str(capture_path),
                "--compact",
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    result = json.loads(output_path.read_text(encoding="utf-8"))

    assert result["compact"] is True
    modes = {entry["dispatch"]["mode"] for entry in result["ready_dispatches"]}
    assert "validation" in modes
    assert {tuple(entry) for entry in result["ready_dispatches"]} == {("dispatch", "node_id", "result_contract", "worker_execution_path", "worker_input_path")}
    for entry in result["ready_dispatches"]:
        bound = json.loads(Path(entry["worker_input_path"]).read_text(encoding="utf-8"))
        assert entry["node_id"] == bound["node_id"]
        expected = {"mode", "skill_id", "skill_path", "execution_location", "selection_reason"}
        if bound["dispatch"]["mode"] == "validation":
            expected.update(("executor_requirements", "timing_prerequisite", "validation_observations"))
        assert entry["dispatch"] == {key: bound["dispatch"][key] for key in expected}
        assert entry["result_contract"] == bound["result_contract"]


def test_execution_journal_rejects_blank_record_but_accepts_zero_bytes(tmp_path: Path) -> None:
    plan = _sparse_plan()
    journal = tmp_path / "execution.jsonl"
    journal.touch()

    events, state, head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))

    assert events == ()
    assert state == {}
    assert head is None
    journal.write_bytes(b"\n")
    with pytest.raises(ValueError, match="blank record at line 1"):
        read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))


def test_dispatch_materialization_reports_validation_node_without_unit(tmp_path: Path) -> None:
    plan = _sparse_plan()
    malformed = replace(plan, coalesced_validation_units=())

    with pytest.raises(ValueError, match="validation node has no coalesced unit"):
        materialize_dispatches(
            {
                "artifact_store": str(tmp_path),
                "authorization": "review-only",
                "plan": _json_plan(malformed),
                "repository_root": str(SKILL_ROOT.parents[2]),
                "source_state": ["scope", "worktree", "repository"],
                "state_verification_command": "capture_scope.py --mode baseline",
            }
        )


def test_independent_review_dispatch_excludes_coordinator_context(tmp_path: Path) -> None:
    plan = _sparse_plan()
    audit = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    independent = replace(
        audit,
        change_target=f"git diff -- {STATE_FIXTURE}",
        mode="independent-review",
        skill_id="repository-independent-review",
        skill_path=str(SKILL_ROOT / "repository-independent-review" / "SKILL.md"),
    )
    independent_plan = replace(
        plan,
        actual_worker_nodes=tuple(independent if node.node_id == audit.node_id else node for node in plan.actual_worker_nodes),
        captured_path_line_bounds=((STATE_FIXTURE, 3),),
    )
    result = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(independent_plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode branch",
        }
    )
    entry = next(item for item in result["dispatches"] if item["node_id"] == independent.node_id)

    assert entry["result_contract"] == "compact-independent-review"
    assert entry["dispatch"]["adversarial_check_ids"]
    assert entry["dispatch"]["payload_schema"]["path"].endswith("independent-payload.schema.json")
    assert entry["compiler_operation"] == "compile-independent-review"
    assert entry["dispatch"]["planned_path_line_bounds"] == [[STATE_FIXTURE, 3]]
    _assert_compact_dispatches(result["dispatches"])

    bound_state = ("captured-scope", "captured-worktree", "captured-repository")
    bound_plan = replace(
        independent_plan, coalesced_validation_units=tuple(replace(unit, source_state=bound_state) for unit in plan.coalesced_validation_units)
    )
    _, sources = _compile_materialized_evidence(tmp_path / "evidence", plan=bound_plan)
    source = _source_by_node(sources)[independent.node_id]
    assert source["kind"] == "review"
    assert "## Review Graph Envelope" in Path(source["artifact_path"]).read_text()
    for item in sources:
        fingerprints = json.loads(Path(item["metadata_path"]).read_bytes())["evidence"]["fingerprints"]
        assert fingerprints["before"] == fingerprints["after"] == list(bound_state)


def test_exact_overlap_leaves_share_only_trusted_read_only_observations(tmp_path: Path) -> None:
    plan = _sparse_plan()
    audit = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    observer = replace(audit, node_id="audit-shared-observer", requirement_ids=("shared-observer",))
    shared_plan = replace(plan, actual_worker_nodes=(*plan.actual_worker_nodes, observer), complete_node_count=plan.complete_node_count + 1)
    result = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(shared_plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    by_id = {entry["node_id"]: entry["dispatch"] for entry in result["dispatches"]}
    producer = by_id[audit.node_id]["shared_inspection_evidence"]
    consumer = by_id[observer.node_id]["shared_inspection_evidence"]

    assert producer == consumer
    assert producer["observation_digest"].startswith("sha256:")
    observations = json.loads(Path(producer["artifact_path"]).read_bytes())["observations"]
    assert "observations" not in producer
    assert producer["artifact_digest"] == fixture_digest(Path(producer["artifact_path"]).read_bytes())
    assert observations == [
        {
            "byte_count": (SKILL_ROOT.parents[2] / STATE_FIXTURE).stat().st_size,
            "content_digest": fixture_digest((SKILL_ROOT.parents[2] / STATE_FIXTURE).read_bytes()),
            "line_count": 3,
            "path": STATE_FIXTURE,
        }
    ]
    assert observations[0]["content_digest"].startswith("sha256:")
    assert Path(producer["artifact_path"]).is_file()

    independent = materialize_dispatches(
        {
            "artifact_store": str(tmp_path / "independent"),
            "authorization": "review-only",
            "inspection_profile": "independent-source",
            "plan": _json_plan(shared_plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    assert all("shared_inspection_evidence" not in entry["dispatch"] for entry in independent["dispatches"])


def _completed_independent_example(entry: dict[str, Any]) -> dict[str, Any]:
    """Load the completed payload example associated with the worker and validate it against the independent schema."""
    example = entry["dispatch"]["payload_schema"]["completed_example"]
    content = Path(example["path"]).read_bytes()
    assert example["digest"] == fixture_digest(content)
    payload = json.loads(content)
    require_schema(payload, SCHEMA_ROOT / "independent-payload.schema.json")
    return payload


def _reject_independent_overrides(arguments: list[str], entry: dict[str, Any], output: Path, journal: Path) -> None:
    for flag, value in (("--status", "blocked"), ("--limitation", "unexpected")):
        assert main([*arguments, flag, value]) == 2
        assert not any(path.exists() for path in (journal, output, Path(entry["artifact_path"]), Path(entry["metadata_path"])))


def test_completed_independent_caveats_publish_compile_and_journal_on_first_attempt(tmp_path: Path) -> None:
    """Publish an independent review with caveats and verify its handoff survives acceptance while validation stays pending."""
    capture = _captured_rust_repository(tmp_path)
    repository = Path(capture["repository_root"])
    document = _sparse_plan_document()
    document.update({"change_target": f"git diff -- {STATE_FIXTURE}", "concrete_change_target": True, "scope_mode": "baseline"})
    planning = bootstrap_document(capture, document)
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    source_state = cast(
        "tuple[str, str, str]", tuple(capture[field] for field in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint"))
    )
    lifecycle = {"plan": _json_plan(plan), "source_state": list(source_state)}
    materialized = materialize_dispatches(
        {
            **lifecycle,
            "artifact_store": str(tmp_path / "proof"),
            "authorization": "review-only",
            "repository_root": str(repository),
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == "independent-review")
    payload = _compact_independent_payload(entry["dispatch"])
    payload["tests"] = _completed_independent_example(entry)["tests"]
    payload["branches"] = "Inspected the complete fixture transition and confirmed it has no platform-dependent source branches."
    payload["status"] = "completed"
    payload["findings"] = [
        {
            "severity": "P2",
            "location": STATE_FIXTURE + ":1",
            "summary": "Fixture contract is insufficient.",
            "evidence": "Independent fixture finding.",
            "impact": "Callers lack a guaranteed contract.",
            "owner": "rust.errors",
            "remediation": "Clarify the contract.",
        }
    ]
    payload["handoffs"] = [
        {"catalog_id": "rust.errors", "observed_trigger": "Fixture error contract", "reason": "Specialist inspection required", "scope": [STATE_FIXTURE]}
    ]
    native = json.dumps(payload).encode()
    published = subprocess.run(  # noqa: S603 - runtime-bound public publish command and fixture bytes.
        entry["dispatch"]["worker_payload_persistence"]["publish_command"], input=native, capture_output=True, check=True, timeout=30
    )
    assert json.loads(published.stdout)["worker_payload_digest"] == fixture_digest(native)
    lifecycle_path = tmp_path / "lifecycle.json"
    dispatches_path = tmp_path / "dispatches.json"
    capture_path = tmp_path / "capture.json"
    journal_path = tmp_path / "execution.jsonl"
    output_path = tmp_path / "compile-result.json"
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    dispatches_path.write_text(json.dumps(materialized), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")

    arguments = [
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
        str(journal_path),
        "--output",
        str(output_path),
    ]
    _reject_independent_overrides(arguments, entry, output_path, journal_path)
    assert main(arguments) == 0
    result = json.loads(output_path.read_text(encoding="utf-8"))
    compiled = Path(result["artifact_path"]).read_bytes()
    metadata = json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))
    events, state, _head = read_execution_journal(journal_path, plan=plan, source_state=source_state)

    assert metadata["worker_payload_digest"] == fixture_digest(native)
    sealed = Path(metadata["worker_payload_path"])
    assert sealed.read_bytes() == native
    assert sealed.stat().st_mode & 0o777 == 0o444
    assert metadata["payload_digest"]

    assert b"- ID: " in compiled
    assert metadata["normalized_record"]["findings"][0]["severity"] == "P2"
    assert metadata["normalized_record"]["handoffs"][0]["catalog_id"] == "rust.errors"
    assert _canonical_worker_payload(compiled) == payload
    assert payload["tests"].encode() in compiled
    assert payload["commands_executed"] == []
    assert payload["limitations"] == []
    assert events[-1]["status"] == "accepted"
    assert state[entry["node_id"]] == "accepted"
    assert all(state.get(node.node_id) != "accepted" for node in plan.actual_worker_nodes if node.mode == "validation")


@pytest.mark.parametrize("writer", ["direct", "atomic"])
def test_create_once_writers_reject_preexisting_symlinks_without_touching_target(tmp_path: Path, writer: str) -> None:
    content = b"accepted payload"
    target = tmp_path / "target"
    target.write_bytes(content)
    target.chmod(0o600)
    destination = tmp_path / f"{writer}.artifact"
    destination.symlink_to(target)
    write = partial(_write_bytes_atomically_once, mode=0o444) if writer == "atomic" else _write_bytes_once

    with pytest.raises(ValueError, match="regular non-symlink file"):
        write(destination, content)

    assert destination.is_symlink()
    assert target.read_bytes() == content
    assert target.stat().st_mode & 0o777 == 0o600
    assert not tuple(tmp_path.glob(f".{destination.name}.*.tmp"))


@pytest.mark.parametrize("writer", ["direct", "atomic"])
def test_create_once_writers_reject_nonregular_targets(tmp_path: Path, writer: str) -> None:
    destination = tmp_path / f"{writer}.artifact"
    destination.mkdir()
    write = partial(_write_bytes_atomically_once, mode=0o444) if writer == "atomic" else _write_bytes_once

    with pytest.raises(ValueError, match="regular non-symlink file"):
        write(destination, b"accepted payload")

    assert destination.is_dir()
    assert not tuple(tmp_path.glob(f".{destination.name}.*.tmp"))


def test_compile_node_survives_context_compaction_by_reading_bound_worker_payload(tmp_path: Path) -> None:
    """Compile a saved worker payload, then verify synthesis uses its sealed bytes after a replacement."""
    plan = _sparse_plan()
    source_state = ["scope", "worktree", "repository"]
    artifact_store = tmp_path / "nested" / "artifacts"
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(artifact_store),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": source_state,
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    entry = next(
        candidate
        for candidate in dispatch_set["dispatches"]
        if candidate["result_contract"] == "compact-review" and not candidate["dispatch"]["predecessor_evidence_ids"]
    )
    payload = {
        "changes": [],
        "command_policy_attested": True,
        "commands_executed": [],
        "files_inspected": entry["dispatch"]["owned_paths"],
        "findings": [],
        "handoffs": [],
        "limitations": [],
        "scope_limitations": [],
        "nearby_contract_owners": list(entry["dispatch"].get("required_read_paths", [])),
        "status": "no-findings",
        "validation_requirements": [],
    }
    payload_bytes = (json.dumps(payload, indent=2) + "\n").encode()
    lifecycle = {"plan": _json_plan(plan), "source_state": source_state}
    capture = {"captured_worktree_fingerprint": source_state[1], "repository_state_fingerprint": source_state[2], "scope_fingerprint": source_state[0]}
    lifecycle_path = tmp_path / "lifecycle.json"
    dispatch_path = tmp_path / "dispatches.json"
    capture_path = tmp_path / "capture.json"
    payload_path = Path(entry["worker_payload_path"])
    output_path = tmp_path / "compile.json"
    journal_path = tmp_path / "journal" / "execution.jsonl"
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    dispatch_path.write_text(json.dumps(dispatch_set), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    _publish_worker_bytes(entry, payload_bytes)
    journal_path.parent.mkdir()
    append_journal_event(journal_path, lifecycle, JournalEventRequest(entry["node_id"], "in-flight"))
    original_journal = journal_path.read_bytes()

    result = main(
        [
            "compile-node",
            "--input",
            str(lifecycle_path),
            "--dispatches",
            str(dispatch_path),
            "--node-id",
            entry["node_id"],
            "--before-capture",
            str(capture_path),
            "--after-capture",
            str(capture_path),
            "--journal",
            str(journal_path),
            "--output",
            str(output_path),
        ]
    )

    assert result == 0
    output = json.loads(output_path.read_text(encoding="utf-8"))
    sealed_payload_path = Path(output["worker_payload_path"])
    assert sealed_payload_path != payload_path
    assert sealed_payload_path.read_bytes() == payload_bytes
    assert sealed_payload_path.stat().st_mode & 0o222 == 0
    metadata = json.loads(Path(output["metadata_path"]).read_text(encoding="utf-8"))
    assert metadata["worker_payload_byte_count"] == len(payload_bytes)
    assert metadata["worker_payload_path"] == str(sealed_payload_path)
    assert metadata["worker_payload_staging_path"] == str(payload_path)
    events, lifecycle_state, _head = read_execution_journal(journal_path, plan=plan, source_state=cast("tuple[str, str, str]", tuple(source_state)))
    assert len(events) == 2
    assert journal_path.read_bytes().startswith(original_journal)
    assert all(event["plan_digest"] == dispatch_set["plan_digest"] for event in events)
    assert lifecycle_state[entry["node_id"]] == "accepted"
    ready = next_ready_nodes({**lifecycle, "current_source_state": source_state}, journal_events=events, dispatch_set=dispatch_set)
    assert entry["node_id"] in ready["lifecycle"]["accepted_node_ids"]
    source = {"artifact_path": output["artifact_path"], "metadata_path": output["metadata_path"]}
    build_synthesis_bundle({"source_state": source_state, "sources": [source]})

    replacement_bytes = (json.dumps({**payload, "limitations": ["late replacement"]}, indent=2) + "\n").encode()
    _publish_worker_bytes(entry, replacement_bytes)
    assert payload_path.read_bytes() == replacement_bytes
    assert sealed_payload_path.read_bytes() == payload_bytes
    build_synthesis_bundle({"source_state": source_state, "sources": [source]})


def test_candidate_file_publication_is_rejected(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate.json"
    candidate.write_bytes(b"retained input")
    with pytest.raises(SystemExit) as rejected:
        main(["persist-worker-payload", "--input", str(tmp_path / "contract.json"), "--payload", str(candidate)])
    assert rejected.value.code == 2
    assert candidate.read_bytes() == b"retained input"


def test_standard_input_persistence_requires_the_reviewed_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    payload_bytes = (json.dumps(_compact_audit_payload(entry), sort_keys=True) + "\n").encode()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8"))
        result = main(["persist-worker-payload", "--input", entry["worker_payload_contract_path"], "--payload-stdin"])

    assert result == 2
    assert "requires the artifact-write review approval identity" in capsys.readouterr().err
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("approval_arguments", [{}, {"approval_identity": None}, {"approval_identity": ""}])
def test_python_stdin_publication_requires_an_identity_before_any_write(tmp_path: Path, approval_arguments: dict[str, Any]) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
    payload_bytes = json.dumps(_compact_audit_payload(entry)).encode()
    store = Path(entry["worker_payload_path"]).parent
    before = set(store.iterdir())

    with pytest.raises((TypeError, ValueError), match=r"approval[_ ]identity"):
        cast("Any", persist_worker_payload_bytes)(contract, payload_bytes, **approval_arguments)

    assert set(store.iterdir()) == before


def test_stdin_publication_reports_temporary_file_creation_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
    payload_bytes = json.dumps(_compact_audit_payload(entry)).encode()
    approval = review_worker_payload_write(contract, payload_bytes)
    target = Path(entry["worker_payload_path"])
    before = set(target.parent.iterdir())
    mkstemp = tempfile.mkstemp

    def fail_create(*, prefix: str, suffix: str, **kwargs: object) -> tuple[int, str]:
        """Refuse the target's temporary sibling while allowing unrelated temporary files."""
        if prefix == f".{target.name}.":
            msg = "temporary storage unavailable"
            raise OSError(msg)
        directory = kwargs["dir"]
        assert isinstance(directory, Path)
        return mkstemp(prefix=prefix, suffix=suffix, dir=directory)

    monkeypatch.setattr("review_graph_runtime.tempfile.mkstemp", fail_create)
    with pytest.raises(WorkerPayloadWriteError, match="worker payload artifact publication failed: temporary storage unavailable") as failure:
        persist_worker_payload_bytes(contract, payload_bytes, approval_identity=approval["approval_identity"])
    assert not target.exists()
    reference = failure.value.review_reference
    assert reference is not None
    review_path = Path(reference["path"])
    assert json.loads(review_path.read_bytes()) == approval
    assert set(target.parent.iterdir()) == before | {review_path}


@pytest.mark.parametrize("changed_field", ["mode", "owned_paths", "node_id", "worker_payload_path", "schema_version", "result_contract"])
def test_stdin_approval_rejects_changed_contract_before_replacing_target(tmp_path: Path, changed_field: str) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
    payload = {**_compact_audit_payload(entry), "status": "blocked", "limitations": ["fixture inspection blocked"]}
    payload_bytes = json.dumps(payload).encode()
    review = review_worker_payload_write(contract, payload_bytes)
    persist_worker_payload_bytes(contract, payload_bytes, approval_identity=review["approval_identity"])
    target = Path(entry["worker_payload_path"])
    alternative_target = target.with_name("another-worker.json")
    alternative_target.write_bytes(b"existing unrelated evidence")
    changed_values = {
        "mode": "revalidation",
        "owned_paths": [*contract["owned_paths"], "newly-owned.rs"],
        "node_id": "another-node",
        "worker_payload_path": str(alternative_target),
        "schema_version": 2,
        "result_contract": "compact-validation",
    }
    changed_contract = {**contract, changed_field: changed_values[changed_field]}
    before = {path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()}

    with pytest.raises((ValueError, SchemaValidationError)):
        persist_worker_payload_bytes(changed_contract, payload_bytes, approval_identity=review["approval_identity"])

    assert {path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()} == before


def test_stdin_review_binds_canonical_contract(tmp_path: Path) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
    payload_bytes = json.dumps(_compact_audit_payload(entry)).encode()
    review = review_worker_payload_write(contract, payload_bytes)
    reordered = dict(reversed(list(contract.items())))
    assert review_worker_payload_write(reordered, payload_bytes) == review
    receipt = persist_worker_payload_bytes(reordered, payload_bytes, approval_identity=review["approval_identity"])
    assert receipt["artifact_write_review"] == review
    canonical_contract = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    assert review["contract_digest"] == fixture_digest(canonical_contract.encode())


def test_nearby_audit_context_persists_compiles_and_journals_with_stable_approval_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Follow a payload from write approval to accepted evidence and check that it retains the nearby contract owners."""
    document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    payload = {
        **_compact_audit_payload(entry),
        "limitations": ["Nearby tests were inspected as context but are outside this audit's owned paths."],
        "nearby_contract_owners": [*entry["dispatch"]["required_read_paths"], "tests/prelude_exports.rs", "tests/proptest_interval.rs"],
    }
    payload_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    persistence_command = ["persist-worker-payload", "--input", entry["worker_payload_contract_path"], "--payload-stdin"]

    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8"))
        assert main(["review-worker-payload-write", "--input", entry["worker_payload_contract_path"]]) == 0

    write_review = json.loads(capsys.readouterr().out)
    assert (write_review["decision"], write_review["payload_input"]) == ("valid-bound-artifact-write", "stdin")
    assert write_review["payload_digest"] == fixture_digest(payload_bytes)
    assert write_review["artifact_write_targets"] == [entry["worker_payload_path"]]
    assert write_review["audit_path_roles"] == {
        "dispatch_owned_paths": entry["dispatch"]["owned_paths"],
        "inspected_dispatch_owned_paths": entry["dispatch"]["owned_paths"],
        "nearby_context_paths": payload["nearby_contract_owners"],
        "omitted_dispatch_owned_paths": [],
        "scope_limitation_paths": [],
    }
    assert write_review["payload_field_semantics"]["nearby_contract_owners"] == "inspected-context-only"
    assert not list(Path(entry["worker_payload_path"]).parent.glob("*.candidate.*"))
    assert not Path(entry["worker_payload_path"]).exists()

    def require_approval(_source: Path, _target: Path) -> Path:
        message = "simulated artifact approval required"
        raise PermissionError(message)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", require_approval)
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8"))
        assert main([*persistence_command, "--approval-identity", write_review["approval_identity"]]) == 2

    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["error"] == "artifact-write-blocked"
    assert json.loads(Path(diagnostic["artifact_write_review_reference"]["path"]).read_bytes()) == write_review
    assert not Path(entry["worker_payload_path"]).exists()

    changed_bytes = (json.dumps({**payload, "limitations": ["changed after approval"]}, sort_keys=True) + "\n").encode()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(changed_bytes), encoding="utf-8"))
        assert main([*persistence_command, "--approval-identity", write_review["approval_identity"]]) == 2
    assert "differs from the explicitly approved artifact write" in capsys.readouterr().err
    assert not Path(entry["worker_payload_path"]).exists()

    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload_bytes), encoding="utf-8"))
        assert main([*persistence_command, "--approval-identity", write_review["approval_identity"]]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert json.loads(Path(receipt["artifact_write_review_reference"]["path"]).read_bytes()) == write_review
    assert Path(receipt["worker_payload_path"]).read_bytes() == payload_bytes

    lifecycle_path, dispatch_path, capture_path = _compile_cli_paths(tmp_path, document, dispatches)
    journal_path = tmp_path / "execution.jsonl"
    operation_output_path = tmp_path / "compile-result.json"
    assert (
        main(
            [
                "compile-node",
                "--input",
                str(lifecycle_path),
                "--dispatches",
                str(dispatch_path),
                "--node-id",
                entry["node_id"],
                "--before-capture",
                str(capture_path),
                "--after-capture",
                str(capture_path),
                "--journal",
                str(journal_path),
                "--output",
                str(operation_output_path),
            ]
        )
        == 0
    )
    events, lifecycle_state, _head = read_execution_journal(
        journal_path, plan=_graph_plan(document["plan"]), source_state=cast("tuple[str, str, str]", tuple(document["source_state"]))
    )
    assert len(events) == 1
    assert lifecycle_state[entry["node_id"]] == "accepted"
    metadata = json.loads(Path(entry["metadata_path"]).read_text(encoding="utf-8"))
    assert metadata["normalized_record"]["nearby_contract_owners"] == payload["nearby_contract_owners"]
    assert metadata["normalized_record"]["scope_limitations"] == []


def test_baseline_audit_rejects_changed_only_no_findings_before_publication(tmp_path: Path) -> None:
    owned_paths = ["README.md", "REFERENCES.md"]
    plan = _sparse_plan()
    audit = next(node for node in plan.actual_worker_nodes if node.mode == "audit")
    nodes = tuple(replace(node, coverage=tuple(owned_paths)) if node == audit else node for node in plan.actual_worker_nodes)
    materialized = materialize_dispatches(_worker_input_document(tmp_path / "proof", replace(plan, actual_worker_nodes=nodes)))
    entry = next(entry for entry in materialized["dispatches"] if entry["node_id"] == audit.node_id)
    target = Path(entry["worker_payload_path"])
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = {**_compact_audit_payload(entry), "files_inspected": ["README.md"]}
    with pytest.raises(ValueError, match="requires inspection of every owned path"):
        review_worker_payload_write(contract, json.dumps(payload).encode())
    assert not target.exists()

    invalid_nearby_limitation = {
        **payload,
        "files_inspected": owned_paths,
        "nearby_contract_owners": ["tests/context.rs"],
        "scope_limitations": [{"path": "tests/context.rs", "reason": "nearby context is not dispatch-owned"}],
        "status": "completed",
    }
    with pytest.raises(ValueError, match=r"must name omitted owned paths: tests/context\.rs"):
        review_worker_payload_write(contract, json.dumps(invalid_nearby_limitation).encode())
    assert not target.exists()

    accepted = {**payload, "scope_limitations": [{"path": "REFERENCES.md", "reason": "upstream bibliography was unavailable"}], "status": "completed"}
    accepted_bytes = json.dumps(accepted).encode()
    review = review_worker_payload_write(contract, accepted_bytes)
    persist_worker_payload_bytes(contract, accepted_bytes, approval_identity=review["approval_identity"])
    assert target.exists()


def test_compile_review_rechecks_owned_audit_scope() -> None:
    dispatch = _dispatch()
    dispatch["owned_paths"] = ["src/error.rs", "src/context.rs"]
    payload = {
        "changes": [],
        "command_policy_attested": True,
        "commands_executed": [],
        "files_inspected": ["src/error.rs"],
        "findings": [],
        "handoffs": [],
        "limitations": [],
        "scope_limitations": [],
        "nearby_contract_owners": [],
        "status": "no-findings",
        "validation_requirements": [],
    }

    with pytest.raises(ValueError, match="requires inspection of every owned path"):
        compile_review({"dispatch": dispatch, "payload": payload})


_MISSING_ELAPSED = object()


@pytest.mark.parametrize(
    ("result", "exit_code", "elapsed"),
    [
        ("passed", 0, "0s"),
        ("passed", 0, 0.125),
        ("passed", 0, -0.0),
        ("passed", 0, 1e-7),
        ("passed", 0, "250ms"),
        ("passed", 0, "1.5m"),
        ("passed", 0, "0.25h"),
        ("passed", 0, " 3.2e1 s "),
        ("failed", 1, "3s"),
        ("failed", -9, 1),
        ("blocked", None, None),
        ("blocked", 2, "1s"),
        ("not-run", None, None),
    ],
)
def test_validation_execution_fields_survive_publication_and_compilation(tmp_path: Path, result: str, exit_code: object, elapsed: object) -> None:
    document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-validation")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _execution_payload(entry, result, exit_code, elapsed)
    payload_bytes = json.dumps(payload).encode()
    approval = review_worker_payload_write(contract, payload_bytes)
    persist_worker_payload_bytes(contract, payload_bytes, approval_identity=approval["approval_identity"])
    dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}

    content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": json.loads(Path(entry["worker_payload_path"]).read_bytes())})

    assert metadata["evidence"]["status"] == payload["status"]
    assert metadata["normalized_record"]["executions"] == payload["executions"]
    assert f"  - Result: {result}".encode() in content
    if isinstance(elapsed, float) and elapsed == 0:
        assert b"  - Elapsed: 0\n" in content


def test_invalid_execution_fields_get_no_approval_and_preserve_persisted_evidence(tmp_path: Path, subtests: pytest.Subtests) -> None:
    """Each rejected write must leave the same approved bytes and the whole artifact directory intact."""
    document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-validation")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    valid_bytes = json.dumps(_execution_payload(entry, "passed", 0, "1s")).encode()
    approval = review_worker_payload_write(contract, valid_bytes)
    persist_worker_payload_bytes(contract, valid_bytes, approval_identity=approval["approval_identity"])
    target = Path(entry["worker_payload_path"])
    before = {path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()}
    dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}
    cases: list[tuple[str, object, object, str]] = [
        ("passed", 0, None, "elapsed"),
        ("passed", 0, "none", "elapsed"),
        ("passed", 0, "", "elapsed"),
        ("passed", 0, "  ", "elapsed"),
        ("passed", 0, "missing-field", "elapsed"),
        ("passed", "0", 0.125, "exit_code"),
        ("blocked", "none", "none", "exit_code"),
        ("blocked", None, "none", "elapsed"),
        ("not-run", "none", "none", "exit_code"),
        ("not-run", None, "none", "elapsed"),
        ("passed", 0, _MISSING_ELAPSED, "elapsed"),
        ("passed", 0, -1, "elapsed"),
        ("passed", 0, float("nan"), "elapsed"),
        ("passed", 0, float("inf"), "elapsed"),
        ("passed", 0, "1e309s", "elapsed"),
        ("passed", 0, "1e308h", "elapsed"),
        ("passed", 0, "1.2.3s", "elapsed"),
        ("passed", 0, "3s extra", "elapsed"),
        ("passed", 0, "3\ns", "elapsed"),
        ("passed", 0, "\n3s", "elapsed"),
        ("failed", 1, None, "elapsed"),
        ("failed", 1, "none", "elapsed"),
        ("failed", 1, "missing-field", "elapsed"),
        ("failed", 1, _MISSING_ELAPSED, "elapsed"),
        ("failed", 1, "-1s", "elapsed"),
        ("failed", 1, "NaN", "elapsed"),
        ("failed", 1, "inf", "elapsed"),
        ("blocked", None, "-1s", "elapsed"),
        ("blocked", None, "", "elapsed"),
        ("passed", 1, "1s", "exit_code"),
        ("passed", None, "1s", "exit_code"),
        ("failed", 0, "1s", "exit_code"),
        ("failed", "none", "1s", "exit_code"),
        ("blocked", 0, None, "exit_code"),
        ("not-run", 1, None, "exit_code"),
        ("not-run", None, "1s", "elapsed"),
    ]
    for result, exit_code, elapsed, field in cases:
        with subtests.test(result=result, exit_code=exit_code, elapsed=elapsed, field=field):
            payload = _execution_payload(entry, result, exit_code, elapsed)
            if elapsed is _MISSING_ELAPSED:
                del payload["executions"][0]["elapsed"]
            payload_bytes = json.dumps(payload).encode()
            with pytest.raises(ValueError, match=rf"\$\.executions\[0\].{field}"):
                review_worker_payload_write(contract, payload_bytes)
            with pytest.raises(ValueError, match=rf"\$\.executions\[0\].{field}"):
                persist_worker_payload_bytes(contract, payload_bytes, approval_identity=approval["approval_identity"])
            assert {path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()} == before

            with pytest.raises(ValueError, match="compiled validation artifact failed verification"):
                compile_validation({"dispatch": dispatch, "payload": payload})


@pytest.mark.parametrize("validation_status", ["passed", "failed"])
def test_compact_branch_runs_from_bootstrap_through_journal_and_final_proof(tmp_path: Path, validation_status: str, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: PLR0915
    """Exercise the branch workflow on a real Git change, then make validation stale and check which evidence finalization drops."""
    git = shutil.which("git")
    assert git is not None
    repository = tmp_path / "repository"
    repository.mkdir()
    _run_test_git(git, "init", str(repository))
    _run_test_git(git, "-C", str(repository), "config", "user.email", "review@example.com")
    _run_test_git(git, "-C", str(repository), "config", "user.name", "Review Test")
    state_path = repository / "state.rs"
    state_path.write_text("pub fn state() {}\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    _run_test_git(git, "-C", str(repository), "commit", "-m", "initial")
    state_path.write_text("pub fn state() { assert!(true); }\n", encoding="utf-8")
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    _run_test_git(git, "-C", str(repository), "commit", "-m", "change state")
    capture = _scope_data(git, repository, "branch", "HEAD~1", ())
    template = _sparse_plan_document(source="state.rs")
    template.update({"change_target": "git diff HEAD~1...HEAD -- state.rs", "concrete_change_target": True, "scope_mode": "branch"})
    validation_template = template["validation_requirements"][0]
    validation_template["capture_command"] = "capture_scope.py --mode branch --base HEAD~1"
    validation_template["working_directories"] = [str(repository)]
    planning = bootstrap_document(capture, template)
    plan = plan_from_document(planning, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    source_state = cast(
        "tuple[str, str, str]", (capture["scope_fingerprint"], capture["captured_worktree_fingerprint"], capture["repository_state_fingerprint"])
    )
    proof_store = tmp_path / "proof-store"
    proof_store.mkdir()
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(proof_store),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(repository),
            "source_state": list(source_state),
            "state_verification_command": "capture_scope.py --mode branch --base HEAD~1",
        }
    )
    sources_by_node: dict[str, dict[str, str]] = {}
    for entry in dispatch_set["dispatches"]:
        dispatch = deepcopy(entry["dispatch"])
        dispatch.update({"after_state": list(source_state), "before_state": list(source_state)})
        if entry["result_contract"] == "compact-validation":
            unit = dispatch["validation_unit"]
            payload = {
                "schema_version": 4,
                "artifacts": [],
                "executions": [
                    {
                        "artifact_paths": [],
                        "command": command,
                        "elapsed": "0s",
                        "evidence": "command exited successfully" if validation_status == "passed" else "compiler reports an undeclared dependency",
                        "executor": dispatch["node_id"],
                        "exit_code": 0 if validation_status == "passed" else 1,
                        "result": validation_status,
                        "working_directory": working_directory,
                    }
                    for command, working_directory in zip(unit["commands"], unit["working_directories"], strict=True)
                ],
                "limitations": [],
                "status": validation_status,
            }
            require_schema(payload, SCHEMA_ROOT / "validation-payload.schema.json")
            contract = json.loads(Path(entry["worker_payload_contract_path"]).read_text(encoding="utf-8"))
            payload_bytes = json.dumps(payload).encode()
            approval = review_worker_payload_write(contract, payload_bytes)
            persist_worker_payload_bytes(contract, payload_bytes, approval_identity=approval["approval_identity"])
            persisted = json.loads(Path(entry["worker_payload_path"]).read_bytes())
            content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": persisted})
            kind = "validation"
        elif entry["result_contract"] == "compact-independent-review":
            payload = _compact_independent_payload(dispatch)
            _publish_worker_bytes(entry, json.dumps(payload).encode())
            content, metadata = compile_independent_payload({"dispatch": dispatch, "payload": payload})
            kind = "review"
        else:
            payload = {
                "changes": [],
                "command_policy_attested": True,
                "commands_executed": [],
                "files_inspected": list(dispatch["owned_paths"]) or ["state.rs"],
                "findings": [],
                "handoffs": [],
                "limitations": [],
                "scope_limitations": [],
                "nearby_contract_owners": list(dispatch.get("required_read_paths", [])),
                "status": "no-findings",
                "validation_requirements": [],
            }
            if validation_status == "failed" and dispatch["mode"] == "audit":
                payload["status"] = "completed"
                payload["findings"] = [
                    {
                        "severity": "P1",
                        "location": "state.rs:1",
                        "summary": "The changed code references an undeclared dependency.",
                        "evidence": "The compile check reports an unresolved dependency reference.",
                        "remediation": "Declare the dependency required by the changed code.",
                    }
                ]
            require_schema(payload, SCHEMA_ROOT / "review-payload.schema.json")
            payload = _typed_synthesis_payload(dispatch, payload, plan)
            if dispatch["mode"] == "synthesis" and validation_status == "failed":
                records = [json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"] for source in sources_by_node.values()]
                source_findings = [
                    {"evidence_id": record["evidence_id"], "finding_id": finding["finding_id"]}
                    for record in records
                    if record["evidence_id"] in dispatch["predecessor_evidence_ids"]
                    for finding in record["findings"]
                ]
                assert source_findings
                payload["status"] = "completed"
                payload["findings"] = [
                    {
                        "severity": "P1",
                        "location": "state.rs:1",
                        "summary": "The dependency defect remains unresolved.",
                        "evidence": "The owning review and failed compile agree on the missing dependency.",
                        "remediation": "Declare the dependency required by the changed code.",
                        "owner": "rust-invariant-state-transitions",
                        "disposition": "remaining",
                        "source_findings": source_findings,
                    }
                ]
                payload["readiness_verdict"] = "not-ready"
                payload["verdict_reasons"] = ["The required compile failed because a dependency is undeclared."]
                for validation in payload["validation_reconciliation"]:
                    validation["result"] = "failed"
            content, metadata = compile_review({"dispatch": dispatch, "payload": payload})
            kind = "review"
        artifact_path = Path(entry["artifact_path"])
        metadata_path = Path(entry["metadata_path"])
        artifact_path.write_bytes(content)
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        sources_by_node[entry["node_id"]] = {"artifact_path": str(artifact_path), "kind": kind, "metadata_path": str(metadata_path)}

    lifecycle = {"plan": _json_plan(plan), "source_state": list(source_state)}
    journal = proof_store / "execution.jsonl"
    for node in plan.actual_worker_nodes:
        append_journal_event(journal, lifecycle, JournalEventRequest(node.node_id, "accepted", source=sources_by_node[node.node_id]))
    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=source_state)
    ready = next_ready_nodes({**lifecycle, "current_source_state": list(source_state)}, journal_events=events, dispatch_set=dispatch_set)
    sources = list(sources_by_node.values())
    bundle = build_synthesis_bundle({"source_state": list(source_state), "sources": sources})
    final = finalize_proof({**lifecycle, "current_source_state": list(source_state), "sources": sources})
    request_path, capture_path, output_path = (tmp_path / name for name in ("final-request.json", "capture.json", "final-result.json"))
    request_path.write_text(json.dumps({**lifecycle, "sources": sources}), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    capsys.readouterr()
    assert main(["finalize-proof", "--input", str(request_path), "--current-capture", str(capture_path), "--output", str(output_path)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["graph_proof_status"] == "complete"
    assert receipt["repository_validation_status"] == validation_status
    assert receipt["repository_readiness"] == ("ready" if validation_status == "passed" else "not-ready")
    assert receipt["summary"]["planned_nodes"] == len(plan.actual_worker_nodes)

    lifecycle_path = proof_store / "lifecycle.json"
    dispatch_path = proof_store / "dispatches.json"
    capture_path = proof_store / "capture.json"
    final_path = proof_store / "final-from-journal.json"
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    dispatch_path.write_text(json.dumps(dispatch_set), encoding="utf-8")
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    finalize_result = main(
        [
            "finalize-proof",
            "--input",
            str(lifecycle_path),
            "--dispatches",
            str(dispatch_path),
            "--journal",
            str(journal),
            "--current-capture",
            str(capture_path),
            "--output",
            str(final_path),
        ]
    )

    assert any(record["mode"] == "independent-review" for record in bundle["records"])
    assert ready["complete"] is True
    validator_events = [event for event in events if event["evidence"]["evidence_id"].startswith("validation:")]
    assert validator_events
    assert all(event["status"] == "accepted" and event["evidence"]["evidence_status"] == validation_status for event in validator_events)
    assert final["repository_validation_status"] == validation_status
    assert final["graph_proof_status"] == "complete"
    assert final["repository_readiness"] == ("ready" if validation_status == "passed" else "not-ready")
    for unit in plan.coalesced_validation_units:
        evidence_id = f"validation:{unit.node_id}"
        assert final["proof"]["planned_node_evidence"].count((unit.node_id, evidence_id)) == 1
        assert final["proof"]["accepted_validation_evidence_ids"].count(evidence_id) == 1
        for requirement_id in unit.requirement_ids:
            assert final["proof"]["validation_requirement_evidence"].count((requirement_id, evidence_id)) == 1
    assert finalize_result == 0
    journal_proof = json.loads(final_path.read_text(encoding="utf-8"))
    assert journal_proof["graph_proof_status"] == "complete"
    assert journal_proof["repository_validation_status"] == validation_status
    assert journal_proof["repository_readiness"] == final["repository_readiness"]

    stale_id = validator_events[0]["evidence"]["evidence_id"]
    stale = finalize_proof({**lifecycle, "current_source_state": list(source_state), "sources": sources, "stale_evidence_ids": [stale_id]})
    assert stale["graph_proof_status"] == "incomplete"
    assert stale_id not in stale["proof"]["accepted_validation_evidence_ids"]


def test_journal_and_next_ready_cli_use_persisted_artifacts(tmp_path: Path) -> None:
    plan = _sparse_plan()
    lifecycle_document = {
        "current_source_state": ["scope", "worktree", "repository"],
        "plan": _json_plan(plan),
        "source_state": ["scope", "worktree", "repository"],
    }
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    lifecycle_path = tmp_path / "lifecycle.json"
    dispatch_path = tmp_path / "dispatches.json"
    journal_path = tmp_path / "execution.jsonl"
    ready_path = tmp_path / "ready.json"
    capture_path = tmp_path / "capture.json"
    lifecycle_path.write_text(json.dumps(lifecycle_document), encoding="utf-8")
    dispatch_path.write_text(json.dumps(dispatch_set), encoding="utf-8")
    capture_path.write_text(
        json.dumps({"captured_worktree_fingerprint": "worktree", "repository_state_fingerprint": "repository", "scope_fingerprint": "scope"}), encoding="utf-8"
    )
    started = next(node.node_id for node in plan.actual_worker_nodes if not node.predecessors)

    assert main(["journal-append", "--input", str(lifecycle_path), "--journal", str(journal_path), "--node-id", started, "--status", "in-flight"]) == 0
    assert (
        main(
            [
                "next-ready",
                "--input",
                str(lifecycle_path),
                "--journal",
                str(journal_path),
                "--dispatches",
                str(dispatch_path),
                "--current-capture",
                str(capture_path),
                "--output",
                str(ready_path),
            ]
        )
        == 0
    )
    ready = json.loads(ready_path.read_text(encoding="utf-8"))
    assert started not in ready["ready_node_ids"]
    assert ready["journal"]["event_count"] == 1
    assert (
        main(
            [
                "next-ready",
                "--input",
                str(lifecycle_path),
                "--journal",
                str(journal_path),
                "--dispatches",
                str(dispatch_path),
                "--current-capture",
                str(capture_path),
                "--output-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    generated = json.loads(next(tmp_path.glob("next-ready.000001.*.json")).read_text(encoding="utf-8"))
    assert generated["output_generation"] == 1


def test_diagnostic_synthesis_cannot_hide_predecessor_findings_from_final_proof(tmp_path: Path) -> None:
    finding = {
        "severity": "P1",
        "location": f"{STATE_FIXTURE}:1",
        "summary": "An invalid transition remains",
        "evidence": "The transition loses its required state.",
        "remediation": "Preserve the state invariant.",
    }
    plan, sources = _compile_materialized_evidence(tmp_path, audit_findings=[finding])
    final = finalize_proof(
        {
            "plan": _json_plan(plan),
            "sources": sources,
            "source_state": ["scope", "worktree", "repository"],
            "current_source_state": ["scope", "worktree", "repository"],
        }
    )
    assert final["status"] == "incomplete"
    assert final["repository_validation_status"] == "passed"
    assert final["repository_readiness"] == "blocked"
    assert any("preserve every source finding" in blocker for blocker in final["blockers"])


def test_isolated_validator_identity_reconciles_multiple_audit_references(tmp_path: Path) -> None:
    isolation_root = tmp_path / "isolated-validator"
    working_directory = isolation_root / "repository-copy"
    working_directory.mkdir(parents=True)
    plan = _sparse_plan()
    unit = replace(
        plan.coalesced_validation_units[0],
        environment="isolated repository replica",
        isolation_root=str(isolation_root),
        requires_isolation=True,
        working_directories=(str(working_directory),),
    )
    isolated_plan = replace(plan, coalesced_validation_units=(unit,))

    isolated_plan, sources = _compile_materialized_evidence(tmp_path / "evidence", plan=isolated_plan, reference_planned_validation=True)
    final = finalize_proof(
        {
            "current_source_state": ["scope", "worktree", "repository"],
            "plan": _json_plan(isolated_plan),
            "source_state": ["scope", "worktree", "repository"],
            "sources": sources,
        }
    )

    reconciled = [item for item in final["validation_reconciliation"]["requirements"] if item["requirement_id"] == "baseline-validation"]
    assert final["status"] == "complete", final["blockers"]
    assert len(reconciled) == 2
    assert {item["resolution"] for item in reconciled} == {"planned"}
    assert {item["validation_unit_id"] for item in reconciled} == {unit.node_id}
    assert len({item["requirement"]["reason"] for item in reconciled}) == 2
    assert {item["requirement"]["planned_validation_digest"] for item in reconciled} == {_planned_validation_digest(unit)}


@pytest.mark.parametrize("conflict", ["digest", "restatement"])
def test_compile_review_rejects_conflicting_planned_validation_identity(tmp_path: Path, conflict: str) -> None:
    plan = _sparse_plan()
    materialized = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    dispatch = next(entry["dispatch"] for entry in materialized["dispatches"] if entry["dispatch"].get("mode") == "audit")
    dispatch.update({"after_state": dispatch["source_state"], "before_state": dispatch["source_state"]})
    planned = dispatch["command_policy"]["planned_validation_units"][0]
    if conflict == "digest":
        requirement = {
            "expected_evidence": "planned validation passes",
            "owner": dispatch["skill_id"],
            "planned_validation_digest": "sha256:" + "0" * 64,
            "reason": "audit confirms the planned need",
            "requirement_id": planned["requirement_ids"][0],
        }
        expected = "planned validation digest conflicts"
    else:
        identity = json.loads(Path(planned["execution_identity_reference"]["path"]).read_bytes())
        requirement = {
            "commands": identity["commands"],
            "dependency_policy": identity["dependency_policy"],
            "environment": identity["environment"],
            "expected_evidence": "planned validation passes",
            "owner": dispatch["skill_id"],
            "reason": "audit restates the planned need incorrectly",
            "requirement_id": planned["requirement_ids"][0],
            "working_directory": str(tmp_path / "different-live-root"),
        }
        expected = "restates a conflicting planned validation identity"
    payload = {
        "changes": [],
        "command_policy_attested": True,
        "commands_executed": [],
        "files_inspected": dispatch["owned_paths"],
        "findings": [],
        "handoffs": [],
        "limitations": [],
        "nearby_contract_owners": list(dispatch.get("required_read_paths", [])),
        "scope_limitations": [],
        "status": "no-findings",
        "validation_requirements": [requirement],
    }

    with pytest.raises(ValueError, match=expected):
        compile_review({"dispatch": dispatch, "payload": payload})


def test_late_validation_quality_gate_rejects_incomplete_benchmark_and_post_remediation_evidence(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "Cargo.toml").write_text('[[bench]]\nname = "exact"\nrequired-features = ["proptest"]\n', encoding="utf-8")
    (repository / "justfile").write_text("bench-exact:\n    cargo bench --bench exact --features proptest\n", encoding="utf-8")
    requirement = ValidationRequirement(
        requirement_id="rust.bench.exact",
        source_state=("scope", "worktree", "repository"),
        commands=("cargo bench --bench exact",),
        working_directories=(str(repository),),
        environment="captured repository",
        toolchain="stable Rust",
        features=(),
        platform="current platform",
        artifact_owner="review-validator",
        mutation_lock="validation-only",
        expected_evidence="benchmark passes after remediation",
    )

    blockers = _late_validation_quality_blockers(requirement, repository_root=repository, authorization="review-only")

    assert any("missing required features: proptest" in blocker for blocker in blockers)
    assert any("canonical recipe just bench-exact" in blocker for blocker in blockers)
    assert any("post-remediation evidence" in blocker for blocker in blockers)
    canonical = replace(
        requirement, commands=("just bench-exact",), canonical_recipe="just bench-exact", expected_evidence="benchmark records current captured behavior"
    )
    assert _late_validation_quality_blockers(canonical, repository_root=repository, authorization="review-only") == ()

    toolchain_prefixed = replace(
        requirement, commands=("cargo +nightly -vv --config net.retry=2 bench --bench exact",), expected_evidence="benchmark records current captured behavior"
    )
    toolchain_blockers = _late_validation_quality_blockers(toolchain_prefixed, repository_root=repository, authorization="review-only")
    assert any("missing required features: proptest" in blocker for blocker in toolchain_blockers)
    assert any("canonical recipe just bench-exact" in blocker for blocker in toolchain_blockers)

    for command in ("cargo bench -F proptest --bench exact",):
        noncanonical = replace(requirement, commands=(command,), expected_evidence="benchmark records current captured behavior")
        blockers = _late_validation_quality_blockers(noncanonical, repository_root=repository, authorization="review-only")
        assert not any("missing required features" in blocker for blocker in blockers)
        assert any("canonical recipe just bench-exact" in blocker for blocker in blockers)

    wider = replace(requirement, commands=("cargo --locked bench --all-features --bench exact",), expected_evidence="current captured behavior")
    assert _late_validation_quality_blockers(wider, repository_root=repository, authorization="review-only") == ()

    harness_only = replace(
        requirement,
        commands=("cargo bench --bench exact -- --features proptest --all-features",),
        expected_evidence="benchmark records current captured behavior",
    )
    harness_blockers = _late_validation_quality_blockers(harness_only, repository_root=repository, authorization="review-only")
    assert any("missing required features: proptest" in blocker for blocker in harness_blockers)


def _bound_late_validation_fixture(
    tmp_path: Path, *, compatible: bool = False
) -> tuple[GraphPlan, list[dict[str, str]], dict[str, Any], Path, Path, Path, dict[str, Any]]:
    """Bind later validation requirements to their reporting nodes for a reconciliation request."""
    late_by_node = {
        node: [
            {
                **_late_validation_requirement(),
                "requirement_id": "ubuntu-ci",
                "commands": ["just ci"],
                "environment": "GitHub Actions Ubuntu" if compatible or node == "audit-001" else "GitHub-hosted Ubuntu, pinned tooling",
                "reason": f"Native CI requested by {node}",
                "expected_evidence": f"Exact-source success and logs requested by {node}",
            }
        ]
        for node in ("audit-001", "audit-002")
    }
    plan, sources, lifecycle, dispatch_path, capture_path, journal = _late_validation_fixture(tmp_path, late_requirements_by_node=late_by_node)
    records = [json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"] for source in sources]
    discoveries = _validation_reconciliation(plan, records)["requirements"]
    additions = []
    bindings = []
    for discovery in discoveries:
        requirement = discovery["requirement"]
        alias = f"{requirement['requirement_id']}.{discovery['originating_evidence_id'].removeprefix('review:')}"
        additions.append(
            {
                **_late_validation_plan(),
                "requirement_id": alias,
                "commands": requirement["commands"],
                "working_directories": [requirement["working_directory"]],
                "environment": requirement["environment"],
                "selection_reason": requirement["reason"],
                "expected_evidence": requirement["expected_evidence"],
            }
        )
        bindings.append(
            {key: discovery[key] for key in ("originating_evidence_id", "requirement_id", "requirement_digest")} | {"planned_requirement_id": alias}
        )
    request = {**lifecycle, "artifact_store": str(tmp_path / "revision"), "validation_requirements": additions, "validation_requirement_bindings": bindings}
    return plan, sources, lifecycle, dispatch_path, capture_path, journal, request


@pytest.mark.parametrize("compatible", [False, True])
def test_late_validation_requirement_bindings_preserve_colliding_origins_and_immutable_evidence(tmp_path: Path, compatible: bool) -> None:
    """Give separate audits the same requirement ID and verify that finalization can trace each obligation to its original bytes."""
    plan, sources, lifecycle, dispatch_path, capture_path, journal, request = _bound_late_validation_fixture(tmp_path, compatible=compatible)
    original_bytes = {path: path.read_bytes() for path in (tmp_path / "original").rglob("*") if path.is_file()}
    original_bytes.update({path: path.read_bytes() for path in (journal, dispatch_path, capture_path)})
    request_path, result_path = tmp_path / "request.json", tmp_path / "result.json"
    request_path.write_text(json.dumps(request))
    assert (
        main(
            [
                "reconcile-validation-requirements",
                "--input",
                str(request_path),
                "--dispatches",
                str(dispatch_path),
                "--journal",
                str(journal),
                "--current-capture",
                str(capture_path),
                "--output",
                str(result_path),
            ]
        )
        == 0
    )
    result = json.loads(result_path.read_bytes())
    assert result["status"] == "expanded"
    revised_lifecycle = result["lifecycle_input"]
    revised_plan = _graph_plan(revised_lifecycle["plan"])
    aliases = {binding["planned_requirement_id"] for binding in request["validation_requirement_bindings"]}
    added_units = [unit for unit in revised_plan.coalesced_validation_units if aliases.intersection(unit.requirement_ids)]
    assert len(added_units) == (1 if compatible else 2)
    assert {requirement_id for unit in added_units for requirement_id in unit.requirement_ids} == aliases
    reconciled = result["validation_reconciliation"]["requirements"]
    assert {row["requirement_id"] for row in reconciled} == {"ubuntu-ci"}
    assert {row["originating_evidence_id"] for row in reconciled} == {"review:audit-001", "review:audit-002"}
    assert {row["resolution"] for row in reconciled} == {"planned"}
    assert {row["planned_requirement_id"] for row in reconciled} == aliases
    for row in reconciled:
        binding = next(item for item in request["validation_requirement_bindings"] if item["originating_evidence_id"] == row["originating_evidence_id"])
        assert row["requirement_digest"] == binding["requirement_digest"]
        original = json.loads(Path(_source_by_node(sources)[row["originating_evidence_id"].removeprefix("review:")]["metadata_path"]).read_bytes())
        assert row["requirement"] == original["normalized_record"]["validation_requirements"][0]
        unit = next(unit for unit in added_units if unit.node_id == row["validation_unit_id"])
        assert unit.environment == row["requirement"]["environment"]
    assert {node.node_id for node in plan.actual_worker_nodes if node.mode != "synthesis"} <= set(result["retained_node_ids"])
    assert revised_lifecycle["source_state"] == lifecycle["source_state"]
    revised_dispatches = json.loads(Path(result["dispatches_path"]).read_bytes())
    revised_journal = Path(result["journal_path"])
    validators = [entry for entry in revised_dispatches["dispatches"] if entry["node_id"] in {unit.node_id for unit in added_units}]
    for entry in validators[:-1]:
        _compile_repair_fixture_entry(entry, revised_lifecycle, revised_journal)
    incomplete_path = tmp_path / "incomplete.json"
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                str(capture_path),
                "--output",
                str(incomplete_path),
            ]
        )
        == 2
    )
    assert json.loads(incomplete_path.read_bytes())["repository_validation_status"] == "incomplete"
    _compile_repair_fixture_entry(validators[-1], revised_lifecycle, revised_journal)
    for entry in revised_dispatches["dispatches"]:
        if entry["dispatch"]["mode"] == "synthesis":
            _compile_repair_fixture_entry(entry, revised_lifecycle, revised_journal)
    final_path = tmp_path / "final.json"
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                str(capture_path),
                "--output",
                str(final_path),
            ]
        )
        == 0
    )
    final = json.loads(final_path.read_bytes())
    assert final["status"] == "complete", final["blockers"]
    assert final["repository_validation_status"] == "passed"
    assert all(path.read_bytes() == content for path, content in original_bytes.items())


@pytest.mark.parametrize("tamper", ["origin", "digest", "alias", "duplicate", "environment", "shared-alias", "missing-bindings", "duplicate-planned-id"])
def test_late_validation_requirement_bindings_reject_unbound_ambiguous_and_changed_contracts(tmp_path: Path, tamper: str) -> None:
    _plan, _sources, _lifecycle, dispatch_path, capture_path, journal, request = _bound_late_validation_fixture(tmp_path)
    if tamper == "origin":
        request["validation_requirement_bindings"][0]["originating_evidence_id"] = "review:unknown"
    elif tamper == "digest":
        request["validation_requirement_bindings"][0]["requirement_digest"] = "sha256:" + "0" * 64
    elif tamper == "alias":
        request["validation_requirement_bindings"][0]["planned_requirement_id"] = "missing-alias"
    elif tamper == "duplicate":
        duplicate = {**request["validation_requirement_bindings"][0], "planned_requirement_id": request["validation_requirements"][1]["requirement_id"]}
        request["validation_requirement_bindings"].append(duplicate)
    elif tamper == "environment":
        request["validation_requirements"][0]["environment"] = "Ubuntu with a differently described environment"
    elif tamper == "shared-alias":
        request["validation_requirement_bindings"][1]["planned_requirement_id"] = request["validation_requirements"][0]["requirement_id"]
        request["validation_requirements"].pop()
    elif tamper == "missing-bindings":
        request.pop("validation_requirement_bindings")
    else:
        for requirement in request["validation_requirements"]:
            requirement["requirement_id"] = "ubuntu-ci"
        for binding in request["validation_requirement_bindings"]:
            binding["planned_requirement_id"] = "ubuntu-ci"
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request))
    assert (
        main(
            [
                "reconcile-validation-requirements",
                "--input",
                str(request_path),
                "--dispatches",
                str(dispatch_path),
                "--journal",
                str(journal),
                "--current-capture",
                str(capture_path),
                "--output",
                str(tmp_path / "rejected.json"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "revision").exists()


def test_validation_requirement_bindings_can_share_one_exact_existing_execution(tmp_path: Path) -> None:
    plan, sources, lifecycle, _dispatch_path, _capture_path, _journal, request = _bound_late_validation_fixture(tmp_path, compatible=True)
    records = [json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"] for source in sources]
    expanded = _expanded_validation_plan(request, plan, records, SKILL_ROOT.parents[2], authorization="review-only")
    alias = request["validation_requirements"][0]["requirement_id"]
    bindings = [dict(item, planned_requirement_id=alias) for item in request["validation_requirement_bindings"]]
    one_request = {**lifecycle, "validation_requirements": [request["validation_requirements"][0]], "validation_requirement_bindings": bindings}
    one_plan = _expanded_validation_plan(one_request, plan, records, SKILL_ROOT.parents[2], authorization="review-only")
    assert len(one_plan.coalesced_validation_units) == len(plan.coalesced_validation_units) + 1
    assert {row["validation_unit_id"] for row in _validation_reconciliation(one_plan, records)["requirements"]} == {
        one_plan.coalesced_validation_units[-1].node_id
    }
    # An unchanged binding retry is idempotent; replacing its origin target is forbidden.
    assert (
        _expanded_validation_plan(
            {"source_state": lifecycle["source_state"], "validation_requirement_bindings": bindings},
            one_plan,
            records,
            SKILL_ROOT.parents[2],
            authorization="review-only",
        )
        == one_plan
    )
    changed = {**one_request, "validation_requirements": [], "validation_requirement_bindings": request["validation_requirement_bindings"]}
    with pytest.raises(ValueError, match="cannot replace an existing origin binding"):
        _expanded_validation_plan(changed, one_plan, records, SKILL_ROOT.parents[2], authorization="review-only")
    assert expanded.validation_requirement_bindings


def test_expansion_publishes_the_verified_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _plan, _sources, lifecycle, dispatch_path, capture_path, journal = _late_validation_fixture(tmp_path)
    request = {**lifecycle, "artifact_store": str(tmp_path / "revision"), "validation_requirements": [_late_validation_plan()]}
    original = capture_path.read_bytes()
    expand = runtime._expanded_validation_plan

    def change_after_check(*args: Any, **kwargs: Any) -> GraphPlan:
        expanded = expand(*args, **kwargs)
        capture_path.unlink()
        capture_path.write_bytes(b"{}")
        return expanded

    monkeypatch.setattr(runtime, "_expanded_validation_plan", change_after_check)
    args = Namespace(journal=journal, dispatches=dispatch_path, current_capture=capture_path)
    result = runtime.reconcile_validation_requirements(request, args)
    assert Path(result["current_capture_path"]).read_bytes() == original


@pytest.mark.parametrize("exclude", [False, True])
def test_late_validation_blocks_readiness_and_finalization_then_expands_without_replaying_ci(tmp_path: Path, exclude: bool) -> None:
    """Resolve an audit-discovered build check and verify that the earlier CI evidence remains byte-for-byte intact."""
    plan, sources, lifecycle, dispatch_path, capture_path, journal = _late_validation_fixture(tmp_path)
    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=tuple(lifecycle["source_state"]))
    ready = next_ready_nodes(
        {**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=json.loads(dispatch_path.read_text())
    )
    assert ready["ready_node_ids"] == []
    assert any("python.build.isolated-artifacts" in blocker for blocker in ready["blockers"])
    # Even precompiled, otherwise complete syntheses must not conceal this gap.
    premature = finalize_proof({**lifecycle, "current_source_state": lifecycle["source_state"], "sources": sources})
    assert premature["status"] == "incomplete"
    assert premature["repository_validation_status"] == "incomplete"
    assert any("python.build.isolated-artifacts" in blocker for blocker in premature["blockers"])
    original_bytes = {
        path: path.read_bytes()
        for path in [journal, dispatch_path, *(Path(source[field]) for source in sources for field in ("artifact_path", "metadata_path"))]
    }
    discovery = ready["validation_reconciliation"]["requirements"][0]
    assert discovery["resolution"] == "requires-expansion"
    request = {**lifecycle, "artifact_store": str(tmp_path / "revision")}
    if exclude:
        request["user_exclusions"] = [
            {key: discovery[key] for key in ("originating_evidence_id", "requirement_id", "requirement_digest")}
            | {"reason": "user explicitly excludes clean-install coverage"}
        ]
    else:
        request["validation_requirements"] = [_late_validation_plan()]
    input_path = tmp_path / "expand.json"
    input_path.write_text(json.dumps(request), encoding="utf-8")
    output_path = tmp_path / "expanded.json"
    assert (
        main(
            [
                "reconcile-validation-requirements",
                "--input",
                str(input_path),
                "--journal",
                str(journal),
                "--dispatches",
                str(dispatch_path),
                "--current-capture",
                str(capture_path),
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    result = json.loads(output_path.read_text())
    assert result["status"] == "expanded"
    assert result["source_state"] == lifecycle["source_state"]
    revised_lifecycle = result["lifecycle_input"]
    revised_plan = _graph_plan(revised_lifecycle["plan"])
    revised_dispatches = json.loads(Path(result["dispatches_path"]).read_text())
    _prepare_all_fixture_timing(revised_dispatches)
    revised_journal = Path(result["journal_path"])
    revised_events, _state, _head = read_execution_journal(revised_journal, plan=revised_plan, source_state=tuple(lifecycle["source_state"]))
    ready = next_ready_nodes(
        {**revised_lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=revised_events, dispatch_set=revised_dispatches
    )
    old_validators = {node.node_id for node in plan.actual_worker_nodes if node.mode == "validation"}
    assert old_validators <= set(result["retained_node_ids"])
    assert not old_validators & set(ready["ready_node_ids"])
    if not exclude:
        assert len(ready["ready_node_ids"]) == 1
        assert next(node for node in revised_plan.actual_worker_nodes if node.node_id == ready["ready_node_ids"][0]).mode == "validation"
    for entry in revised_dispatches["dispatches"]:
        if entry["node_id"] not in result["retained_node_ids"]:
            _compile_repair_fixture_entry(entry, revised_lifecycle, revised_journal)
    final_path = tmp_path / "final.json"
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                str(revised_journal),
                "--current-capture",
                str(capture_path),
                "--output",
                str(final_path),
            ]
        )
        == 0
    )
    final = json.loads(final_path.read_text())
    assert final["status"] == "complete"
    assert final["validation_reconciliation"]["requirements"][0]["resolution"] == ("user-excluded" if exclude else "planned")
    assert all(path.read_bytes() == content for path, content in original_bytes.items())


@pytest.mark.parametrize("tamper", ["commands", "environment", "source", "exclusion", "capacity"])
def test_late_validation_expansion_rejects_wrong_identity_or_active_workers(tmp_path: Path, tamper: str) -> None:
    plan, _sources, lifecycle, dispatch_path, capture_path, journal = _late_validation_fixture(tmp_path)
    requirement = _late_validation_plan()
    late = _late_validation_requirement()
    request = {**lifecycle, "artifact_store": str(tmp_path / "revision"), "validation_requirements": [requirement]}
    if tamper == "commands":
        requirement["commands"] = ["true"]
    elif tamper == "environment":
        requirement["environment"] = "CI environment"
    elif tamper == "source":
        requirement["source_state"] = ["changed", "worktree", "repository"]
    elif tamper == "exclusion":
        request["validation_requirements"] = []
        request["user_exclusions"] = [
            {
                "originating_evidence_id": "review:audit-001",
                "requirement_id": late["requirement_id"],
                "requirement_digest": "sha256:" + "0" * 64,
                "reason": "unbound exclusion",
            }
        ]
    else:
        synthesis = next(node for node in plan.actual_worker_nodes if node.mode == "synthesis")
        append_journal_event(journal, lifecycle, JournalEventRequest(synthesis.node_id, "in-flight"))
    input_path = tmp_path / "request.json"
    input_path.write_text(json.dumps(request), encoding="utf-8")
    assert (
        main(
            [
                "reconcile-validation-requirements",
                "--input",
                str(input_path),
                "--journal",
                str(journal),
                "--dispatches",
                str(dispatch_path),
                "--current-capture",
                str(capture_path),
                "--output",
                str(tmp_path / "output.json"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "revision").exists()


def test_bundle_only_synthesis_persists_and_compiles_without_reading_source(tmp_path: Path) -> None:
    plan, _sources = _compile_materialized_evidence(tmp_path)
    entry = json.loads((tmp_path / "rust-synthesis.worker-input.json").read_bytes())
    assert entry["dispatch"]["owned_paths"] == []
    payload = {
        "status": "no-findings",
        "commands_executed": [],
        "command_policy_attested": True,
        "files_inspected": [],
        "nearby_contract_owners": [],
        "findings": [],
        "validation_requirements": [],
        "handoffs": [],
        "changes": [],
        "limitations": [],
        "scope_limitations": [],
    }
    payload = _typed_synthesis_payload(entry["dispatch"], payload, plan)
    _publish_worker_bytes(entry, json.dumps(payload).encode())
    dispatch = {**entry["dispatch"], "before_state": entry["dispatch"]["source_state"], "after_state": entry["dispatch"]["source_state"]}
    content, metadata = compile_review({"dispatch": dispatch, "payload": json.loads(Path(entry["worker_payload_path"]).read_text())})
    assert metadata["normalized_record"]["files_inspected"] == []
    assert metadata["evidence"]["predecessor_evidence_ids"] == tuple(dispatch["predecessor_evidence_ids"])
    assert b"bundle-only synthesis" in content


def test_synthesis_bundle_binds_compact_routing_and_validation_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, sources = _compile_materialized_evidence(tmp_path)
    reconciled_review_ids: list[str] = []

    def reconcile_reviews(
        plan: GraphPlan, records: dict[str, dict[str, Any]], review_ids: tuple[str, ...]
    ) -> tuple[list[dict[str, Any]], tuple[str, ...], tuple[str, ...]]:
        """Record exactly which review IDs reach the real handoff reconciliation."""
        reconciled_review_ids.extend(review_ids)
        return _reconciled_handoffs(plan, records, review_ids)

    monkeypatch.setattr("review_graph_runtime._reconciled_handoffs", reconcile_reviews)
    bundle = build_synthesis_bundle({"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"], "sources": sources})
    assert {record["record_type"] for record in bundle["records"]} == {"review", "validation"}
    assert reconciled_review_ids == [record["evidence_id"] for record in bundle["records"] if record["record_type"] == "review"]
    context = bundle["plan_context"]
    assert context["consulted_routers"] == list(plan.consulted_routers)
    assert context["routing_catalog_closed"]
    assert context["requirement_to_node"] == [list(item) for item in plan.requirement_to_node]
    assert context["validation_evidence_mapping"] == [asdict(item) for item in plan.validation_evidence_mapping]
    assert context["handoff_reconciliation"]["unresolved_handoff_ids"] == []
    assert context["routing_exceptions"] == []
    assert sum(context["routing_counts"].values()) == len(plan.routing_decisions)
    changed = replace(plan, routing_completion_blockers=("newly deferred coverage",))
    changed_bundle = build_synthesis_bundle({"plan": _json_plan(changed), "source_state": bundle["source_state"], "sources": sources})
    assert changed_bundle["records"] == bundle["records"]
    assert changed_bundle["bundle_digest"] != bundle["bundle_digest"]


def test_schedule_rejects_incomplete_bootstrap_before_creating_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = tmp_path / "bootstrap.json"
    bundle.write_text('{"lifecycle_input":{}}')
    args = [word for flag in ("journal", "dispatches", "current-capture", "output") for word in (f"--{flag}", str(tmp_path / flag))]
    assert main(["schedule-ready", "--input", str(bundle), *args]) == 2
    assert "materialization_input" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [bundle]


def test_plan_digest_survives_current_format_round_trip() -> None:
    plan = _sparse_plan()
    assert graph_plan_digest(_graph_plan(_json_plan(plan))) == graph_plan_digest(plan) == digest_json(asdict(plan))


@pytest.mark.parametrize(("damage", "diagnostic"), [("duplicate", "IDs must be unique"), ("dangling", "missing predecessors"), ("cycle", "dependency cycle")])
def test_materialization_requires_a_closed_worker_dag_before_writing(tmp_path: Path, damage: str, diagnostic: str) -> None:
    store = tmp_path / "proof"
    plan = _sparse_plan()
    request = _worker_input_document(store, plan)
    workers = request["plan"]["actual_worker_nodes"]
    synthesis = next(node for node in workers if node["mode"] == "synthesis")
    if damage == "duplicate":
        workers.append(synthesis)
    elif damage == "dangling":
        synthesis["predecessors"].append("absent-worker")
    else:
        predecessor = next(node for node in workers if node["node_id"] == synthesis["predecessors"][0])
        predecessor["predecessors"].append(synthesis["node_id"])
    with pytest.raises(ValueError, match=diagnostic):
        materialize_dispatches(request)
    assert not store.exists()
    restored = materialize_dispatches(_worker_input_document(store, plan))
    assert [entry["node_id"] for entry in restored["dispatches"]] == [node.node_id for node in plan.actual_worker_nodes]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("requirement_to_node", ["ab"]),
        ("requirement_to_node", [{"a": 1, "b": 2}]),
        ("captured_path_line_bounds", [["src.py", True]]),
        ("captured_path_line_bounds", [["src.py", -1]]),
    ],
)
def test_restored_plan_rejects_malformed_pairs(field: str, value: object) -> None:
    saved = {**_json_plan(_sparse_plan()), field: value}
    with pytest.raises(ValueError, match=field):
        _graph_plan(saved)


@pytest.mark.parametrize(
    ("field", "value"),
    [("required", "false"), ("baseline", 1), ("requires_isolation", 0), ("requirement_plans", [["id", {}, "reason", "mutation", "proof", "1s", None]])],
)
def test_restored_validation_unit_rejects_malformed_policy(field: str, value: object) -> None:
    saved = _json_plan(_sparse_plan())
    units = cast("list[dict[str, Any]]", saved["coalesced_validation_units"])
    units[0][field] = value
    with pytest.raises(ValueError, match=field):
        _graph_plan(saved)


def test_saved_plan_without_python_example_inventory_requires_restart() -> None:
    saved = _json_plan(_sparse_plan())
    del saved["captured_python_example_paths"]
    with pytest.raises(ValueError, match="restart"):
        _graph_plan(saved)


def test_validation_requirement_binding_is_preserved_and_digest_bound() -> None:
    plan = _sparse_plan()
    binding = ValidationRequirementBinding("review:audit-001", "logical-check", "sha256:" + "1" * 64, plan.coalesced_validation_units[0].requirement_ids[0])
    bound_plan = replace(plan, validation_requirement_bindings=(binding,))
    assert graph_plan_digest(bound_plan) != graph_plan_digest(plan)
    assert _graph_plan(_json_plan(bound_plan)).validation_requirement_bindings == (binding,)


def test_plan_digest_binds_path_inventory_and_python_examples() -> None:
    plan = _sparse_plan()
    assert plan.captured_path_inventory
    assert graph_plan_digest(replace(plan, captured_path_inventory={})) != graph_plan_digest(plan)
    with_example = replace(plan, captured_python_example_paths=("README.md",))
    assert graph_plan_digest(with_example) != graph_plan_digest(plan)
    assert _graph_plan(_json_plan(with_example)) == with_example


def test_validation_requirement_bindings_reject_ambiguous_persisted_origins() -> None:
    plan = _sparse_plan()
    binding = ValidationRequirementBinding("review:audit-001", "logical-check", "sha256:" + "1" * 64, plan.coalesced_validation_units[0].requirement_ids[0])
    ambiguous = replace(plan, validation_requirement_bindings=(binding, binding))
    with pytest.raises(ValueError, match="binding origins must be unique"):
        _graph_plan(_json_plan(ambiguous))
    with pytest.raises(ValueError, match="binding origins must be unique"):
        _validation_reconciliation(ambiguous, [])
    with pytest.raises(ValueError, match="unknown planned requirement"):
        _graph_plan(_json_plan(replace(plan, validation_requirement_bindings=(replace(binding, planned_requirement_id="missing"),))))


def test_plan_digest_retains_nonempty_reuse_fields(tmp_path: Path) -> None:
    request, _entry, _source = _mutation_with_audit_source(tmp_path)
    result = advance_after_mutation(request)
    plan = _graph_plan(json.loads(json.dumps(result["new_plan"])))
    expected = digest_json(asdict(plan))
    assert plan.audit_reuse_transitions
    assert plan.reuse_source_snapshots
    assert graph_plan_digest(plan) == expected
    history = ControlReference(str(tmp_path / "delivery-history.json"), "sha256:" + "a" * 64)
    assert graph_plan_digest(replace(plan, delivery_history=(history,))) != expected
    assert graph_plan_digest(replace(plan, audit_reuse_transitions=())) != expected
    assert graph_plan_digest(replace(plan, reuse_source_snapshots=())) != expected
    with_history = replace(plan, review_lifecycle=replace(plan.review_lifecycle, interleaved_repair_epochs=(1,)))
    assert graph_plan_digest(with_history) != expected


@pytest.mark.parametrize("short", [False, True])
def test_partial_continuation_write_allows_identical_repair_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, short: bool) -> None:
    request = _mutation_request(tmp_path)
    with monkeypatch.context() as patch:
        interrupted = _interrupt_recovery_write(patch, "result", "dispatches.json", short=short)
        with pytest.raises(OSError, match=r"short write|injected interrupted"):
            advance_after_mutation(request)
    (partial_write,) = interrupted
    assert not partial_write.exists()
    destination = partial_write.parent / "dispatches.json"
    assert not destination.exists()
    lifecycle = destination.with_name("lifecycle.json")
    original = lifecycle.read_bytes()
    result = advance_after_mutation(request)
    assert Path(result["dispatches_path"]) == destination
    assert json.loads(destination.read_bytes()) == result["dispatch_set"]
    assert lifecycle.read_bytes() == original
    with pytest.raises(ValueError, match="non-identical"):
        _write_bytes_once(lifecycle, b"conflicting continuation")
    assert lifecycle.read_bytes() == original


def test_repair_explains_conservative_nonreuse_and_emits_continuation_files(tmp_path: Path) -> None:
    request, entry, source = _mutation_with_audit_source(tmp_path, limitations=("Validation was limited to the current platform.",))
    original = {Path(path): Path(path).read_bytes() for path in source.values()}
    result = advance_after_mutation(request)
    decision = next(item for item in result["reuse_decisions"] if item["node_id"] == entry["node_id"])
    assert decision["disposition"] == "not-reused"
    assert decision["reason_code"] == "unclassified-limitations"
    assert result["preserved_evidence"] == []
    assert result["reused_evidence_ids"] == []
    assert entry["dispatch"]["evidence_id"] in result["stale_evidence_ids"]
    assert all(path.read_bytes() == content for path, content in original.items())
    assert json.loads(Path(result["lifecycle_input_path"]).read_text())["source_state"] == result["new_source_state"]
    ready_path = tmp_path / "ready-after-repair.json"
    assert (
        main(
            [
                "next-ready",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                result["capture_path"],
                "--output",
                str(ready_path),
            ]
        )
        == 0
    )
    assert json.loads(ready_path.read_text())["ready_node_ids"]


def test_journal_and_dispatches_reject_a_stale_routing_digest(tmp_path: Path) -> None:
    lifecycle, dispatches, paths = _continuation_fixture(tmp_path)
    plan = _graph_plan(lifecycle["plan"])
    node = next(node for node in plan.actual_worker_nodes if not node.predecessors)
    append_journal_event(paths["journal"], lifecycle, JournalEventRequest(node.node_id, "in-flight"))
    changed = replace(plan, routing_completion_blockers=("new blocker",))
    with pytest.raises(ValueError, match="journal event 1 belongs to a different plan"):
        read_execution_journal(paths["journal"], plan=changed, source_state=tuple(lifecycle["source_state"]))
    current = {**lifecycle, "plan": _json_plan(changed), "current_source_state": lifecycle["source_state"]}
    with pytest.raises(ValueError, match="dispatch set belongs to a different plan"):
        next_ready_nodes(current, journal_events=(), dispatch_set=dispatches)


@pytest.mark.parametrize("lifecycle", [ReviewLifecycle(repairs_completed=1), ReviewLifecycle(stop_reason="user-stop: enough")])
def test_plan_digest_cannot_discard_repair_or_stop_state(lifecycle: ReviewLifecycle) -> None:
    plan = _sparse_plan()
    changed = replace(plan, review_lifecycle=lifecycle)
    assert graph_plan_digest(changed) != graph_plan_digest(plan)


@pytest.mark.parametrize("accepted_ci", [False, True])
def test_finalization_reports_blocked_without_evidence_instead_of_loading_missing_files(tmp_path: Path, accepted_ci: bool) -> None:
    lifecycle, dispatches, paths = _continuation_fixture(tmp_path)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("mode") == "audit")
    if accepted_ci:
        validation = next(entry for entry in dispatches["dispatches"] if entry["result_contract"] == "compact-validation")
        _compile_repair_fixture_entry(validation, lifecycle, paths["journal"])
    append_journal_event(paths["journal"], lifecycle, JournalEventRequest(audit["node_id"], "blocked", reason="worker creation failed"))
    original = paths["journal"].read_bytes()
    output = tmp_path / "final.json"
    assert main(["finalize-proof", *(arg for key, path in paths.items() for arg in (f"--{key}", str(path))), "--output", str(output)]) == 2
    result = json.loads(output.read_text())
    assert result["status"] == "incomplete"
    assert result["repository_validation_status"] == ("passed" if accepted_ci else "incomplete")
    assert any("worker creation failed" in blocker for blocker in result["blockers"])
    assert not Path(audit["metadata_path"]).exists()
    assert paths["journal"].read_bytes() == original


def test_fallback_preserves_accepted_bindings_and_finishes_without_replaying_ci(tmp_path: Path) -> None:
    """Carry accepted workers into the fallback plan and compare their evidence files before and after finalization."""
    lifecycle, dispatches, paths = _continuation_fixture(tmp_path)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("mode") == "audit")
    validation = next(entry for entry in dispatches["dispatches"] if entry["result_contract"] == "compact-validation")
    source = _compile_repair_fixture_entry(validation, lifecycle, paths["journal"])
    original_files = {
        path: path.read_bytes()
        for path in (*paths.values(), *(Path(path) for path in source.values()), Path(audit["worker_input_path"]), Path(audit["worker_payload_contract_path"]))
    }
    request = {
        **lifecycle,
        "node_id": audit["node_id"],
        "worker_created": False,
        "reason": "capacity retry exhausted",
        "artifact_store": str(tmp_path / "fallback"),
    }
    request_path = tmp_path / "fallback-request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    output = tmp_path / "fallback.json"
    binding = _graph_plan(lifecycle["plan"]).review_lifecycle.run_control
    assert binding is not None
    user, _budget = runtime.control_marker_paths(binding)
    args = Namespace(journal=paths["journal"], dispatches=paths["dispatches"], current_capture=paths["current-capture"], output=output)
    with pytest.raises(ValueError, match="shared control markers"):
        runtime.fallback_to_coordinator({**request, "artifact_store": str(user)}, args)
    assert not user.exists()
    assert (
        main(
            [
                "fallback-to-coordinator",
                "--input",
                str(request_path),
                "--dispatches",
                str(paths["dispatches"]),
                "--journal",
                str(paths["journal"]),
                "--current-capture",
                str(paths["current-capture"]),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    result = json.loads(output.read_text())
    updated = json.loads(Path(result["dispatches_path"]).read_text())
    assert all(path.read_bytes() == content for path, content in original_files.items())
    for old, new in zip(dispatches["dispatches"], updated["dispatches"], strict=True):
        if old["node_id"] != audit["node_id"]:
            assert new == old
        else:
            assert new["dispatch"]["execution_location"] == "coordinator"
            assert new["dispatch"]["worker_created"] is False
            assert new["dispatch"]["fresh_context"] is False
            contract = json.loads(Path(new["worker_payload_contract_path"]).read_bytes())
            assert contract["compiler_preflight"] == {
                "worker_input_path": new["worker_input_path"],
                "digest": fixture_digest(Path(new["worker_input_path"]).read_bytes()),
            }
    plan = _graph_plan(lifecycle["plan"])
    events, _state, _head = read_execution_journal(paths["journal"], plan=plan, source_state=("scope", "worktree", "repository"))
    ready = next_ready_nodes({**lifecycle, "current_source_state": lifecycle["source_state"]}, journal_events=events, dispatch_set=updated)
    assert audit["node_id"] in ready["ready_node_ids"]
    assert validation["node_id"] not in ready["ready_node_ids"]
    for entry in updated["dispatches"]:
        if entry["node_id"] != validation["node_id"]:
            _compile_repair_fixture_entry(entry, lifecycle, paths["journal"])
    final_path = tmp_path / "final-fallback.json"
    assert (
        main(
            [
                "finalize-proof",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                str(paths["current-capture"]),
                "--output",
                str(final_path),
            ]
        )
        == 0
    )
    assert json.loads(final_path.read_text())["status"] == "complete"
    assert all(Path(path).read_bytes() == original_files[Path(path)] for path in source.values())


@pytest.mark.parametrize("case", ["started", "isolated", "worker-created", "output-present", "dangling-output", "stale-capture"])
def test_fallback_rejects_unsafe_transitions_without_publishing(tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str) -> None:
    lifecycle, dispatches, paths = _continuation_fixture(tmp_path)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"].get("mode") == "audit")
    request = {
        **lifecycle,
        "node_id": audit["node_id"],
        "worker_created": False,
        "reason": "capacity retry exhausted",
        "artifact_store": str(tmp_path / "fallback"),
    }
    if case == "started":
        append_journal_event(paths["journal"], lifecycle, JournalEventRequest(audit["node_id"], "in-flight"))
    elif case == "isolated":
        request["plan"] = {**lifecycle["plan"], "execution_profile": "isolated-only"}
    elif case == "worker-created":
        request["worker_created"] = True
    elif case == "output-present":
        Path(audit["worker_payload_path"]).write_text("pending worker result", encoding="utf-8")
    elif case == "dangling-output":
        Path(audit["worker_payload_path"]).symlink_to(tmp_path / "absent-output")
    else:
        paths["current-capture"].write_text(
            json.dumps({"scope_fingerprint": "other", "captured_worktree_fingerprint": "other", "repository_state_fingerprint": "other"}), encoding="utf-8"
        )
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    output = tmp_path / "fallback.json"
    assert (
        main(
            [
                "fallback-to-coordinator",
                "--input",
                str(request_path),
                "--dispatches",
                str(paths["dispatches"]),
                "--journal",
                str(paths["journal"]),
                "--current-capture",
                str(paths["current-capture"]),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert capsys.readouterr().err
    assert not output.exists()
    assert not (tmp_path / "fallback").exists()


@pytest.mark.parametrize("location", ["inside", "ancestor", "symlink", "external"])
def test_isolation_boundary_is_checked_before_planning_materialization_and_snapshots(tmp_path: Path, location: str) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    inside = repository / "target" / "copied-tree"
    root = inside if location == "inside" else tmp_path if location == "ancestor" else tmp_path / "external"
    if location == "symlink":
        inside.mkdir(parents=True)
        root.symlink_to(inside, target_is_directory=True)
    document = _sparse_plan_document()
    requirement = document["validation_requirements"][0]
    requirement.update({"requires_isolation": True, "isolation_root": str(root), "working_directories": [str(root / "work")]})
    if location == "external":
        plan = plan_from_document(document, repository_root=repository)
        assert plan.coalesced_validation_units[0].isolation_root == str(root)
        return
    with pytest.raises(ValueError, match="validation root overlaps"):
        plan_from_document(document, repository_root=repository)
    plan = plan_from_document(_sparse_plan_document(), repository_root=repository)
    unit = replace(plan.coalesced_validation_units[0], requires_isolation=True, isolation_root=str(root), working_directories=(str(root / "work"),))
    old_plan = replace(plan, coalesced_validation_units=(unit,))
    store = tmp_path / "unpublished"
    with pytest.raises(ValueError, match=r"outside the captured repository|validation root overlaps"):
        materialize_dispatches(
            {
                "plan": _json_plan(old_plan),
                "source_state": ["scope", "worktree", "repository"],
                "repository_root": str(repository),
                "authorization": "review-only",
                "artifact_store": str(store),
                "state_verification_command": "capture",
            }
        )
    assert not store.exists()
    with pytest.raises(ValueError, match=r"outside the captured repository|validation root overlaps"):
        capture_workspace_snapshot({"validation_unit": json.loads(json.dumps(asdict(unit))), "repository_root": str(repository)})


def test_journal_append_cli_supports_each_status_field_contract(tmp_path: Path) -> None:
    plan, sources = _compile_materialized_evidence(tmp_path / "evidence")
    source_by_node = _source_by_node(sources)
    root = next(node for node in plan.actual_worker_nodes if not node.predecessors)
    lifecycle_path = tmp_path / "lifecycle.json"
    lifecycle_path.write_text(json.dumps({"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}), encoding="utf-8")

    started = tmp_path / "started.jsonl"
    base = ["journal-append", "--input", str(lifecycle_path), "--node-id", root.node_id]
    assert main([*base, "--journal", str(started), "--status", "in-flight"]) == 0
    source = source_by_node[root.node_id]
    assert (
        main(
            [
                *base,
                "--journal",
                str(started),
                "--status",
                "accepted",
                "--artifact",
                source["artifact_path"],
                "--metadata",
                source["metadata_path"],
                "--kind",
                source["kind"],
            ]
        )
        == 0
    )
    assert main([*base, "--journal", str(started), "--status", "invalidated", "--reason", "source state changed"]) == 0

    blocked = tmp_path / "blocked.jsonl"
    assert main([*base, "--journal", str(blocked), "--status", "blocked", "--reason", "required target unavailable"]) == 0

    replanning = tmp_path / "replanning.jsonl"
    assert main([*base, "--journal", str(replanning), "--status", "in-flight"]) == 0
    assert main([*base, "--journal", str(replanning), "--status", "awaiting-replan", "--reason", "routing expanded"]) == 0


def test_journal_append_help_publishes_status_field_matrix(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["journal-append", "--help"])

    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    for status in ("in-flight", "accepted", "blocked", "invalidated", "awaiting-replan"):
        assert status in help_text
    assert "artifact and metadata required" in help_text
    assert "reason required" in help_text


@pytest.mark.parametrize(
    ("status", "extra", "message"),
    [
        ("in-flight", ["--reason", "not allowed"], "in-flight journal event forbids --reason"),
        ("accepted", [], "accepted journal event requires --artifact and --metadata"),
        ("blocked", [], "blocked journal event requires --reason"),
        ("invalidated", [], "invalidated journal event requires --reason"),
        ("awaiting-replan", [], "awaiting-replan journal event requires --reason"),
    ],
)
def test_journal_append_cli_rejects_status_field_contract_violations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str, extra: list[str], message: str
) -> None:
    plan = _sparse_plan()
    root = next(node for node in plan.actual_worker_nodes if not node.predecessors)
    lifecycle_path = tmp_path / "lifecycle.json"
    lifecycle_path.write_text(json.dumps({"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}), encoding="utf-8")

    assert (
        main(
            [
                "journal-append",
                "--input",
                str(lifecycle_path),
                "--journal",
                str(tmp_path / "execution.jsonl"),
                "--node-id",
                root.node_id,
                "--status",
                status,
                *extra,
            ]
        )
        == 2
    )
    assert message in capsys.readouterr().err


def test_late_handoff_exact_reuse_replan_finalizes_complete_proof(tmp_path: Path) -> None:
    initial_plan, initial_sources = _compile_materialized_evidence(tmp_path / "initial", handoff_catalog_id="python.notebook")
    initial_by_node = _source_by_node(initial_sources)
    reconciled = reconcile_handoffs({"plan": _json_plan(initial_plan), "source_state": ["scope", "worktree", "repository"], "sources": initial_sources})
    assert reconciled["status"] == "requires-expansion"
    assert {trigger["catalog_id"] for trigger in reconciled["new_routing_triggers"]} == {"python.notebook"}

    replanned = _late_handoff_replan()
    validation_node_id = next(node.node_id for node in replanned.actual_worker_nodes if node.mode == "validation")
    _replanned, fresh_sources = _compile_materialized_evidence(tmp_path / "replan", plan=replanned, skip_node_ids=(validation_node_id,))
    reused_sources = [initial_by_node["audit-001"], initial_by_node["audit-002"], initial_by_node["validation-001"]]
    final = finalize_proof(
        {
            "current_source_state": ["scope", "worktree", "repository"],
            "plan": _json_plan(replanned),
            "source_state": ["scope", "worktree", "repository"],
            "sources": [*reused_sources, *fresh_sources],
        }
    )

    assert final["status"] == "complete", final["blockers"]
    assert final["proof"]["exact_reused_review_evidence"] == (("rust.build", "review:audit-001"), ("rust.invariants", "review:audit-002"))
    assert final["proof"]["validation_requirement_evidence"] == (("baseline-validation", "validation:validation-001"),)
    assert final["proof"]["resolved_handoff_ids"]


def test_artifact_derived_synthesis_and_final_proof_are_verified(tmp_path: Path) -> None:
    plan, sources = _compile_materialized_evidence(tmp_path)
    bundle = build_synthesis_bundle({"source_state": ["scope", "worktree", "repository"], "sources": sources})
    final = finalize_proof(
        {
            "current_source_state": ["scope", "worktree", "repository"],
            "plan": _json_plan(plan),
            "source_state": ["scope", "worktree", "repository"],
            "sources": sources,
        }
    )

    assert len(bundle["records"]) == plan.complete_node_count
    assert final["status"] == "complete"
    assert final["blockers"] == []
    assert len(final["artifact_manifest"]["entries"]) == plan.complete_node_count

    metadata_path = Path(sources[0]["metadata_path"])
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["normalized_record"]["status"] = "completed"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="normalized record does not match"):
        build_synthesis_bundle({"source_state": ["scope", "worktree", "repository"], "sources": sources})

    with pytest.raises(ValueError, match="current recapture differs"):
        finalize_proof(
            {
                "current_source_state": ["scope", "worktree", "changed-repository"],
                "plan": _json_plan(plan),
                "source_state": ["scope", "worktree", "repository"],
                "sources": sources,
            }
        )


def test_finalizer_reconciles_handoff_already_covered_by_current_plan(tmp_path: Path) -> None:
    plan, sources = _compile_materialized_evidence(tmp_path, resolved_handoff=True)

    reconciled = reconcile_handoffs({"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"], "sources": sources})
    final = finalize_proof(
        {
            "current_source_state": ["scope", "worktree", "repository"],
            "plan": _json_plan(plan),
            "source_state": ["scope", "worktree", "repository"],
            "sources": sources,
        }
    )

    assert reconciled["status"] == "resolved"
    assert reconciled["new_routing_triggers"] == []
    assert final["status"] == "complete"
    assert final["proof"]["resolved_handoff_ids"]
    assert final["proof"]["unresolved_handoff_ids"] == ()


def test_append_only_journal_drives_scheduling_and_cascade_invalidation(tmp_path: Path) -> None:
    plan = _sparse_plan()
    lifecycle_document = {
        "current_source_state": ["scope", "worktree", "repository"],
        "plan": _json_plan(plan),
        "source_state": ["scope", "worktree", "repository"],
    }
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    _prepare_all_fixture_timing(dispatch_set)
    entries = {entry["node_id"]: entry for entry in dispatch_set["dispatches"]}
    journal = tmp_path / "execution.jsonl"

    while True:
        events, _state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
        ready = next_ready_nodes(lifecycle_document, journal_events=events, dispatch_set=dispatch_set)
        non_final = [node_id for node_id in ready["ready_node_ids"] if node_id != "repository-synthesis"]
        if not non_final:
            break
        for node_id in non_final:
            _compile_repair_fixture_entry(entries[node_id], lifecycle_document, journal)

    events, _state, head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    before_synthesis = next_ready_nodes(lifecycle_document, journal_events=events, dispatch_set=dispatch_set)
    assert before_synthesis["ready_node_ids"] == ["repository-synthesis"]
    assert before_synthesis["journal"]["head_digest"] == head
    assert before_synthesis["ready_dispatches"][0]["node_id"] == "repository-synthesis"

    synthesis = _compile_repair_fixture_entry(entries["repository-synthesis"], lifecycle_document, journal)
    with pytest.raises(ValueError, match="cannot transition repository-synthesis from accepted to accepted"):
        append_journal_event(journal, lifecycle_document, JournalEventRequest("repository-synthesis", "accepted", source=synthesis))

    root = next(node for node in plan.actual_worker_nodes if not node.predecessors and node.mode != "validation")
    invalidated = append_journal_event(
        journal, lifecycle_document, JournalEventRequest(root.node_id, "invalidated", reason="repair epoch changed accepted review evidence")
    )
    assert root.node_id in invalidated["affected_node_ids"]
    assert "repository-synthesis" in invalidated["affected_node_ids"]

    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    repair = next_ready_nodes(lifecycle_document, journal_events=events, dispatch_set=dispatch_set)
    assert root.node_id in repair["ready_node_ids"]
    assert "repository-synthesis" in repair["lifecycle"]["invalidated_node_ids"]
    assert "repository-synthesis" not in repair["ready_node_ids"]
    _assert_compact_dispatches(repair["ready_dispatches"])

    tampered = tmp_path / "tampered.jsonl"
    records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    records[0]["event_digest"] = "sha256:" + "0" * 64
    tampered.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    with pytest.raises(ValueError, match="digest"):
        read_execution_journal(tampered, plan=plan, source_state=("scope", "worktree", "repository"))


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("failure", ["short", "write", "flush", "fsync"])
def test_failed_standalone_journal_append_can_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, *, populated: bool) -> None:
    plan = _sparse_plan()
    source = ("scope", "worktree", "repository")
    document = {"plan": _json_plan(plan), "source_state": list(source)}
    first, second = [JournalEventRequest(node.node_id, "in-flight") for node in plan.actual_worker_nodes if not node.predecessors][:2]
    journal = tmp_path / "execution.jsonl"
    if populated:
        append_journal_event(journal, document, first)
    prefix = journal.read_bytes() if populated else b""
    persist = runtime._persist_journal_event

    def interrupt(stream: Any, path: Path, event: dict[str, Any], *, existing_size: int) -> None:
        """Inject faults into the actual journal stream without affecting the admission lock."""
        write = stream.write

        def partial_write(data: bytes) -> int:
            count = write(data[:17])
            if failure == "write":
                msg = "injected write failure"
                raise OSError(msg)
            assert isinstance(count, int)
            return count

        def fail_sync(*_args: object) -> None:
            raise OSError(f"injected {failure} failure")

        with monkeypatch.context() as patch:
            if failure in {"short", "write"}:
                patch.setattr(stream, "write", partial_write)
            elif failure == "flush":
                patch.setattr(stream, "flush", fail_sync)
            else:
                patch.setattr(os, "fsync", fail_sync)
            persist(stream, path, event, existing_size=existing_size)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_persist_journal_event", interrupt)
        with pytest.raises(OSError, match=r"short write|injected"):
            append_journal_event(journal, document, second)
    assert journal.exists() == populated
    if populated:
        assert journal.read_bytes() == prefix
    before, _, _ = read_execution_journal(journal, plan=plan, source_state=source)
    assert len(before) == int(populated)
    appended = append_journal_event(journal, document, second)
    after, _, head = read_execution_journal(journal, plan=plan, source_state=source)
    assert [*after] == [*before, appended]
    assert head == appended["event_digest"]


def test_journal_cleanup_failure_retains_original_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _sparse_plan()
    document = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    node = next(node.node_id for node in plan.actual_worker_nodes if not node.predecessors)
    journal = tmp_path / "execution.jsonl"
    original = OSError("journal write interrupted")
    unlink = Path.unlink

    def interrupt(stream: Any, *_args: object, **_kwargs: object) -> None:
        stream.write(b"partial")
        raise original

    def fail_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if path == journal:
            msg = "journal cleanup refused"
            raise OSError(msg)
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(runtime, "_persist_journal_event", interrupt)
    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    with pytest.raises(OSError, match="journal write interrupted") as failure:
        append_journal_event(journal, document, JournalEventRequest(node, "in-flight"))
    assert failure.value is original
    assert any("journal cleanup refused" in note for note in failure.value.__notes__)
    assert journal.read_bytes() == b""


def test_concurrent_journal_appends_serialize_sequence_and_hash_chain(tmp_path: Path) -> None:
    plan = _sparse_plan()
    lifecycle_document = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    ready_nodes = [node.node_id for node in plan.actual_worker_nodes if not node.predecessors][:2]
    assert len(ready_nodes) == 2
    barrier = Barrier(len(ready_nodes))
    journal = tmp_path / "execution.jsonl"

    def append(node_id: str) -> dict[str, Any]:
        """Release the writers at the same barrier before each appends its in-flight event."""
        barrier.wait()
        return append_journal_event(journal, lifecycle_document, JournalEventRequest(node_id, "in-flight"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        events = list(executor.map(append, ready_nodes))

    persisted, state, head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    assert sorted(event["sequence"] for event in events) == [1, 2]
    assert [event["sequence"] for event in persisted] == [1, 2]
    assert persisted[1]["previous_event_digest"] == persisted[0]["event_digest"]
    assert head == persisted[1]["event_digest"]
    assert state == dict.fromkeys(ready_nodes, "in-flight")


def test_journal_rejects_unverified_acceptance_and_out_of_order_nodes(tmp_path: Path) -> None:
    plan = _sparse_plan()
    lifecycle_document = {"plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    journal = tmp_path / "execution.jsonl"
    with pytest.raises(ValueError, match="requires verified evidence"):
        append_journal_event(
            journal, lifecycle_document, JournalEventRequest(next(node.node_id for node in plan.actual_worker_nodes if not node.predecessors), "accepted")
        )
    dependent = next(node for node in plan.actual_worker_nodes if node.predecessors)
    with pytest.raises(ValueError, match="missing accepted predecessors"):
        append_journal_event(journal, lifecycle_document, JournalEventRequest(dependent.node_id, "in-flight"))
    assert not journal.exists()

    root = next(node for node in plan.actual_worker_nodes if not node.predecessors)
    blocked = append_journal_event(journal, lifecycle_document, JournalEventRequest(root.node_id, "blocked", reason="worker creation failed"))
    assert blocked["evidence"] is None
    with pytest.raises(ValueError, match=f"cannot transition {root.node_id} from blocked to in-flight"):
        append_journal_event(journal, lifecycle_document, JournalEventRequest(root.node_id, "in-flight"))
    append_journal_event(journal, lifecycle_document, JournalEventRequest(root.node_id, "invalidated", reason="worker capacity became available"))
    append_journal_event(journal, lifecycle_document, JournalEventRequest(root.node_id, "in-flight"))
    _events, state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))
    assert state[root.node_id] == "in-flight"


def test_awaiting_replan_is_terminal_for_stale_dispatch_set(tmp_path: Path) -> None:
    plan, sources = _compile_materialized_evidence(tmp_path)
    lifecycle = {"current_source_state": ["scope", "worktree", "repository"], "plan": _json_plan(plan), "source_state": ["scope", "worktree", "repository"]}
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(tmp_path),
            "authorization": "review-only",
            "plan": _json_plan(plan),
            "repository_root": str(SKILL_ROOT.parents[2]),
            "source_state": ["scope", "worktree", "repository"],
            "state_verification_command": "capture_scope.py --mode baseline",
        }
    )
    source_by_node = {json.loads(Path(source["metadata_path"]).read_text(encoding="utf-8"))["evidence"]["node_id"]: source for source in sources}
    root = next(node for node in plan.actual_worker_nodes if not node.predecessors)
    journal = tmp_path / "awaiting-replan.jsonl"
    append_journal_event(journal, lifecycle, JournalEventRequest(root.node_id, "accepted", source=source_by_node[root.node_id]))
    append_journal_event(journal, lifecycle, JournalEventRequest(root.node_id, "awaiting-replan", reason="repair epoch changed source state"))
    events, _state, _head = read_execution_journal(journal, plan=plan, source_state=("scope", "worktree", "repository"))

    ready = next_ready_nodes(lifecycle, journal_events=events, dispatch_set=dispatch_set)

    assert root.node_id not in ready["ready_node_ids"]
    assert root.node_id in ready["lifecycle"]["awaiting_replan_node_ids"]
    assert any("fresh plan" in blocker for blocker in ready["blockers"])
