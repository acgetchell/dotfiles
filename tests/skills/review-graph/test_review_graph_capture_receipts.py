"""Large captures survive compact transport and bind compilation to saved bytes."""

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

import capture_scope
import pytest
import review_graph_runtime as runtime
from review_graph_bootstrap import bootstrap_document
from review_graph_handoffs import audit_observations, literal_command_words, validation_observations
from review_graph_plan import plan_from_document
from review_graph_read_provenance import bind_runtime_reads
from review_graph_session import runtime_command
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _json_plan, _sparse_plan, _worker_input_document
from test_support_review_graph_capture import _commit_all, _init_repo
from test_support_review_graph_evidence import _compact_audit_payload, _compile_cli_paths
from test_support_review_graph_lifecycle import _baseline_planning_inputs


def _fix_worker(tmp_path: Path, planned: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Materialize a fix worker with its own real source capture and authorized paths."""
    _, repository, template, capture = _baseline_planning_inputs(tmp_path)
    template["additional_nodes"] = [
        {
            "node_id": "fix-state",
            "skill_id": "rust-invariant-state-transitions",
            "skill_path": str(SKILL_ROOT / "rust-invariant-state-transitions" / "SKILL.md"),
            "mode": "fix",
            "priority": "supporting-quality",
            "required": True,
            "coverage": list(planned),
        }
    ]
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    request = {
        **_worker_input_document(tmp_path / "proof", plan, repository=repository),
        "source_state": list(runtime.source_snapshot(capture).source_state),
        "authorization": "review-and-fix",
        "state_verification_command": shlex.join(runtime_command(Path(capture_scope.__file__), "--repo", str(repository), "--mode", "baseline")),
    }
    entries = runtime.materialize_dispatches(request)
    entry = next(item for item in entries["dispatches"] if item["node_id"] == "fix-state")
    return request, entries, entry


def test_blocked_fix_can_publish_a_missing_observation_without_compiling(tmp_path: Path) -> None:
    request, entries, entry = _fix_worker(tmp_path, ("state.rs",))
    observations = entry["dispatch"]["fix_observations"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = {**_compact_audit_payload(entry), "status": "blocked", "limitations": ["The capture command failed."]}
    raw = json.dumps(payload).encode()
    receipt = runtime.publish_worker_payload_bytes(contract, raw)
    preflight = receipt["artifact_write_review"]["native_size_preflight"]
    assert set(preflight["missing_observations"]) == {"before", "after"}
    assert preflight["compilation_status"] == "blocked"
    with pytest.raises(ValueError, match="regular non-symlink file"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(_compact_audit_payload(entry)).encode())
    assert Path(entry["worker_payload_path"]).read_bytes() == raw
    lifecycle, dispatches, _ = _compile_cli_paths(tmp_path, request, entries)
    journal = tmp_path / "journal.jsonl"
    runtime.append_journal_event(journal, request, runtime.JournalEventRequest("fix-state", "in-flight"))
    before = journal.read_bytes()
    assert (
        runtime.main(
            [
                "compile-node",
                "--input",
                str(lifecycle),
                "--dispatches",
                str(dispatches),
                "--node-id",
                "fix-state",
                "--before-capture",
                observations["before"]["capture_path"],
                "--after-capture",
                observations["after"]["capture_path"],
                "--journal",
                str(journal),
                "--output",
                str(tmp_path / "result.json"),
            ]
        )
        != 0
    )
    assert journal.read_bytes() == before
    assert not Path(entry["artifact_path"]).exists()


def _observe_edits(entry: dict[str, Any], payload: dict[str, Any], repository: Path, edited: tuple[str, ...]) -> None:
    """Capture authorized edits and request validation of the reference introduced by a completed fix."""
    observations = entry["dispatch"]["fix_observations"]
    subprocess.run(observations["before"]["capture_command"], capture_output=True, check=True)  # noqa: S603 - generated fixture command.
    if edited == ("state.rs",) and payload["status"] == "completed":
        payload["validation_requirements"] = [
            {
                "requirement_id": "fixed-reference",
                "owner": "review-validator",
                "reason": "Check the updated reference",
                "working_directory": str(repository),
                "environment": "Python",
                "expected_evidence": "DOI report",
                "dependency_policy": "stop-on-failure",
                "doi_check": {"markdown": "state.rs"},
            }
        ]
    for path in edited:
        with (repository / path).open("a", encoding="utf-8") as source:
            source.write("// Returns unit.\n" if path == "state.rs" else "# Sets the default.\n")
            if payload["validation_requirements"]:
                source.write("// DOI: https://doi.org/10.1234/test\n")
    subprocess.run(observations["after"]["capture_command"], capture_output=True, check=True)  # noqa: S603


@pytest.mark.parametrize(
    ("edited", "reported", "planned", "status"),
    [
        ((), (), ("state.rs",), "completed"),
        ((), (), ("state.rs",), "blocked"),
        (("state.rs",), ("state.rs",), ("state.rs",), "completed"),
        (("state.rs",), ("state.rs",), ("state.rs",), "blocked"),
        (("tool.py",), ("state.rs",), ("state.rs",), "completed"),
        (("state.rs", "tool.py"), ("tool.py", "state.rs"), ("state.rs", "tool.py"), "completed"),
    ],
)
def test_fix_publication_and_compilation_bind_the_observed_edits(
    tmp_path: Path, edited: tuple[str, ...], reported: tuple[str, ...], planned: tuple[str, ...], status: str
) -> None:
    request, entries, entry = _fix_worker(tmp_path, planned)
    repository = Path(request["repository_root"])
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = {
        **_compact_audit_payload(entry),
        "status": status,
        "limitations": ["The remaining change needs a decision."] if status == "blocked" else [],
        "changes": [
            {
                "files": [path],
                "finding_ids": ["incidental-state-1"],
                "what_changed": f"Documented behavior in {path}.",
                "why": "The source lacked a description.",
                "contract_preserved": "Only comments changed.",
            }
            for path in reported
        ],
    }
    observations = entry["dispatch"]["fix_observations"]
    _observe_edits(entry, payload, repository, edited)
    payload_path = Path(entry["worker_payload_path"])
    if set(edited) - set(planned):
        with pytest.raises(ValueError, match="outside planner authorization"):
            runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
        assert not payload_path.exists()
        return
    content = json.dumps(payload).encode()
    runtime.publish_worker_payload_bytes(contract, content)
    if edited:
        with pytest.raises(ValueError, match="source-mutating payload requires change records"):
            runtime.publish_worker_payload_bytes(contract, json.dumps({**payload, "changes": []}).encode())
    if len(reported) > 1:
        with pytest.raises(ValueError, match="change record files must equal changed_paths"):
            runtime.publish_worker_payload_bytes(contract, json.dumps({**payload, "changes": payload["changes"][:1]}).encode())
    assert payload_path.read_bytes() == content
    lifecycle, dispatches, _capture_file = _compile_cli_paths(tmp_path, request, entries)
    journal = tmp_path / "execution.jsonl"
    runtime.append_journal_event(journal, request, runtime.JournalEventRequest("fix-state", "in-flight"))
    assert (
        runtime.main(
            [
                "compile-node",
                "--input",
                str(lifecycle),
                "--dispatches",
                str(dispatches),
                "--node-id",
                "fix-state",
                "--before-capture",
                observations["before"]["capture_path"],
                "--after-capture",
                observations["after"]["capture_path"],
                "--journal",
                str(journal),
                "--output",
                str(tmp_path / "compiled.json"),
            ]
        )
        == 0
    )
    evidence = json.loads(Path(entry["metadata_path"]).read_bytes())["evidence"]
    assert evidence["source_mutated"] is bool(edited)
    assert evidence["fingerprints"]["before"] == request["source_state"]
    observed = json.loads(Path(observations["after"]["capture_path"]).read_bytes())
    assert evidence["fingerprints"]["after"] == list(runtime.source_snapshot(observed).source_state)
    assert (evidence["fingerprints"]["after"] != request["source_state"]) is bool(edited)
    events, _, _ = runtime.read_execution_journal(journal, plan=runtime._graph_plan(request["plan"]), source_state=tuple(request["source_state"]))
    stale = {**request, "current_source_state": request["source_state"]}
    ready = runtime.next_ready_nodes(stale, journal_events=events, dispatch_set=entries)
    if edited:
        assert ready["ready_dispatches"] == []
        assert ready["ready_node_ids"] == []
        assert "source mutation requires a fresh plan: fix-state" in ready["blockers"]
    else:
        assert ready["ready_node_ids"]
        assert "source mutation requires a fresh plan: fix-state" not in ready["blockers"]
    runtime.append_journal_event(journal, request, runtime.JournalEventRequest("fix-state", "invalidated", reason="Reassess the fix evidence."))
    events, _, _ = runtime.read_execution_journal(journal, plan=runtime._graph_plan(request["plan"]), source_state=tuple(request["source_state"]))
    invalidated = runtime.next_ready_nodes(stale, journal_events=events, dispatch_set=entries)
    assert "fix-state" in invalidated["lifecycle"]["invalidated_node_ids"]
    assert ("source mutation requires a fresh plan: fix-state" in invalidated["blockers"]) is bool(edited)
    assert bool(invalidated["ready_dispatches"]) is not bool(edited)


def test_large_audit_captures_persist_before_compact_receipts(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    _init_repo(repository)
    # Cross the serialized-size boundary without hundreds of extra Git traversals.
    sources = [repository / f"source-{index:04}-{'capture-' * 9}.py" for index in range(160)]
    for index, source in enumerate(sources):
        source.write_text(f"value = {index}\n")
    _commit_all(repository)
    command = runtime_command(Path(capture_scope.__file__), "--repo", str(repository), "--mode", "baseline")
    dispatch = {"node_id": "audit-001", "repository_root": str(repository), "state_verification_command": shlex.join(command)}
    observations = audit_observations(dispatch, tmp_path / "contract.json")
    dispatch["audit_observations"] = observations
    for observation in observations.values():
        result = subprocess.run(shlex.split(observation["capture_command"]), capture_output=True, check=True, timeout=30)  # noqa: S603 - emitted framework command.
        receipt = json.loads(result.stdout)
        path = Path(observation["capture_path"])
        capture = json.loads(path.read_bytes())
        assert path.stat().st_size > 65000
        assert len(result.stdout) < 1500
        assert receipt["capture_digest"] == runtime.digest_bytes(path.read_bytes())
        for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint"):
            assert receipt[key] == capture[key]
        assert json.loads(Path(observation["receipt_path"]).read_bytes()) == receipt
    before, after = (Path(observations[phase]["capture_path"]) for phase in ("before", "after"))
    runtime._verify_audit_captures(dispatch, before, after)
    with pytest.raises(ValueError, match="dispatched artifact path"):
        runtime._verify_audit_captures(dispatch, after, before)
    receipt_path = Path(observations["before"]["receipt_path"])
    receipt_path.unlink()
    with pytest.raises(ValueError, match="regular non-symlink file"):
        runtime._verify_audit_captures(dispatch, before, after)
    retained_bytes = before.read_bytes()
    sources[0].write_text("value = 'changed'\n")
    result = subprocess.run(shlex.split(observations["before"]["capture_command"]), capture_output=True, check=False, timeout=30)  # noqa: S603
    assert result.returncode == 2
    assert b"refusing to overwrite" in result.stderr
    assert before.read_bytes() == retained_bytes


@pytest.mark.parametrize("option", ["separate", "equals"])
def test_validator_snapshots_full_json_and_audit_rebinds_legacy_output(tmp_path: Path, option: str) -> None:

    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    old = tmp_path / "old.capture.json"
    base = runtime_command(Path(capture_scope.__file__), "--repo", str(repository), "--mode", "baseline")
    subprocess.run([*base, "--output", str(old)], check=True, capture_output=True)  # noqa: S603 - framework capture in a fixture.
    original = old.read_bytes()
    (repository / "state.rs").write_text("pub fn state() { assert!(true); }\n")
    capture = capture_scope._scope_data(git, repository, "baseline", None, ())
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    output = ["--output", str(old)] if option == "separate" else [f"--output={old}"]
    entries = runtime.materialize_dispatches(
        {
            "plan": _json_plan(plan),
            "source_state": [capture[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")],
            "artifact_store": str(tmp_path / "dispatch"),
            "repository_root": str(repository),
            "authorization": "review-only",
            "state_verification_command": shlex.join([*base, *output]),
        }
    )
    validator = next(entry for entry in entries["dispatches"] if entry["result_contract"] == "compact-validation")
    for observation in validator["dispatch"]["validation_observations"].values():
        result = subprocess.run(observation["capture_command"], check=True, capture_output=True)  # noqa: S603
        receipt = json.loads(result.stdout)
        full = json.loads(Path(observation["capture_path"]).read_bytes())
        assert "repository_path_fingerprints" in full
        assert "repository_path_fingerprints" not in receipt
        assert full == capture
        subprocess.run(observation["workspace_command"], check=True, capture_output=True)  # noqa: S603
        assert json.loads(Path(observation["workspace_path"]).read_bytes())["observed_source_state"] == validator["dispatch"]["source_state"]
    assert old.read_bytes() == original
    audit = next(entry["dispatch"] for entry in entries["dispatches"] if entry["dispatch"]["mode"] == "audit")
    observation = audit["audit_observations"]["before"]
    audit_args = shlex.split(observation["capture_command"])
    assert str(old) not in observation["capture_command"]
    assert audit_args.count(observation["capture_path"]) == 1
    subprocess.run(audit_args, check=True, capture_output=True)  # noqa: S603 - generated audit capture with rebound output.
    assert old.read_bytes() == original
    bound = bind_runtime_reads(audit, {"commands_executed": [observation["capture_command"]]})
    assert bound.commands == (observation["capture_command"],)
    assert dict(bound.inputs)[observation["capture_path"]] == runtime.digest_bytes(Path(observation["capture_path"]).read_bytes())
    receipt_path = Path(observation["receipt_path"])
    original_receipt = receipt_path.read_bytes()
    receipt_path.unlink()
    receipt_path.write_bytes(original_receipt.replace(b"{", b'{"capture_digest":"conflicting",', 1))
    with pytest.raises(ValueError, match="duplicate field 'capture_digest'"):
        bind_runtime_reads(audit, {"commands_executed": [observation["capture_command"]]})


def test_protocol_payload_binding_distinguishes_booleans_from_counts(tmp_path: Path) -> None:
    path = tmp_path / "worker-payload.json"
    payload = {"nearby_contract_owners": [str(path)], "attempt": 1}
    path.write_text(json.dumps({**payload, "attempt": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="differs from the submitted worker payload"):
        bind_runtime_reads({"repository_root": str(tmp_path / "repository"), "worker_payload_path": str(path)}, payload)


def test_invalid_custom_observation_can_be_corrected_before_materialization(tmp_path: Path) -> None:

    store = tmp_path / "new-dispatch"
    request = _worker_input_document(store, _sparse_plan())
    request["state_verification_command"] = "custom-capture --output old.json"
    with pytest.raises(ValueError, match="custom capture command must emit full capture JSON"):
        runtime.materialize_dispatches(request)
    assert not store.exists()
    request["state_verification_command"] = "custom-capture"
    result = runtime.materialize_dispatches(request)
    assert result["source_state"] == request["source_state"]


@pytest.mark.parametrize("name", ["R&D", "review;copy", "quoted'path", "literal$(value)`name", "line\nbreak"])
def test_framework_capture_preserves_quoted_literal_paths(tmp_path: Path, name: str) -> None:
    repository = tmp_path / name
    _init_repo(repository)
    (repository / "source.py").write_text("value = 1\n")
    _commit_all(repository)
    command = runtime_command(Path(capture_scope.__file__), "--repo", str(repository), "--mode", "baseline")
    observations = audit_observations({"node_id": "audit-001", "state_verification_command": shlex.join(command)}, tmp_path / "contract.json")
    observation = observations["before"]
    result = subprocess.run(shlex.split(observation["capture_command"]), check=True, capture_output=True, timeout=30)  # noqa: S603
    capture = json.loads(Path(observation["capture_path"]).read_bytes())
    assert capture["repository_root"] == str(repository.resolve())
    assert json.loads(result.stdout)["capture_digest"] == runtime.digest_bytes(Path(observation["capture_path"]).read_bytes())


@pytest.mark.parametrize("suffix", ["\ntrue", "\r\ntrue", " && true", "; true", " | cat", " > other.json", " $(true)", " `true`", ' "$HOME"', " # comment"])
def test_capture_rejects_shell_syntax_before_observation_publication(tmp_path: Path, suffix: str) -> None:
    with pytest.raises(ValueError, match="literal command"):
        validation_observations({"node_id": "validation-001", "state_verification_command": "custom-capture" + suffix}, tmp_path / "contract.json")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("argument", ["'R&D'", '"review;copy"', r"escaped\&path", "'literal$(value)'", "'quoted'\"'\"'path'"])
def test_custom_capture_retains_literal_arguments(tmp_path: Path, argument: str) -> None:
    dispatch = {"node_id": "validation-001", "repository_root": str(tmp_path), "capture_request": {"capture_mode": "baseline", "requested_paths": [argument]}}
    observations = validation_observations(dispatch, tmp_path / "contract.json")
    assert observations["before"]["capture_command"][-4:] == ["--path", argument, "--output", str(tmp_path / "validation-001.before.capture.json")]


@pytest.mark.parametrize("argument", ["HEAD~1", "topic~2", r'"cash\$name"', r'"tick\`name"', r'"slash\\name"', r'"literal\q"', r'"slash\\\$name"'])
def test_literal_argument_decoding_matches_native_shell(argument: str) -> None:
    """Compare literal parsing with actual shell quote removal, not shlex itself."""
    command = "printf '%s' " + argument
    result = subprocess.run(["/bin/bash", "-c", command], check=True, capture_output=True, timeout=30)  # noqa: S603 - fixed literal-only fixture parameters.
    assert literal_command_words(command)[-1].encode() == result.stdout


@pytest.mark.parametrize("argument", ["~", "~/source", "name=~/source", "name=one:~/source"])
def test_capture_rejects_actual_tilde_expansion(tmp_path: Path, argument: str) -> None:
    with pytest.raises(ValueError, match="literal command"):
        validation_observations({"node_id": "validation-001", "state_verification_command": "custom-capture " + argument}, tmp_path / "contract.json")
    assert list(tmp_path.iterdir()) == []
