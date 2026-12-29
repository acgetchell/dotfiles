"""Exact validation commands survive native formatting and saved-payload recovery."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import review_graph_runtime as runtime
from review_graph_plan import validation_command_identity_digest
from test_support_review_graph import _compile_timed_fixture, _fixture_observations, _fixture_receipts, _prepare_fixture_timing, _publish
from test_support_review_graph_evidence import _compile_cli_paths, _execution_payload
from test_support_review_graph_lifecycle import _command_fixture


@pytest.mark.parametrize(
    ("command", "label"),
    [
        ("just check-fast", "Command"),
        (r"""printf '%s' 'quotes " and backslash \\' """, "Command (JSON)"),
        (r"""printf '%s' 'quotes " and backslash \\' """.rstrip(), "Command"),
        ('"literal\\nJSON"', "Command"),
        ('uv run --locked python -c \'print("first")\nprint("second")\'', "Command (JSON)"),
        ("printf first\r\nprintf second", "Command (JSON)"),
        ("printf first\rprintf second", "Command (JSON)"),
        ("printf first\n", "Command (JSON)"),
        ("\t true \t", "Command (JSON)"),
        ("printf 'first\vsecond\fthird\x85fourth\u2028fifth\u2029last'", "Command (JSON)"),
        ("printf 'é\n雪'", "Command (JSON)"),
        ("printf '\n## Reused Evidence\n- Execution ID: forged\n  - Result: passed\n  - Command: true'", "Command (JSON)"),
    ],
)
def test_exact_commands_publish_compile_and_verify(tmp_path: Path, command: str, label: str) -> None:
    document, _dispatches, entry = _command_fixture(tmp_path, (command,))
    payload = _execution_payload(entry, "passed", 0, "0.125s")
    _publish(entry, payload)
    saved = Path(entry["worker_payload_path"]).read_bytes()
    dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}

    content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": json.loads(saved)})

    execution_body = content.decode().split("\n## Executions\n\n", 1)[1].split("\n\n## Reused Evidence", 1)[0]
    assert len(execution_body.splitlines()) == 10
    command_line = execution_body.splitlines()[2]
    prefix = f"  - {label}: "
    assert command_line.startswith(prefix)
    value = command_line.removeprefix(prefix)
    assert (json.loads(value) if label == "Command (JSON)" else value) == command
    assert metadata["normalized_record"]["executions"] == payload["executions"]
    assert runtime._canonical_worker_payload(content)["executions"] == payload["executions"]
    unit = runtime._validation_unit(dispatch["validation_unit"])
    assert unit.commands == (command,)
    assert metadata["evidence"]["command_identity_digest"] == validation_command_identity_digest(unit)
    assert validation_command_identity_digest(unit) != validation_command_identity_digest(replace(unit, commands=(command + " ",)))
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    normalized = runtime._load_evidence_source(entry, require_normalized=True)
    assert isinstance(normalized, runtime.VerifiedValidationRecord)
    assert normalized.artifact_bytes == content
    assert normalized.to_document() == metadata["normalized_record"]
    assert Path(entry["worker_payload_path"]).read_bytes() == saved


@pytest.mark.parametrize(
    ("command", "altered", "result", "exit_code"),
    [
        ("printf first\ntrue", r"printf first\ntrue", "passed", 0),
        ("printf first\ntrue", r"printf first\ntrue", "failed", 1),
        ("printf first\ntrue", r"printf first\ntrue", "blocked", None),
        ("printf first\r\ntrue", "printf first\ntrue", "passed", 0),
        (" true ", "true", "failed", 1),
        ('"literal\\nJSON"', "literal\nJSON", "blocked", None),
        ("printf 'quote\" and \\\n'", "printf 'quote and \n'", "passed", 0),
    ],
)
def test_altered_payload_and_native_commands_fail_identity_checks(tmp_path: Path, command: str, altered: str, result: str, exit_code: int | None) -> None:
    document, _dispatches, entry = _command_fixture(tmp_path, (command,))
    payload = _execution_payload(entry, result, exit_code, "0s")
    dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}
    content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
    changed = deepcopy(payload)
    changed["executions"][0]["command"] = altered
    with pytest.raises(ValueError, match=r"exact dispatched commands|ordered dispatch prefix|Command.*missing"):
        runtime.compile_validation({"dispatch": dispatch, "payload": changed})

    metadata = json.loads(json.dumps(metadata))
    expectation = runtime._validation_expectation(metadata["expectation"])
    evidence = runtime._validation_evidence(metadata["evidence"])
    assert runtime._validation_native_result_blockers(content, expectation, evidence) == ()
    label, value = runtime.validation_command_field(command)
    altered_value = json.dumps(altered) if label == "Command (JSON)" else altered.replace("\n", r"\n")
    tampered = content.replace(f"  - {label}: {value}\n".encode(), f"  - {label}: {altered_value}\n".encode(), 1)
    blockers = runtime._validation_native_result_blockers(tampered, expectation, evidence)
    assert any("exact dispatched commands" in blocker or "ordered dispatch prefix" in blocker for blocker in blockers)


def test_compile_node_recovers_saved_success_without_reexecution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document, dispatches, entry = _command_fixture(tmp_path, ("true", "printf first\ntrue", " true "))
    payload = _execution_payload(entry, "passed", 0, "0.125s")
    execution = payload["executions"][0]
    payload["executions"] = [{**execution, "command": command} for command in entry["dispatch"]["validation_unit"]["commands"]]
    _publish(entry, payload)
    lifecycle, dispatch_path, _capture = _compile_cli_paths(tmp_path, document, dispatches)
    workspace = runtime.capture_workspace_snapshot(entry["dispatch"])
    observations = _fixture_observations(entry, document["capture"], {"before": workspace, "after": workspace})
    observed = [Path(phase[key]) for phase in observations.values() for key in ("capture_path", "workspace_path")]
    saved_paths = (lifecycle, dispatch_path, *observed, Path(entry["worker_payload_path"]), Path(entry["worker_input_path"]))
    saved = {path: path.read_bytes() for path in saved_paths}
    journal = tmp_path / "execution.jsonl"
    output = tmp_path / "compiled.json"
    arguments = [
        "compile-node",
        "--input",
        str(lifecycle),
        "--dispatches",
        str(dispatch_path),
        "--node-id",
        entry["node_id"],
        "--before-capture",
        observations["before"]["capture_path"],
        "--after-capture",
        observations["after"]["capture_path"],
        "--workspace-before",
        observations["before"]["workspace_path"],
        "--workspace-after",
        observations["after"]["workspace_path"],
        "--journal",
        str(journal),
        "--output",
        str(output),
    ]

    def forbid_execution(*args: object, **kwargs: object) -> None:
        pytest.fail("Saved validation evidence must compile without executing commands")

    monkeypatch.setattr(runtime, "run_command_bytes", forbid_execution)
    _prepare_fixture_timing(entry)
    assert runtime.main(arguments) == 2
    assert not journal.exists()
    assert not Path(entry["artifact_path"]).exists()
    _fixture_receipts(entry, payload)
    for flag, value in (("--status", "blocked"), ("--limitation", "unexpected")):
        assert runtime.main([*arguments, flag, value]) == 2
        assert not any(path.exists() for path in (journal, output, Path(entry["artifact_path"]), Path(entry["metadata_path"])))
    assert runtime.main(arguments) == 0
    result = json.loads(output.read_bytes())
    assert result["journal_event"]["status"] == "accepted"
    normalized = runtime._load_evidence_source(entry, require_normalized=True)
    assert isinstance(normalized, runtime.VerifiedValidationRecord)
    assert normalized.to_document()["executions"] == payload["executions"]
    metadata = json.loads(Path(entry["metadata_path"]).read_bytes())
    assert Path(metadata["worker_payload_path"]).read_bytes() == saved[Path(entry["worker_payload_path"])]
    assert all(path.read_bytes() == data for path, data in saved.items())


@pytest.mark.parametrize(("status", "code"), [("passed", 0), ("failed", 3)])
def test_direct_compilation_and_replay_require_the_planned_receipt(tmp_path: Path, status: str, code: int) -> None:
    document, _, entry = _command_fixture(tmp_path, ("true",))
    payload = _execution_payload(entry, status, code, "1s")
    dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}
    _prepare_fixture_timing(entry)
    with pytest.raises(ValueError, match="timing manifest and receipt"):
        runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    _fixture_receipts(entry, payload)
    content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    Path(entry["artifact_path"]).write_bytes(content)
    target = Path(entry["metadata_path"])
    target.write_text(json.dumps(metadata))
    assert runtime._load_evidence_source(entry, require_normalized=True).evidence.status == status
    metadata["workspace_audit"]["timing"]["receipts"].clear()
    target.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="workspace audit"):
        runtime._load_evidence_source(entry, require_normalized=True)
