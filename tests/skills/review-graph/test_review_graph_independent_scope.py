"""A baseline repair requires its complete change, without inventing context reads."""

import json
import shlex
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_plan import plan_from_document
from test_support_review_graph import ROUTING_CATALOG, SKILL_ROOT, _captured_rust_repository, _json_plan, _sparse_plan_document
from test_support_review_graph_evidence import _compact_independent_payload
from test_support_review_graph_lifecycle import _baseline_mutation_fixture


def _repair(tmp_path: Path, comparison: str = "commit", *, instructions: bool = False) -> dict[str, Any]:
    """Build a repair request spanning modified and newly created paths in a real checkout."""
    git, repository, template, before, plan = _baseline_mutation_fixture(tmp_path, instructions=instructions)
    (repository / "tool.py").write_text("value = 2\n")
    (repository / "new.txt").write_text("new untracked input\n")
    template["routing_overrides"].append(
        {
            "catalog_id": "repo.tooling",
            "disposition": "selected",
            "reason": "The repair adds a repository input contract outside the Python implementation",
            "applicability_evidence": ["new.txt is a new repository input"],
            "review_surface": ["new.txt"],
            "owners": ["tooling"],
        }
    )
    (repository / "LICENSE").unlink()
    base = before["head"] if comparison == "commit" else "HEAD"
    if comparison == "omitted":
        template.pop("concrete_change_target", None)
        template.pop("change_target", None)
    elif comparison == "baseline":
        template.update(concrete_change_target=False)
        template.pop("change_target", None)
    else:
        template.update(concrete_change_target=True, change_target=f"git --no-pager diff {base} -- .")
    after = _scope_data(git, repository, "baseline", None, ())
    return {
        "plan": _json_plan(plan),
        "source_state": [before[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")],
        "previous_capture": before,
        "new_capture": after,
        "planning_template": template,
        "authorization_before": "review-only",
        "authorization_after": "review-and-fix",
        "repair_epoch": 1,
        "changed_paths": ["LICENSE", "new.txt", "tool.py"],
        "artifact_store": str(tmp_path / "repair"),
        "state_verification_command": "capture_scope.py --mode baseline",
    }


@pytest.mark.parametrize("comparison", ["commit", "HEAD", "omitted", "baseline"])
def test_baseline_repair_publishes_complete_change_and_separate_context(tmp_path: Path, comparison: str) -> None:
    request = _repair(tmp_path, comparison)
    result = runtime.advance_after_mutation(request)
    entries = result["dispatch_set"]["dispatches"]
    entry = next(item for item in entries if item["dispatch"]["mode"] == "independent-review")
    dispatch = entry["dispatch"]
    assert dispatch["planned_paths"] == ["LICENSE", "new.txt", "tool.py"]
    if comparison in {"omitted", "baseline"}:
        assert dispatch["change_target"].startswith(f"git --no-pager diff {request['previous_capture']['head']} -- ")
    assert "cliff.toml" in result["capture"]["captured_scope_paths"]
    assert any("state.rs" in item["dispatch"]["owned_paths"] for item in entries if item["dispatch"]["mode"] == "audit")
    payload = _compact_independent_payload(dispatch)
    payload["nearby_contract_owners"].append("cliff.toml")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    content, metadata = runtime.compile_independent_payload(
        {"dispatch": {**dispatch, "before_state": result["new_source_state"], "after_state": result["new_source_state"]}, "payload": payload}
    )
    assert metadata["evidence"]["status"] == "no-findings"
    assert b"LICENSE, new.txt, tool.py" in content
    assert json.loads(Path(entry["worker_payload_path"]).read_bytes()) == payload


def test_independent_grouped_reads_keep_one_invocation_and_all_dependencies(tmp_path: Path) -> None:
    result = runtime.advance_after_mutation(_repair(tmp_path, instructions=True))
    entries = result["dispatch_set"]["dispatches"]
    entry = next(item for item in entries if item["dispatch"]["mode"] == "independent-review")
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _compact_independent_payload(dispatch)
    context = dispatch["instruction_context"]
    guide = str(Path(dispatch["repository_root"]) / "AGENTS.md")
    read = shlex.join([*context["read_command"], "--path", guide, "--chunk", "0"])
    group = read + "\ncat -- tool.py\nsed -n '1,20p' cliff.toml\n"
    payload["commands_executed"] = [group]
    for field, value in (("branches", group), ("commands_executed", [" \n "])):
        with pytest.raises(ValueError, match=field):
            runtime.review_worker_payload_write(contract, json.dumps({**payload, field: value}).encode())
    peer = next(item for item in entries if item["dispatch"]["mode"] == "audit")
    with pytest.raises(ValueError, match="another node"):
        runtime.review_worker_payload_write(contract, json.dumps({**payload, "commands_executed": [group + "cat " + peer["worker_input_path"]]}).encode())
    content = json.dumps(payload, indent=2).encode()
    runtime.publish_worker_payload_bytes(contract, content)
    assert Path(entry["worker_payload_path"]).read_bytes() == content
    state = result["new_source_state"]
    native, metadata = runtime.compile_independent_payload({"dispatch": {**dispatch, "before_state": state, "after_state": state}, "payload": payload})
    assert tuple(metadata["expectation"]["audit_input_identity"]["command_read_paths"]) == ("cliff.toml", "tool.py")
    Path(entry["artifact_path"]).write_bytes(native)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    source = runtime._load_evidence_source(entry, require_normalized=True)
    assert isinstance(source, runtime.LoadedReviewSource)
    record = source.to_document()
    assert record is not None
    assert record["commands_executed"] == [group]
    assert record["protocol_commands"] == [group]
    manifest = context["manifest"]
    assert dict(record["runtime_inputs"])[manifest["path"]] == manifest["digest"]


@pytest.mark.parametrize("scope", ["branch", "baseline-repair"])
def test_verified_change_requires_a_concrete_review_target(tmp_path: Path, scope: str) -> None:
    if scope == "branch":
        capture = _captured_rust_repository(tmp_path, branch=True)
        document = bootstrap_document(capture, _sparse_plan_document())
        assert "change_target" not in document
    else:
        request = _repair(tmp_path, "baseline")
        capture = request["new_capture"]
        document = bootstrap_document(capture, request["planning_template"])
        document["planning_purpose"] = "repair-verification"
    assert document["concrete_change_target"] is False
    with pytest.raises(ValueError, match="verified changes require concrete_change_target"):
        plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=Path(capture["repository_root"]))


def test_initial_baseline_can_inventory_a_dirty_checkout_without_a_comparison(tmp_path: Path) -> None:
    request = _repair(tmp_path, "baseline")
    capture = request["new_capture"]
    document = bootstrap_document(capture, request["planning_template"])
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=Path(capture["repository_root"]))
    assert "new.txt" in capture["untracked_paths"]
    assert plan.dispatch_allowed, plan.blockers
    assert all(node.mode != "independent-review" for node in plan.actual_worker_nodes)


@pytest.mark.parametrize("mode", ["staged", "worktree"])
def test_bootstrap_binds_comparison_to_selected_git_side(mode: str) -> None:
    capture = {"capture_mode": mode, "head": "a" * 40, "captured_scope_paths": ["literal [a].py"], "requested_paths": ["literal [a].py"]}
    document = bootstrap_document(capture, {})
    assert document["concrete_change_target"] is True
    assert shlex.split(document["change_target"]) == [
        "git",
        "--literal-pathspecs",
        "diff",
        *(["--cached"] if mode == "staged" else []),
        capture["head"],
        "--",
        "literal [a].py",
    ]


@pytest.mark.parametrize("ledger", ["files_inspected", "nearby_contract_owners"])
def test_redirected_retry_preserves_distinct_independent_paths_in_order(tmp_path: Path, ledger: str) -> None:
    result = runtime.advance_after_mutation(_repair(tmp_path))
    entry = next(item for item in result["dispatch_set"]["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_independent_payload(dispatch)
    payload["nearby_contract_owners"].extend(["cliff.toml", "state.rs"])
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    paths = payload[ledger]
    first.write_bytes(json.dumps({**payload, ledger: [paths[0], *paths]}).encode())
    with pytest.raises(ValueError, match=ledger):
        runtime.publish_worker_payload_bytes(contract, first.read_bytes())
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps({**payload, ledger: paths[::-1]}).encode())
    with pytest.raises(ValueError, match="publication correction"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
    assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()


def test_independent_schema_retry_preserves_the_original_judgment(tmp_path: Path) -> None:
    result = runtime.advance_after_mutation(_repair(tmp_path))
    entry = next(item for item in result["dispatch_set"]["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_independent_payload(dispatch)
    payload.update(status="blocked", limitations=["Inspection incomplete"], publication_inputs=[{"operation": "publish", "path": str(first)}])
    rejected = json.dumps({**payload, "unknown_field": True}).encode()
    first.write_bytes(rejected)
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field"):
        runtime.publish_worker_payload_bytes(contract, rejected)
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    for change in ({"status": "no-findings", "limitations": []}, {"tests": "All tests passed."}):
        second.write_bytes(json.dumps({**payload, **change}).encode())
        with pytest.raises(ValueError, match="publication correction"):
            runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(json.dumps(payload).encode())
    assert runtime.publish_worker_payload_bytes(contract, second.read_bytes())["status"] == "published"
    assert first.read_bytes() == rejected
    assert Path(contract["worker_payload_path"]).read_bytes() == second.read_bytes()


@pytest.mark.parametrize("missing", ["LICENSE", "new.txt", "tool.py"])
def test_repair_cannot_publish_without_each_changed_or_untracked_file(tmp_path: Path, missing: str) -> None:
    result = runtime.advance_after_mutation(_repair(tmp_path))
    entry = next(item for item in result["dispatch_set"]["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    payload = _compact_independent_payload(entry["dispatch"])
    payload["files_inspected"].remove(missing)
    for check in payload["adversarial_checks"]:
        check["inspected_paths"].remove(missing)
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    with pytest.raises(ValueError, match="files_inspected must equal"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("damage", ["narrow-routing", "stale-source", "hidden-untracked"])
def test_repair_scope_comes_from_verified_source(tmp_path: Path, damage: str) -> None:
    request = _repair(tmp_path)
    repository = Path(request["new_capture"]["repository_root"])
    document = bootstrap_document(request["new_capture"], request["planning_template"])
    document["planning_purpose"] = "repair-verification"
    if damage == "narrow-routing":
        document["routing_overrides"].append(
            {
                "catalog_id": "repo.independent",
                "disposition": "selected",
                "reason": "Inspect the selected repair.",
                "applicability_evidence": ["Concrete repair target."],
                "review_surface": ["tool.py"],
            }
        )
    elif damage == "stale-source":
        (repository / "tool.py").write_text("value = 3\n")
    else:
        document = deepcopy(document)
        document["untracked_paths"] = []
        plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
        assert "new.txt" in next(node.coverage for node in plan.actual_worker_nodes if node.mode == "independent-review")
        return
    with pytest.raises(ValueError, match=r"omits changed or untracked paths|does not match independent recapture"):
        plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)


@pytest.mark.parametrize("field", ["source_mutated", "git_mutated", "command_policy_attested"])
def test_independent_review_cannot_retract_noncompliance(tmp_path: Path, field: str) -> None:
    result = runtime.advance_after_mutation(_repair(tmp_path))
    entry = next(item for item in result["dispatch_set"]["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    dispatch = entry["dispatch"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _compact_independent_payload(dispatch)
    payload["publication_inputs"] = [{"operation": "publish", "path": str(first)}]
    rejected = json.dumps({**payload, field: not payload[field]}).encode()
    first.write_bytes(rejected)
    with pytest.raises(runtime.SchemaValidationError, match=field) as error:
        runtime.publish_worker_payload_bytes(contract, rejected)
    assert getattr(error.value, "retry_allowed", None) is False
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(second)})
    second.write_bytes(json.dumps(payload).encode())
    with pytest.raises(ValueError, match="publication correction"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    assert first.read_bytes() == rejected
    assert not Path(contract["worker_payload_path"]).exists()
