"""Workflow cost, prerequisite, and continuation regressions without Git mutations."""

import json
import subprocess
from argparse import Namespace
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
import review_graph_runtime as runtime
from research_repo_tools.process import ExecutableNotFoundError
from review_graph_citations import DoiRequest, ParsedBibliography
from review_graph_metrics import projected_waves, source_demand
from review_graph_plan import ValidationArtifact, validation_requirements_from_document
from review_graph_replay import benchmark_fixture, replay_trial
from test_support_review_graph import (
    SKILL_ROOT,
    _captured_rust_repository,
    _compile_timed_fixture,
    _json_plan,
    _sparse_plan,
    _sparse_plan_document,
    _worker_input_document,
    _worker_input_fixture,
)
from test_support_review_graph_evidence import _compact_audit_payload, _execution_payload
from test_support_review_graph_lifecycle import _late_validation_fixture, _late_validation_plan, _late_validation_requirement
from test_support_review_graph_scheduling import _preflight_request


def test_wave_projection_serializes_revalidation_alongside_ready_audits() -> None:
    modes = {"R": "revalidation", "A": "audit", "B": "audit"}
    nodes = [{"node_id": key, "mode": mode, "predecessors": []} for key, mode in modes.items()]
    waves = projected_waves(iter(nodes), 3)
    assert sorted(waves) == [["A", "B"], ["R"]]


def test_replay_rejects_consistent_corruption_of_seeded_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = runtime.compile_review

    def corrupt(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
        content, metadata = original(document)
        for finding in metadata["normalized_record"]["findings"]:
            finding["evidence"] = "Consistent corruption."
        return content, metadata

    monkeypatch.setattr(runtime, "compile_review", corrupt)
    document = benchmark_fixture(tmp_path / "repository")
    with pytest.raises(ValueError, match="seeded findings"):
        replay_trial(document, tmp_path / "trial")


def test_benchmark_preserves_catalog_independence_findings_and_measures_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    document = benchmark_fixture(Path("repository"))
    assert Path(document["repository_root"]) == tmp_path.resolve() / "repository"
    nodes = document["plan"]["actual_worker_nodes"]
    assert Counter(node["mode"] for node in nodes) == {"audit": 10, "validation": 3, "independent-review": 1, "synthesis": 2}
    assert document["plan"]["routing_catalog_closed"]
    manifest = replay_trial(document, tmp_path / "trial")
    metrics = manifest["metrics"]
    assert len(manifest["findings"]) == 4
    style = next(entry["dispatch"] for entry in manifest["dispatches"]["dispatches"] if entry["dispatch"].get("skill_id") == "python-style-hygiene")
    repository = tmp_path / "repository"
    assert style["mode"] == "audit"
    assert set(style["owned_paths"]) == {path.relative_to(repository).as_posix() for path in repository.rglob("*.py")}
    assert len(manifest["receipts"]) == 10
    assert metrics["scripted_reads"]["source_file_reads"] == 18  # Independent review reads every source directly.
    assert metrics["scripted_reads"]["repeated_source_file_reads"] == 0
    assert metrics["coordinator_api_operations"] == 23
    assert metrics["model_review_seconds"] is None
    assert sum(metrics["per_worker_input_bytes"].values()) == metrics["worker_input_bytes"]
    assert metrics["default_cli_output_bytes"] == metrics["coordinator_result_bytes"] < metrics["full_result_bytes"]
    assert metrics["repeated_validation_identity_bytes"] == 0
    assert metrics["independent_protocol_replay"] == {"publication_attempts": 1, "formatting_only_retries": 0, "coordinator_api_operations": 2}
    assert metrics["optional_coverage_protocol_replay"] == {"partitioned_workers": 10, "publication_attempts": 10, "formatting_only_retries": 0}
    telemetry = manifest["dispatches"]["telemetry"]
    assert telemetry["source_demand"]["distinct_paths"] == 18
    assert telemetry["source_demand"]["repeated_file_reads"] > 0
    waves = telemetry["projected_waves"]
    completed: set[str] = set()
    by_id = {node["node_id"]: node for node in nodes}
    for wave in waves:
        assert 1 <= len(wave) <= 4
        assert all(set(by_id[node_id]["predecessors"]) <= completed for node_id in wave)
        completed.update(wave)
    assert completed == set(by_id)
    assert telemetry["observed_review_seconds"] is None


def test_large_fixture_measures_compact_transport_without_git_history(tmp_path: Path) -> None:
    document = benchmark_fixture(tmp_path / "repository", scale=20)
    manifest = replay_trial(document, tmp_path / "trial")
    metrics = manifest["metrics"]
    assert manifest["dispatches"]["telemetry"]["source_demand"]["distinct_paths"] == 265
    assert len(manifest["findings"]) == 4
    assert metrics["coordinator_result_bytes"] < metrics["full_result_bytes"] / 10
    assert metrics["embedded_validation_identity_bytes"] == metrics["repeated_validation_identity_bytes"] == 0
    assert metrics["shared_validation_identity_bytes"] > 0
    assert metrics["independent_protocol_replay"] == {"publication_attempts": 1, "formatting_only_retries": 0, "coordinator_api_operations": 2}


def test_dotted_trial_names_keep_independent_materialization_records(tmp_path: Path) -> None:
    document = benchmark_fixture(tmp_path / "repository")
    for name in ("trial.1", "trial.2"):
        replay_trial(document, tmp_path / name)
    for name in ("trial.1", "trial.2"):
        store = tmp_path / name
        assert json.loads((tmp_path / f"{name}.input.json").read_bytes())["artifact_store"] == str(store)
        output = json.loads((tmp_path / f"{name}.output.json").read_bytes())
        assert output["dispatches"]
        assert all(Path(entry["artifact_path"]).parent == store for entry in output["dispatches"])


@pytest.mark.parametrize("field", ["worker_payload_digest", "worker_payload_path"])
def test_benchmark_rejects_mismatched_publication_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    document = benchmark_fixture(tmp_path / "repository")
    publish = runtime.publish_worker_payload_bytes

    def mismatched_receipt(contract: dict[str, Any], content: bytes) -> dict[str, Any]:
        """Corrupt the digest or destination in a receipt returned by a successful publication."""
        receipt = publish(contract, content)
        receipt[field] = "sha256:" + "0" * 64 if field == "worker_payload_digest" else str(tmp_path / "wrong-payload.json")
        return receipt

    monkeypatch.setattr(runtime, "publish_worker_payload_bytes", mismatched_receipt)
    with pytest.raises(ValueError, match="publication receipt does not match"):
        replay_trial(document, tmp_path / "trial")


def test_source_demand_counts_files_under_symlinked_root_without_following_escapes(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    content = b"source fixture\n"
    (repository / "sample.py").write_bytes(content)
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"outside fixture\n")
    (repository / "escape.py").symlink_to(outside)
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(repository, target_is_directory=True)
    nodes = [{"mode": "audit", "coverage": ["sample.py", "escape.py"]}, {"mode": "independent-review", "coverage": ["sample.py"]}]

    demand = source_demand(nodes, linked_root)

    assert demand["distinct_source_bytes"] == len(content)
    assert demand["planned_source_bytes"] == 2 * len(content)
    assert demand["unavailable_paths"] == ["escape.py"]
    assert demand["overlapping_paths"] == {"sample.py": 2}


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_wave_projection_rejects_invalid_capacity(limit: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        projected_waves([], limit)


def test_wave_projection_rejects_duplicate_node_ids() -> None:
    node = {"node_id": "A", "mode": "audit", "predecessors": []}
    with pytest.raises(ValueError, match=r"duplicate node_id.*A"):
        projected_waves([node, {**node, "mode": "validation"}], 2)


@pytest.mark.parametrize("early", [["missing"], ["A", "A"]])
def test_wave_projection_requires_distinct_existing_early_nodes(early: list[str]) -> None:
    with pytest.raises(ValueError, match="early_validation"):
        projected_waves([{"node_id": "A", "mode": "validation", "predecessors": []}], 1, early_validation=early)


@pytest.mark.parametrize("defect", ["executable", "empty-executables", "native", "directory", "uninspected"])
def test_preflight_detects_executor_blockers_without_running_commands(tmp_path: Path, defect: str) -> None:
    request = _preflight_request(tmp_path)
    if defect == "executable":
        request["execution_prerequisites"][0]["executables"] = [str(tmp_path / "missing-executable")]
    elif defect == "empty-executables":
        request["execution_prerequisites"][0]["executables"] = []
    elif defect == "native":
        request["execution_prerequisites"][0].update(native_available=False, reason="Windows runner unavailable")
    elif defect == "directory":
        request["plan"]["coalesced_validation_units"][0]["working_directories"] = [str(tmp_path / "missing")]
    else:
        request.pop("execution_prerequisites")
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    assert report["units"][0]["execution_blockers"]
    assert report["units"][0]["repository_findings"] == []
    assert report["units"][0]["configuration_errors"] == []
    assert not list(tmp_path.iterdir())


def _planned_report(root: Path, report: Path) -> runtime.DoiPlan:
    markdown = root / "REFERENCES.md"
    markdown.write_text("DOI: https://doi.org/10.1234/example", encoding="utf-8")
    request = DoiRequest(str(markdown), None, str(report))
    return runtime.DoiPlan.build(request, ParsedBibliography.read(request.inputs))


def test_doi_report_declaration_cannot_be_a_link_to_a_fresh_destination(tmp_path: Path) -> None:
    root, proof = tmp_path / "repo", tmp_path / "proof"
    root.mkdir()
    proof.mkdir()
    report = proof / "references.json"
    alias = proof / "alias.json"
    alias.symlink_to(report)
    unit = runtime._graph_plan(_preflight_request(root)["plan"]).coalesced_validation_units[0]
    check = replace(
        unit,
        commands=(),
        doi_plan=_planned_report(root, report),
        canonical_recipe=None,
        allowed_artifacts=(ValidationArtifact(str(alias), "report", "outside-repository", "isolated-output-directory"),),
        isolation_root=str(proof),
    )
    errors = runtime.plan_validation_outputs({"check": check}, root, fresh={"check"}).blockers["check"]
    assert any("kind: report" in problem for problem in errors)
    assert not report.exists()


@pytest.mark.parametrize("destination", ["references.json", "readme.json"])
def test_doi_report_ownership_follows_declared_outputs(tmp_path: Path, destination: str) -> None:
    root = tmp_path.parent / f"{tmp_path.name}-isolated"
    report = root / "references.json"
    unit = runtime._graph_plan(_preflight_request(tmp_path)["plan"]).coalesced_validation_units[0]
    artifact = ValidationArtifact(str(report), "report", "outside-repository", "isolated-output-directory")
    check = replace(
        unit, commands=(), doi_plan=_planned_report(tmp_path, report), canonical_recipe=None, allowed_artifacts=(artifact,), isolation_root=str(root)
    )
    sibling = replace(unit, allowed_artifacts=(replace(artifact, path=str(root / destination)),))
    errors = runtime.plan_validation_outputs({"first": check, "second": sibling}, tmp_path).blockers
    if destination == report.name:
        assert errors["first"] == errors["second"]
        (error,) = errors["first"]
        assert "distinct path" in error
    else:
        assert errors == {"first": [], "second": []}


def test_discovered_doi_report_must_stay_fresh_through_expansion_and_preflight(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    request = _preflight_request(repository)
    plan = runtime._graph_plan(request["plan"])
    report = tmp_path / "proof" / "report.json"
    report.parent.mkdir()
    planned = _planned_report(repository, report).to_document()
    discovery = {**_late_validation_requirement(), "working_directory": str(repository), "doi_plan": planned}
    del discovery["commands"]
    record = {"status": "completed", "evidence_id": "audit", "validation_requirements": [discovery]}
    late = _late_validation_plan()
    late.update(commands=[], working_directories=[str(repository)], isolation_root=str(report.parent))
    late["allowed_artifacts"] = [{"path": str(report), "kind": "report", "repository_status": "outside-repository"}]
    additions = {"source_state": late["source_state"], "validation_requirements": [late]}

    def expand() -> runtime.GraphPlan:
        return runtime._expanded_validation_plan(additions, plan, [record], repository, authorization="review-only")

    expanded = expand()
    request["plan"] = _json_plan(expanded)
    node = expanded.coalesced_validation_units[-1].node_id
    request["execution_prerequisites"].append({**request["execution_prerequisites"][0], "node_id": node})
    assert runtime.preflight_validation(request)["status"] == "ready"
    report.write_bytes(b"retained evidence")
    with pytest.raises(ValueError, match="already exists"):
        expand()
    blocked = runtime.preflight_validation(request)
    assert blocked["status"] == "blocked"
    (error,) = next(unit["configuration_errors"] for unit in blocked["units"] if unit["node_id"] == node)
    assert str(report) in error
    assert "already exists" in error
    assert report.read_bytes() == b"retained evidence"


@pytest.mark.parametrize("alias", ["report.json", "Report.json"])
def test_doi_reports_cannot_collide_with_another_validator(tmp_path: Path, alias: str) -> None:
    request = _preflight_request(tmp_path)
    root = tmp_path.parent / f"{tmp_path.name}-isolated"
    path = root / "report.json"
    artifact = ValidationArtifact(str(path), "report", "outside-repository", "isolated-output-directory")
    baseline = request["plan"]["coalesced_validation_units"][0]
    baseline.update(
        commands=[],
        doi_plan=_planned_report(tmp_path, path).to_document(),
        canonical_recipe=None,
        isolation_root=str(root),
        allowed_artifacts=[asdict(artifact)],
    )
    plan = runtime._graph_plan(request["plan"])
    late = _late_validation_plan()
    discovery = {**_late_validation_requirement(), "working_directory": str(tmp_path)}
    record = {"status": "completed", "evidence_id": "audit", "validation_requirements": [discovery]}

    def expand(output: Path) -> runtime.GraphPlan:
        planned = _planned_report(tmp_path, output).to_document()
        discovery.pop("commands", None)
        discovery["doi_plan"] = planned
        late.update(commands=[], working_directories=[str(tmp_path)], isolation_root=str(root))
        late["allowed_artifacts"] = [{"path": str(output), "kind": "report", "repository_status": "outside-repository"}]
        additions = {"source_state": late["source_state"], "validation_requirements": [late]}
        return runtime._expanded_validation_plan(additions, plan, [record], tmp_path, authorization="review-only")

    ordinary = {
        **late,
        "commands": ["coverage json"],
        "working_directories": [str(tmp_path)],
        "isolation_root": str(root),
        "allowed_artifacts": [{"path": str(root / alias), "kind": "report", "repository_status": "outside-repository"}],
    }
    ordinary_record = {**record, "validation_requirements": [{**discovery, "commands": ordinary["commands"]}]}
    with pytest.raises(ValueError, match="distinct path"):
        runtime._expanded_validation_plan(
            {"source_state": late["source_state"], "validation_requirements": [ordinary]}, plan, [ordinary_record], tmp_path, authorization="review-only"
        )

    expanded = expand(root / "readme.json")
    request["plan"] = _json_plan(expanded)
    planned = request["plan"]["coalesced_validation_units"]
    assert isinstance(planned, list)
    added = planned[-1]
    assert isinstance(added, dict)
    request["execution_prerequisites"].append({**request["execution_prerequisites"][0], "node_id": added["node_id"]})
    assert runtime.preflight_validation(request)["status"] == "ready"
    with pytest.raises(ValueError, match="distinct path"):
        expand(root / alias)
    added["commands"] = late["commands"]
    added["allowed_artifacts"] = [{**asdict(artifact), "path": str(root / alias)}]
    added["doi_plan"] = discovery["doi_plan"]
    units = runtime.preflight_validation(request)["units"]
    assert len(units) == 2
    for unit in units:
        (error,) = unit["configuration_errors"]
        assert "distinct path" in error
        assert str(path) in error
        assert all(item["node_id"] in error for item in units)
    assert not root.exists()


@pytest.mark.parametrize("kind", ["report", "log"])
@pytest.mark.parametrize("ignored", [False, True])
def test_typed_report_identity_uses_the_repository_root(tmp_path: Path, kind: str, *, ignored: bool) -> None:
    root = Path(_captured_rust_repository(tmp_path)["repository_root"]) if ignored else tmp_path
    request = _preflight_request(root)
    directory = root / "sub"
    directory.mkdir()
    store = root / "target" if ignored else tmp_path.parent / f"{tmp_path.name}-isolated"
    output = store / "citation output.json"
    planned = _planned_report(root, output)
    raw = _sparse_plan_document()["validation_requirements"][0]
    raw.update(commands=[], doi_plan=planned, working_directories=[str(directory)], canonical_recipe=None, isolation_root=None if ignored else str(store))
    raw["allowed_artifacts"] = [
        {"path": str(output.relative_to(root)) if ignored else str(output), "kind": kind, "repository_status": "ignored" if ignored else "outside-repository"}
    ]
    (requirement,) = validation_requirements_from_document({"validation_requirements": [raw]}, root)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(
        commands=[],
        doi_plan=planned.to_document(),
        working_directories=[str(directory)],
        canonical_recipe=None,
        isolation_root=raw["isolation_root"],
        allowed_artifacts=[asdict(requirement.allowed_artifacts[0])],
    )
    report = runtime.preflight_validation(request)
    late = runtime._late_validation_quality_blockers(requirement, repository_root=root, authorization="review-only")
    assert report["units"][0]["configuration_errors"] == list(late)
    assert report["status"] == ("ready" if kind == "report" else "blocked")
    if kind != "report":
        assert "kind: report" in late[0]
    assert not output.exists()


def test_preflight_rejects_shared_build_outputs_before_launch(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    request = _preflight_request(repository)
    output = tmp_path / "proof" / "target"
    artifact = ValidationArtifact(str(output), "build", "outside-repository", "isolated-output-directory")
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(allowed_artifacts=[asdict(artifact)], isolation_root=str(output.parent))
    member = output / "incremental" / "unit.o"
    member.parent.mkdir(parents=True)
    member.write_bytes(b"original")
    assert runtime.preflight_validation(request)["status"] == "ready"
    alias = tmp_path / "shared.o"
    alias.hardlink_to(member)
    result = runtime.preflight_validation(request)
    assert result["status"] == "blocked"
    [reason] = result["units"][0]["execution_blockers"]
    assert "hard link" in reason
    assert str(member) in reason
    assert alias.samefile(member)
    assert member.read_bytes() == b"original"


def test_preflight_checks_permitted_output_status_without_creating_it(tmp_path: Path) -> None:
    request = _preflight_request(tmp_path)
    isolation_root = tmp_path.parent / f"{tmp_path.name}-isolated"
    artifact = ValidationArtifact(str(isolation_root / "never-created-output"), "build", "outside-repository", "isolated-output-directory")
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(allowed_artifacts=[asdict(artifact)], isolation_root=str(isolation_root))
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    assert report["units"][0]["output_observations"] == [{"path": artifact.path, "exists": False, "repository_status": "outside-repository", "required": False}]
    unit["allowed_artifacts"] = [asdict(replace(artifact, repository_status="ignored", status_source="repository-rule", status_rule=".gitignore:1:build/"))]
    blocked = runtime.preflight_validation(request)
    assert blocked["status"] == "blocked"
    assert blocked["units"][0]["configuration_errors"] == [f"permitted output status differs from plan: {artifact.path}"]
    (isolation_root / "sub").mkdir(parents=True)
    unit["allowed_artifacts"] = [asdict(replace(artifact, path=str(isolation_root / "sub/../never-created-output")))]
    blocked = runtime.preflight_validation(request)
    assert blocked["status"] == "blocked"
    assert any("write path" in issue for issue in blocked["units"][0]["configuration_errors"])
    assert not Path(artifact.path).exists()


@pytest.mark.parametrize(
    ("error", "diagnostic"),
    [
        (OSError("Git classification unavailable"), "Git classification unavailable"),
        (ValueError("Git classification unavailable"), "Git classification unavailable"),
        (ExecutableNotFoundError("Git classification unavailable"), "Git classification unavailable"),
        (
            subprocess.CalledProcessError(128, ["git", "ls-files"], stderr=b"query failure\n"),
            "command failed with exit status 128: git ls-files\nstderr:\nquery failure",
        ),
        (
            subprocess.TimeoutExpired(["git", "ls-files"], 30, stderr=b"partial Git diagnostic\n"),
            "command timed out after 30 seconds: git ls-files\nstderr:\npartial Git diagnostic",
        ),
    ],
)
def test_preflight_reports_unavailable_output_classification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, diagnostic: str) -> None:
    request = _preflight_request(tmp_path)
    request["plan"]["coalesced_validation_units"][0]["expected_workspace_effects"] = ["output"]

    def unavailable_status(repository_root: Path, path: Path) -> str:
        raise error

    monkeypatch.setattr(runtime, "_git_path_status", unavailable_status)
    report = runtime.preflight_validation(request)

    assert report["status"] == "blocked"
    assert report["units"][0]["configuration_errors"] == [f"cannot inspect output output: {diagnostic}"]
    assert report["units"][0]["output_observations"] == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("escape", [False, True])
def test_preflight_resolves_isolated_relative_effects_and_rejects_escapes(tmp_path: Path, escape: bool) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    isolation_root = tmp_path / "isolated"
    isolation_root.mkdir()
    if escape:
        (isolation_root / "build").symlink_to(repository, target_is_directory=True)
    else:
        (isolation_root / "build").mkdir()
    (isolation_root / "build" / "output.txt").write_text("observed output", encoding="utf-8")
    request = _preflight_request(repository)
    request["plan"]["coalesced_validation_units"][0].update(
        requires_isolation=True, isolation_root=str(isolation_root), working_directories=[str(isolation_root)], expected_workspace_effects=["build/output.txt"]
    )

    report = runtime.preflight_validation(request)

    if escape:
        assert report["status"] == "blocked"
        assert any("inside the captured repository" in reason for reason in report["units"][0]["configuration_errors"])
    else:
        assert report["status"] == "ready"
        assert report["units"][0]["output_observations"] == [
            {"path": "build/output.txt", "exists": True, "repository_status": "outside-repository", "required": False}
        ]


@pytest.mark.parametrize("root_kind", ["missing", "inside-repository", "ancestor", "unrelated"])
def test_preflight_rejects_outside_artifacts_without_valid_isolation_root(tmp_path: Path, root_kind: str) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    request = _preflight_request(repository)
    roots = {"missing": None, "inside-repository": str(repository / "nested"), "ancestor": str(tmp_path), "unrelated": str(tmp_path / "unrelated")}
    artifact = ValidationArtifact(str(tmp_path / "isolated" / "output"), "build", "outside-repository", "isolated-output-directory")
    request["plan"]["coalesced_validation_units"][0].update(allowed_artifacts=[asdict(artifact)], isolation_root=roots[root_kind])

    report = runtime.preflight_validation(request)

    assert report["status"] == "blocked"
    assert any(f"cannot inspect output {artifact.path}:" in reason for reason in report["units"][0]["configuration_errors"])
    assert report["units"][0]["output_observations"] == []
    assert not Path(artifact.path).exists()


def test_planning_rejects_prose_effect_before_materialization() -> None:
    document = _sparse_plan_document()
    document["validation_requirements"][0]["expected_workspace_effects"] = ["writes build files and caches"]
    with pytest.raises(ValueError, match="expected_workspace_effects must name concrete ignored output paths"):
        validation_requirements_from_document(document, SKILL_ROOT.parents[2])


def test_successful_validation_may_leave_permitted_outputs_absent(tmp_path: Path) -> None:
    plan = _sparse_plan()
    artifact = ValidationArtifact(str(tmp_path / "never-created"), "build", "outside-repository", "isolated-output-directory")
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=(artifact,))
    plan = replace(plan, coalesced_validation_units=(unit,))
    document = _worker_input_document(tmp_path / "absent", plan)
    dispatches = runtime.materialize_dispatches(document)
    entry = next(item for item in dispatches["dispatches"] if item["node_id"] == unit.node_id)
    snapshot = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
    dispatch = {
        **entry["dispatch"],
        "before_state": document["source_state"],
        "after_state": document["source_state"],
        "workspace_before": snapshot,
        "workspace_after": snapshot,
    }
    payload = _execution_payload(entry, "passed", 0, "1s")
    _content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == "passed"
    absent = metadata["normalized_record"]["artifacts"][0]
    assert absent["artifact_digest_mode"] == "absent-v1"
    assert not Path(artifact.path).exists()
    payload["artifacts"] = [absent]
    with pytest.raises(ValueError, match="claims an artifact absent"):
        runtime.compile_validation({"dispatch": dispatch, "payload": payload})


@pytest.mark.parametrize("declared_prerequisites", [False, True])
def test_commandless_hosted_requirement_preflights_as_blocked(tmp_path: Path, declared_prerequisites: bool) -> None:
    request = _preflight_request(tmp_path)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=[], working_directories=[], canonical_recipe=None, planning_blocker="staged bytes have no hosted commit")
    request["execution_prerequisites"][0]["executables"] = []
    if not declared_prerequisites:
        request["execution_prerequisites"] = []
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    assert any("no hosted commit" in reason for reason in report["units"][0]["execution_blockers"])
    assert not any("executor" in reason for reason in report["units"][0]["execution_blockers"])
    assert report["units"][0]["configuration_errors"] == []


def test_expansion_continuation_can_reuse_previous_ready_directory(tmp_path: Path) -> None:
    _plan, _sources, lifecycle, dispatches, capture, journal = _late_validation_fixture(tmp_path)
    request = {**lifecycle, "artifact_store": str(tmp_path / "expanded")}
    args = Namespace(dispatches=dispatches, current_capture=capture, journal=journal)
    ready_dir = tmp_path / "ready"
    initial_input = tmp_path / "initial.json"
    initial_input.write_text(json.dumps({key: request[key] for key in ("plan", "source_state")}), encoding="utf-8")
    assert (
        runtime.main(
            [
                "next-ready",
                "--input",
                str(initial_input),
                "--journal",
                str(args.journal),
                "--dispatches",
                str(args.dispatches),
                "--current-capture",
                str(args.current_capture),
                "--output-dir",
                str(ready_dir),
            ]
        )
        == 0
    )
    original = {path: path.read_bytes() for path in ready_dir.iterdir()}
    expanded = runtime.reconcile_validation_requirements(
        {key: request[key] for key in ("plan", "source_state", "artifact_store")} | {"validation_requirements": [_late_validation_plan()]}, args
    )
    continuation = expanded["continuation"]
    assert Path(continuation["next_ready_output_dir"]) != ready_dir
    argv = [
        "next-ready",
        "--input",
        continuation["lifecycle_input_path"],
        "--journal",
        continuation["journal_path"],
        "--dispatches",
        continuation["dispatches_path"],
        "--current-capture",
        continuation["current_capture_path"],
        "--output-dir",
        str(ready_dir),
    ]
    assert runtime.main(argv) == 0
    assert len(list(ready_dir.iterdir())) == len(original) + 1
    assert all(path.read_bytes() == content for path, content in original.items())
    assert runtime.main(argv) == 0
    assert len(list(ready_dir.iterdir())) == len(original) + 1
    assert expanded["retained_node_ids"]


def test_combined_publication_preserves_binding_on_wrong_approval(tmp_path: Path) -> None:
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"].get("mode") == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(_compact_audit_payload(entry)).encode()
    with pytest.raises(ValueError, match="approval"):
        runtime.publish_worker_payload_bytes(contract, content, approval_identity="wrong-identity")
    assert not Path(entry["worker_payload_path"]).exists()
    receipt = runtime.publish_worker_payload_bytes(contract, content)
    assert receipt["artifact_write_review"]["approval_identity"]
    assert Path(entry["worker_payload_path"]).read_bytes() == content


@pytest.mark.parametrize("field", ["worker_payload_digest", "worker_payload_path"])
def test_benchmark_verifies_independent_publication_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    document = benchmark_fixture(tmp_path / "repository")
    publish = runtime.publish_worker_payload_bytes

    def mismatched_receipt(contract: dict[str, Any], content: bytes) -> dict[str, Any]:
        """Alter only the independent review receipt so earlier audit publications remain valid."""
        receipt = publish(contract, content)
        if contract["result_contract"] == "compact-independent-review":
            receipt[field] = "wrong"
        return receipt

    monkeypatch.setattr(runtime, "publish_worker_payload_bytes", mismatched_receipt)
    with pytest.raises(ValueError, match="publication receipt does not match"):
        replay_trial(document, tmp_path / "trial")


@pytest.mark.parametrize(
    ("target", "declaration"),
    [
        ("submission", "allowed_artifacts"),
        ("hard-link", "expected_workspace_effects"),
        ("case", "allowed_artifacts"),
        ("independent", "expected_workspace_effects"),
        ("independent", "allowed_artifacts"),
    ],
)
def test_preflight_protects_retained_inputs_across_all_declared_writes(tmp_path: Path, target: str, declaration: str) -> None:
    repo, proof = tmp_path / "repository", tmp_path / "proof"
    repo.mkdir()
    proof.mkdir()
    source = proof / "submission.json"
    source.write_bytes(b"immutable input")
    path = source if target == "submission" else proof / ("SUBMISSION.json" if target == "case" else target + ".json")
    if target == "hard-link":
        path.hardlink_to(source)
    request = _preflight_request(repo)
    request["plan"]["retained_review_paths"] = [str(source)]
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(isolation_root=str(proof), requires_isolation=True)
    if declaration == "allowed_artifacts":
        unit[declaration] = [asdict(ValidationArtifact(str(path), "report", "outside-repository", "isolated-output-directory"))]
    else:
        unit[declaration] = [str(path)]
    result = runtime.preflight_validation(request)
    assert result["status"] == ("ready" if target == "independent" else "blocked"), result
    errors = result["units"][0]["configuration_errors"]
    assert any("retained review evidence" in issue for issue in errors) is (target != "independent")
    assert source.read_bytes() == b"immutable input"


@pytest.mark.parametrize("alias", ["hardlink", "parent"])
def test_completed_doi_report_is_reserved_during_expansion(tmp_path: Path, alias: str) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    request = _preflight_request(repository)
    root = tmp_path / "store" / "proof"
    root.mkdir(parents=True)
    report = root / "report.json"
    artifact = ValidationArtifact(str(report), "report", "outside-repository", "isolated-output-directory")
    baseline = request["plan"]["coalesced_validation_units"][0]
    baseline.update(
        commands=[],
        doi_plan=_planned_report(repository, report).to_document(),
        canonical_recipe=None,
        isolation_root=str(root),
        allowed_artifacts=[asdict(artifact)],
    )
    plan = runtime._graph_plan(request["plan"])
    report.write_bytes(b"retained evidence")
    path = root / "alias.json"
    path.hardlink_to(report)
    assert path.samefile(report)
    output = root if alias == "parent" else path
    commands = ["coverage json"]
    late = _late_validation_plan()
    late.update(commands=commands, working_directories=[str(repository)], isolation_root=str(root.parent))
    late["allowed_artifacts"] = [{"path": str(output), "kind": "report", "repository_status": "outside-repository"}]
    discovery = {**_late_validation_requirement(), "working_directory": str(repository), "commands": commands}
    record = {"status": "completed", "evidence_id": "audit", "validation_requirements": [discovery]}
    with pytest.raises(ValueError, match="distinct path"):
        runtime._expanded_validation_plan(
            {"source_state": late["source_state"], "validation_requirements": [late]}, plan, [record], repository, authorization="review-only"
        )
    assert path.samefile(report)
    assert report.read_bytes() == b"retained evidence"


@pytest.mark.parametrize("destination", ["report.json", "REFERENCES.md", "independent.json", '"$OUTPUT"'])
def test_worker_cannot_claim_an_existing_plan_input_or_report(tmp_path: Path, destination: str) -> None:
    report = tmp_path / "report.json"
    plan = _planned_report(tmp_path, report)
    identity = {**_late_validation_plan(), "commands": [], "working_directories": [str(tmp_path)], "doi_plan": plan.to_document()}
    planned = {"refs": runtime._PlannedValidation.parse(identity, "digest", (report,))}
    report.write_bytes(b"retained evidence")
    output = destination if "$" in destination else tmp_path / destination
    late = {"working_directory": str(tmp_path), "commands": ["coverage json"], "output_paths": [str(output)]}
    if destination == "independent.json":
        runtime._check_review_corrections({}, (("late", late),), planned, [], None)
    else:
        with pytest.raises(ValueError, match="retained review evidence"):
            runtime._check_review_corrections({}, (("late", late),), planned, [], None)
    assert report.read_bytes() == b"retained evidence"


def test_relative_retained_path_protects_the_checkout_from_an_external_coordinator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(_captured_rust_repository(tmp_path)["repository_root"])
    monkeypatch.chdir(tmp_path)
    request = _preflight_request(root)
    inputs = {"audit": {"dispatch": {"runtime_input_digests": [["build/observations.json", "digest"]]}}}
    request["plan"]["retained_review_paths"] = sorted(runtime._dispatch_evidence_paths(runtime._graph_plan(request["plan"]), inputs))
    unit = request["plan"]["coalesced_validation_units"][0]
    artifact = ValidationArtifact(str(root / "build/observations.json"), "report", "ignored", "repository-rule", status_rule=".gitignore:24:build/")
    unit["allowed_artifacts"] = [asdict(artifact)]
    result = runtime.preflight_validation(request)
    assert result["status"] == "blocked"
    assert any("retained review evidence" in error for error in result["units"][0]["configuration_errors"])


def test_preflight_rejects_an_unresolved_external_output(tmp_path: Path) -> None:
    repo = Path(_captured_rust_repository(tmp_path)["repository_root"])
    proof = tmp_path / "proof"
    proof.mkdir()
    source = proof / "submission.json"
    source.write_bytes(b"immutable input")
    request = _preflight_request(repo)
    request["plan"]["retained_review_paths"] = [str(source)]
    artifact = ValidationArtifact('"$OUTPUT"', "report", "outside-repository", "isolated-output-directory")
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(canonical_recipe=None, requires_isolation=True, isolation_root=str(proof), allowed_artifacts=[asdict(artifact)])
    result = runtime.preflight_validation(request)
    assert result["status"] == "blocked", result
    assert f"permitted output status differs from plan: {artifact.path}" in result["units"][0]["configuration_errors"]
    assert source.read_bytes() == b"immutable input"


@pytest.mark.parametrize("destination", ["REFERENCES.md", "independent.json"])
def test_existing_writer_is_rechecked_when_a_specialist_adds_an_input(tmp_path: Path, destination: str) -> None:
    report = tmp_path / "report.json"
    late = {"working_directory": str(tmp_path), "doi_plan": _planned_report(tmp_path, report)}
    planned = _late_validation_plan()
    planned.update(
        commands=["coverage json"],
        working_directories=[str(tmp_path)],
        allowed_artifacts=[{"path": destination, "kind": "report"}],
        expected_workspace_effects=[],
        requires_isolation=False,
        isolation_root=None,
    )
    dispatch = {"repository_root": str(tmp_path)}
    jobs = {"prior": runtime._PlannedValidation.parse(planned, "digest", (tmp_path / destination,))}
    source = tmp_path / "REFERENCES.md"
    before = source.read_bytes()
    if destination == "independent.json":
        runtime._check_review_corrections(dispatch, (("late", late),), jobs, [], None)
    else:
        with pytest.raises(ValueError, match="retained review evidence"):
            runtime._check_review_corrections(dispatch, (("late", late),), jobs, [], None)
    assert source.read_bytes() == before
    assert not report.exists()


@pytest.mark.parametrize("reverse", [False, True])
def test_aliased_doi_expansion_binds_each_origin_to_its_own_report(tmp_path: Path, *, reverse: bool) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    plan = runtime._graph_plan(_preflight_request(repository)["plan"])
    reports = tmp_path / "proof"
    reports.mkdir()
    records, proposals, bindings = [], [], []
    for name in ("first", "second"):
        requirement = {
            **_late_validation_requirement(),
            "working_directory": str(repository),
            "doi_plan": _planned_report(repository, reports / name).to_document(),
        }
        del requirement["commands"]
        records.append({"status": "completed", "evidence_id": name, "validation_requirements": [requirement]})
        proposal = _late_validation_plan()
        for key in ("commands", "working_directories", "allowed_artifacts", "isolation_root"):
            proposal.pop(key)
        proposals.append({**proposal, "requirement_id": name})
    for item in runtime._validation_reconciliation(plan, records)["requirements"]:
        binding = {key: item[key] for key in ("originating_evidence_id", "requirement_id", "requirement_digest")}
        bindings.append({**binding, "planned_requirement_id": item["originating_evidence_id"]})
    if reverse:
        proposals.reverse()
    document = {"source_state": proposals[0]["source_state"], "validation_requirements": proposals, "validation_requirement_bindings": bindings}
    expanded = runtime._expanded_validation_plan(document, plan, records, repository, authorization="review-only")
    assert {unit.requirement_ids[0]: unit.doi_plan.request.report for unit in expanded.coalesced_validation_units if unit.doi_plan} == {
        name: str(reports / name) for name in ("first", "second")
    }
    assert not list(reports.iterdir())


def test_fresh_report_cannot_become_an_output_directory(tmp_path: Path) -> None:
    report = tmp_path / "proof" / "future.json"
    reserved = runtime.ReviewInputs([report])
    assert reserved.overlaps(report / "cache") == {report}
    assert reserved.overlaps(report.with_name("FUTURE.JSON") / "build" / "data") == {report}
    assert not reserved.overlaps(report.with_name("sibling"))
    assert not report.parent.exists()
    report.parent.mkdir()
    report.write_bytes(b"archived")
    assert runtime.ReviewInputs([report]).overlaps(report / "cache") == {report}


def test_new_publication_inputs_cannot_be_under_existing_grants(tmp_path: Path) -> None:
    planned = _late_validation_plan()
    planned["allowed_artifacts"] = [{"path": str(tmp_path / "output"), "kind": "build"}]
    plans = {"prior": runtime._PlannedValidation.parse(planned, "digest", (tmp_path / "output",))}
    reads = runtime.AuditInputIdentity((), (), (), (), runtime_inputs=((str(tmp_path / "output" / "submission.json"), "digest"),))
    with pytest.raises(ValueError, match="retained review evidence"):
        runtime._check_review_corrections({"repository_root": str(tmp_path)}, (), plans, [], reads)


@pytest.mark.parametrize("fresh", [False, True])
def test_observations_follow_the_isolated_grant_not_the_checkout(tmp_path: Path, *, fresh: bool) -> None:
    repository, workspace = tmp_path / "repository", tmp_path / "isolated"
    for root in (repository, workspace):
        (root / "build").mkdir(parents=True)
        if root == repository or not fresh:
            (root / "build/output.txt").write_bytes(b"unchanged")
    request = _preflight_request(repository)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(requires_isolation=True, isolation_root=str(workspace), working_directories=[str(workspace)], expected_workspace_effects=["build/output.txt"])
    dispatch = {"repository_root": str(repository), "validation_unit": unit}
    before = runtime.capture_workspace_snapshot(dispatch)["records"]
    grants = runtime.plan_validation_outputs({"validator": runtime._validation_unit(unit)}, repository)
    assert grants.grants["validator"] == {str(workspace / "build/output.txt"): "file"}
    assert before[0]["exists"] is not fresh
    (workspace / "build/output.txt").write_bytes(b"changed")
    after = runtime.capture_workspace_snapshot(dispatch)["records"]
    assert before[0].get("digest") != after[0]["digest"]
    assert (repository / "build/output.txt").read_bytes() == b"unchanged"
    dispatch.update(workspace_before=before, workspace_after=after)
    audit = runtime._validation_workspace_audit(dispatch, runtime._validation_unit(unit))
    assert audit["changed_paths"] == ["build/output.txt"]


def test_artifact_below_an_effect_name_stays_anchored_at_checkout(tmp_path: Path) -> None:
    repository = Path(_captured_rust_repository(tmp_path)["repository_root"])
    workspace = tmp_path / "isolated"
    for root in (repository, workspace):
        (root / "build").mkdir(parents=True)
    request = _preflight_request(repository)
    unit = runtime._graph_plan(request["plan"]).coalesced_validation_units[0]
    artifact = ValidationArtifact("build/result.xml", "test-result", "ignored", "repository-rule", status_rule=".gitignore:1:build/")
    typed = replace(
        unit,
        requires_isolation=True,
        isolation_root=str(workspace),
        working_directories=(str(workspace),),
        expected_workspace_effects=("build",),
        allowed_artifacts=(artifact,),
    )
    outputs = runtime.plan_validation_outputs({"validator": typed}, repository)
    assert outputs.grants["validator"] == {str(workspace / "build"): "directory", str(repository / artifact.path): "file"}
    assert runtime._unit_output(typed, repository, artifact.path) == repository / artifact.path
    dispatch = {"repository_root": str(repository), "validation_unit": json.loads(json.dumps(asdict(typed)))}
    dispatch["workspace_before"] = runtime.capture_workspace_snapshot(dispatch)["records"]
    (repository / artifact.path).write_bytes(b"results")
    dispatch["workspace_after"] = runtime.capture_workspace_snapshot(dispatch)["records"]
    assert runtime._validation_workspace_audit(dispatch, typed)["changed_paths"] == [artifact.path]
    (repository / artifact.path).unlink()
    (repository / artifact.path).symlink_to(tmp_path / "elsewhere.xml")
    with pytest.raises(ValueError, match="isolated validation artifacts"):
        runtime._validation_workspace_audit(dispatch, typed)


def test_late_output_uses_the_checkout_even_from_a_subdirectory(tmp_path: Path) -> None:
    repository = Path(_captured_rust_repository(tmp_path)["repository_root"])
    directory = repository / "sub"
    directory.mkdir()
    plan = _sparse_plan(repository=repository)
    report = "build/result.xml"
    proposed = {**_late_validation_requirement(), "working_directory": str(directory), "output_paths": [str(repository / report)]}
    records = [{"status": "completed", "evidence_id": "audit", "validation_requirements": [proposed]}]
    addition = _late_validation_plan()
    addition.update(working_directories=[str(directory)], allowed_artifacts=[{"path": report, "kind": "test-result", "repository_status": "ignored"}])
    document = {"source_state": addition["source_state"], "validation_requirements": [addition]}
    expanded = runtime._expanded_validation_plan(document, plan, records, repository, authorization="review-only")
    workers = runtime.materialize_dispatches(_worker_input_document(tmp_path / "proof", expanded, repository=repository))
    audit = next(item["dispatch"] for item in workers["dispatches"] if item["dispatch"]["mode"] == "audit")
    for path in (str(repository / report), f"{repository}/./{report}"):
        proposed["output_paths"] = [path]
        assert runtime._review_validation_requirement_blockers(audit, runtime._validation_records(records[0]), [], None) == ()
        assert runtime._validation_reconciliation(expanded, records)["requirements"][0]["resolution"] == "planned"
    proposed["output_paths"] = [str(directory / report)]
    assert runtime._review_validation_requirement_blockers(audit, runtime._validation_records(records[0]), [], None) == (
        f"validation requirement {proposed['requirement_id']} restates a conflicting planned validation identity",
    )
    assert runtime._validation_reconciliation(expanded, records)["requirements"][0]["resolution"] == "identity-conflict"
