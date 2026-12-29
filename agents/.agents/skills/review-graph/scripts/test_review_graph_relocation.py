"""Change an unstarted validator's output location without changing the checks."""

import json
import shlex
import sys
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_plan import plan_from_document
from review_graph_relocation import checked_rule, relocated_unit
from test_support_review_graph import _finalize_fixture_proof, _materialize, _run_fixture_launch, _run_test_git
from test_support_review_graph_evidence import _accept, _compact_audit_payload, _execution_payload
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _compile_repair_fixture_entry


def _fixture(
    tmp_path: Path, *, barrier: bool = False, finding: bool = False, build_name: str = "build cache", ignore_rule: str = "/target/"
) -> tuple[dict[str, Any], Namespace, dict[str, Any], Path]:
    git, root, template, _ = _baseline_planning_inputs(tmp_path)
    if barrier:
        template.update(concrete_change_target=True, change_target="captured fixture", independent_review_after_audits=True)
    (root / ".gitignore").write_text(ignore_rule + "\n")
    _run_test_git(git, "-C", str(root), "add", ".gitignore")
    _run_test_git(git, "-C", str(root), "commit", "-m", "Ignore builds")
    capture = _scope_data(git, root, "baseline", None, ())
    storage = tmp_path / "external"
    storage.mkdir()
    old = storage / build_name
    driver = Path(__file__).with_name("build_output_fixture.py")
    workload = [sys.executable, "-I", "-B", str(driver), "--features", "log"]
    commands = [shlex.join(["env", f"CARGO_TARGET_DIR={path}", *workload]) for path in (old, root / "target")]
    template["validation_requirements"][0].update(
        commands=commands[:1],
        canonical_recipe=None,
        mutation_lock="exclusive cargo outputs",
        isolation_root=str(storage),
        allowed_artifacts=[{"path": str(old), "kind": "build", "repository_status": "outside-repository"}],
        features=["log"],
        mutation_classification="declared build outputs only",
    )
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=root)
    lifecycle, entries, dispatches = _materialize(tmp_path, capture, plan)
    args = Namespace(dispatches=dispatches, current_capture=tmp_path / "capture.json", journal=tmp_path / "journal.jsonl")
    args.current_capture.write_text(json.dumps(capture))
    validator = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "validation")
    for item in entries["dispatches"]:
        dispatch = item["dispatch"]
        if dispatch["mode"] == "audit":
            payload = _compact_audit_payload(item)
            planned = dispatch["command_policy"]["planned_validation_units"][0]
            payload["validation_requirements"] = [
                {
                    "requirement_id": planned["requirement_ids"][0],
                    "planned_validation_digest": planned["planned_validation_digest"],
                    "owner": "review-validator",
                    "reason": "Test log feature",
                    "expected_evidence": "Baseline passes",
                }
            ]
            if dispatch["skill_id"] == "rust-build-portability":
                payload["validation_requirements"][0]["reason"] = f"Verify isolation at {old}"
                if finding:
                    payload["status"] = "completed"
                    payload["findings"] = [
                        {
                            "severity": "P2",
                            "location": "state.rs:1",
                            "summary": "Build location is fixed",
                            "evidence": "The build uses a hard-coded output path.",
                            "remediation": "Read the configured destination.",
                        }
                    ]
            _accept({**lifecycle, "journal_path": args.journal}, item, payload)
    if barrier:
        independent = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "independent-review")
        _compile_repair_fixture_entry(independent, lifecycle, args.journal)
    change = {
        "node_id": validator["node_id"],
        "from": str(old),
        "to": "target",
        "exclusive": True,
        "quiescent": True,
        "maintainer_decision": "Keep disposable products in the ignored project target for clean.",
        "command_policy": [
            {"command": commands[0], "disposition": "blocked", "reason": "External builds disallowed"},
            {"command": commands[1], "disposition": "allowed", "reason": "Inspected unchanged workload"},
        ],
        "execution_prerequisites": [
            {"node_id": validator["node_id"], "executables": ["env", sys.executable], "native_available": True, "reason": "fixture host"}
        ],
        "cache_paths": [],
    }
    return {**lifecycle, "artifact_store": str(tmp_path / "revision"), "build_directory_change": change}, args, validator, root


@pytest.mark.parametrize("build_name", ["build cache", "build-é"])
def test_relocation_reopens_ordered_independent_review(tmp_path: Path, build_name: str) -> None:
    request, args, _, _ = _fixture(tmp_path, barrier=True, build_name=build_name)
    result = runtime.reconcile_validation_requirements(request, args)
    lifecycle = result["lifecycle_input"]
    entries = json.loads(Path(result["dispatches_path"]).read_bytes())["dispatches"]
    independent = next(item for item in entries if item["dispatch"]["mode"] == "independent-review")
    assert independent["node_id"] in result["reinspect_node_ids"]
    assert independent["node_id"] not in result["retained_node_ids"]
    journal = Path(result["journal_path"])
    for entry in entries:
        if entry["node_id"] in result["reinspect_node_ids"] and entry["dispatch"]["mode"] == "audit":
            _compile_repair_fixture_entry(entry, lifecycle, journal)
    _compile_repair_fixture_entry(independent, lifecycle, journal)


def test_relocation_retains_finding_after_clean_reinspection(tmp_path: Path) -> None:
    request, args, _, _ = _fixture(tmp_path, finding=True)
    result = runtime.reconcile_validation_requirements(request, args)
    lifecycle = result["lifecycle_input"]
    plan = runtime._graph_plan(lifecycle["plan"])
    entries = json.loads(Path(result["dispatches_path"]).read_bytes())["dispatches"]
    (audit,) = [item for item in entries if item["node_id"] in result["reinspect_node_ids"]]
    source = _compile_repair_fixture_entry(audit, lifecycle, Path(result["journal_path"]))
    current = json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"]
    assert current["findings"] == []
    history, _, blockers = runtime._delivery_history_status(plan, {audit["node_id"]: current}, tuple(lifecycle["source_state"]), document=lifecycle)
    assert any("needs reconciliation" in blocker for blocker in blockers)
    assert history[0]["findings"][0]["summary"] == "Build location is fixed"


def test_preflight_change_releases_only_replacement_and_synthesis(tmp_path: Path) -> None:
    request, args, original, root = _fixture(tmp_path)
    saved = args.dispatches.read_bytes(), args.journal.read_bytes()
    result = runtime.reconcile_validation_requirements(request, args)
    assert result["status"] == "relocated"
    with pytest.raises(ValueError, match="superseded"):
        runtime.timing_documents(original["dispatch"], {})
    assert (args.dispatches.read_bytes(), args.journal.read_bytes()) == saved
    assert result["retained_node_ids"]
    assert len(result["reinspect_node_ids"]) == 1
    assert result["validation_reconciliation"]["blockers"] == []
    assert result["validation_reconciliation"]["requirements"][0]["build_directory_binding"]
    lifecycle = result["lifecycle_input"]
    journal = Path(result["journal_path"])
    entries = json.loads(Path(result["dispatches_path"]).read_bytes())
    validator = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "validation")
    dispatch = validator["dispatch"]
    assert dispatch["evidence_id"] != original["dispatch"]["evidence_id"]
    assert dispatch["validation_unit"]["features"] == ["log"]
    assert dispatch["timing_prerequisite"]["write_paths"] == {str(root / "target"): "directory"}
    before = runtime.capture_workspace_snapshot(dispatch)
    run, elapsed = _run_fixture_launch(validator, 0)
    assert run.returncode == 0, run.stderr
    assert (root / "target/product").read_bytes() == b"once"
    assert not Path(request["build_directory_change"]["from"]).exists()
    after = runtime.capture_workspace_snapshot(dispatch)
    payload = _execution_payload(validator, "passed", 0, elapsed)
    payload["executions"][0]["artifact_paths"] = ["target"]
    state = lifecycle["source_state"]
    content, metadata = runtime.compile_validation(
        {
            "dispatch": {**dispatch, "before_state": state, "after_state": state, "workspace_before": before["records"], "workspace_after": after["records"]},
            "payload": payload,
        }
    )
    Path(validator["artifact_path"]).write_bytes(content)
    Path(validator["metadata_path"]).write_text(json.dumps(metadata))
    runtime.append_journal_event(journal, lifecycle, runtime.JournalEventRequest(validator["node_id"], "accepted", source=validator))
    for _ in entries["dispatches"]:
        events, _, _ = runtime.read_execution_journal(journal, plan=runtime._graph_plan(lifecycle["plan"]), source_state=tuple(state))
        ready = runtime.next_ready_nodes({**lifecycle, "current_source_state": state}, journal_events=events, dispatch_set=entries)
        if ready["complete"]:
            break
        for entry in ready["ready_dispatches"]:
            assert entry["dispatch"]["mode"] != "validation"
            _compile_repair_fixture_entry(entry, lifecycle, journal)
    proof = _finalize_fixture_proof({**result, "capture_path": result["current_capture_path"]}, output=tmp_path / "final.json")
    assert proof["repository_validation_status"] == "passed"
    assert proof["graph_proof_status"] == "complete"


@pytest.mark.parametrize("boundary", ["_migrate_validation_journal", "materialize_dispatches"])
def test_failed_relocation_preparation_keeps_parent_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    request, args, original, _ = _fixture(tmp_path)
    timing = Path(original["dispatch"]["timing_prerequisite"]["manifest_path"]).with_suffix(".superseded.json")

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError(boundary)

    with monkeypatch.context() as local:
        local.setattr(runtime, boundary, fail)
        with pytest.raises(ValueError, match=boundary):
            runtime.reconcile_validation_requirements(request, args)
    assert not timing.exists()
    assert runtime._review_stop_reason(request) is None
    store = Path(request["artifact_store"])
    (archive,) = store.rglob("dispatches.json")
    assert archive.parent.name.startswith("build-history-")
    assert archive.read_bytes() == args.dispatches.read_bytes()
    assert not list(store.glob("validation-relocated-*/artifacts"))
    changed = {**request, "artifact_store": str(tmp_path / "corrected")}
    assert runtime.reconcile_validation_requirements(changed, args)["status"] == "relocated"


@pytest.mark.parametrize("boundary", ["timing", "parent", "lifecycle.json", "continuation.json"])
def test_interrupted_relocation_resumes_only_the_same_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    request, args, original, _ = _fixture(tmp_path)
    timing = Path(original["dispatch"]["timing_prerequisite"]["manifest_path"]).with_suffix(".superseded.json")
    parent = runtime._audit_replacement_marker(runtime._graph_plan(request["plan"]))
    store = Path(request["artifact_store"])
    write = runtime._write_bytes_atomically_once

    def interrupt(path: Path, *values: Any, **options: Any) -> bool:
        created = write(path, *values, **options)
        if path == {"timing": timing, "parent": parent}.get(boundary) or (path.name == boundary and path.parent.name.startswith("validation-relocated-")):
            raise InterruptedError(boundary)
        return created

    with monkeypatch.context() as local:
        local.setattr(runtime, "_write_bytes_atomically_once", interrupt)
        with pytest.raises(InterruptedError, match=boundary):
            runtime.reconcile_validation_requirements(request, args)
    with pytest.raises(ValueError, match="superseded"):
        runtime.timing_documents(original["dispatch"], {"shell_argv": ["/bin/sh", "-c"]})
    if list(store.glob("validation-relocated-*/lifecycle.json")):
        assert "superseded" in (runtime._review_stop_reason(request) or "")
    changed = {**request, "artifact_store": str(store.with_name("different"))}
    with pytest.raises(ValueError, match=r"superseded|non-identical"):
        runtime.reconcile_validation_requirements(changed, args)
    result = runtime.reconcile_validation_requirements(request, args)
    assert result["status"] == "relocated"
    assert list(store.glob("validation-relocated-*/continuation.json")) == [Path(result["continuation_path"])]
    assert json.loads(parent.read_bytes())["continuation_path"] == result["continuation_path"]


def test_relocation_requires_matching_preflight_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, args, _, _ = _fixture(tmp_path)
    monkeypatch.setattr(runtime, "preflight_validation", lambda _request: {"units": []})
    with pytest.raises(ValueError, match=r"preflight.*validation unit"):
        runtime.reconcile_validation_requirements(request, args)
    assert not Path(request["artifact_store"]).exists()


def test_relocation_requires_matching_prior_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request, args, _, _ = _fixture(tmp_path)
    result = runtime.reconcile_validation_requirements(request, args)
    plan = runtime._graph_plan(result["lifecycle_input"]["plan"])
    (unit,) = plan.coalesced_validation_units
    recovery = result["lifecycle_input"]["plan"]["validation_recoveries"][-1]
    assert recovery["checks_started"] is False
    retained = recovery["retained_audits"]
    evidence_id = min(retained)
    monkeypatch.setattr(runtime, "_probe_snapshot", lambda *_args: b'{"plan":{"coalesced_validation_units":[]}}')
    with pytest.raises(ValueError, match=r"preserved plan.*validation unit"):
        runtime._previous_validation(plan, unit, {"evidence_id": evidence_id, "artifact_digest": retained[evidence_id]})


def test_relocation_preserves_shell_assignment_syntax(tmp_path: Path) -> None:
    request, _, original, root = _fixture(tmp_path)
    change = request["build_directory_change"]
    old, new = change["command_policy"]
    old["command"] = f"CARGO_TARGET_DIR={shlex.quote(change['from'])} MODE=test cargo test"
    new["command"] = f"CARGO_TARGET_DIR={shlex.quote(str(root / 'target'))} 'MODE=test' cargo test"
    unit = replace(runtime._validation_unit(original["dispatch"]["validation_unit"]), commands=(old["command"],))
    rule = checked_rule({original["node_id"]: original}, unit, change, root)
    with pytest.raises(ValueError, match="exact workload"):
        relocated_unit(unit, change, root, rule=rule)
    new["command"] = new["command"].replace("'MODE=test'", "MODE=test")
    assert relocated_unit(unit, change, root, rule=rule).commands == (new["command"],)


def test_build_change_cannot_override_grants_or_isolation(tmp_path: Path) -> None:
    request, _, original, root = _fixture(tmp_path)
    change = request["build_directory_change"]
    unit = runtime._validation_unit(original["dispatch"]["validation_unit"])
    entries = {original["node_id"]: original}
    rule = checked_rule(entries, unit, change, root)
    with pytest.raises(ValueError, match="unchanged isolation"):
        relocated_unit(replace(unit, requires_isolation=True), change, root, rule=rule)
    for location in (Path(change["from"]), root / "target"):
        entries["other"] = {"dispatch": {"timing_prerequisite": {"write_paths": {str(location / "shared"): "directory"}}}}
        with pytest.raises(ValueError, match="shared build directory grant"):
            checked_rule(entries, unit, change, root)


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("reason", "maintainer decision"),
        ("features", "exact workload"),
        ("path", "to.*target"),
        ("link", "source changed during external reconciliation"),
        ("ignored-link", "aliased or unsafe build directory"),
        ("active", "quiescent execution"),
        ("receipt", "unstarted validator"),
        ("shared", "exclusive"),
        ("permissions", "permission requirement"),
        ("source", "captur|source"),
        ("old-link", "Cannot use validator output"),
        ("new-link", "Cannot use validator output"),
        ("redirect", "literal command"),
    ],
)
def test_preflight_change_refuses_unsafe_or_started_work(tmp_path: Path, defect: str, message: str) -> None:
    request, args, original, root = _fixture(tmp_path, ignore_rule="/target" if defect == "ignored-link" else "/target/")
    change = request["build_directory_change"]
    if defect == "reason":
        change["maintainer_decision"] = " "
    elif defect in {"features", "redirect"}:
        change["command_policy"][1]["command"] += " --skip tests" if defect == "features" else " > undeclared.log"
    elif defect == "path":
        change["to"] = "../target"
    elif defect in {"link", "ignored-link"}:
        (root / "target").symlink_to(tmp_path, target_is_directory=True)
    elif defect in {"old-link", "new-link"}:
        location = Path(change["from"]) if defect == "old-link" else root / "target"
        location.mkdir()
        (location / "borrowed").symlink_to(root / "tool.py")
    elif defect == "active":
        runtime.append_journal_event(args.journal, request, runtime.JournalEventRequest(original["node_id"], "in-flight"))
    elif defect == "receipt":
        manifest = Path(original["dispatch"]["timing_prerequisite"]["manifest_path"])
        manifest.with_name(f"{original['node_id']}.timing-0.receipt.jsonl").write_text("attempted")
    elif defect == "shared":
        change["exclusive"] = False
    elif defect == "permissions":
        change["execution_prerequisites"][0]["sandbox_permissions"] = "require_escalated"
    else:
        (root / "tool.py").write_text("changed")
    with pytest.raises(ValueError, match=message):
        runtime.reconcile_validation_requirements(request, args)
    assert not list((tmp_path / "revision").rglob("continuation.json"))
