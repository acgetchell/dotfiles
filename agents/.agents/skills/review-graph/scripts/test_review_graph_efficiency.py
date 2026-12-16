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
from review_graph_metrics import projected_waves, source_demand
from review_graph_plan import ValidationArtifact, validation_requirements_from_document
from review_graph_replay import benchmark_fixture, replay_trial
from test_support_review_graph import (
    SKILL_ROOT,
    _captured_rust_repository,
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


_DOI_CHECK = "uv run --locked python -B /audit/validate_reference_dois.py REFERENCES.md --citation-cff CITATION.cff"


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        (f"{_DOI_CHECK} --json", True),
        (f'{_DOI_CHECK} --"json"', True),
        (f"{_DOI_CHECK} --json 2>err", True),
        (f"{_DOI_CHECK} --json '>' file", True),
        (f"{_DOI_CHECK} \\\n  --json", True),
        (f"{_DOI_CHECK} --j\\\nson", True),
        (f"{_DOI_CHECK} '--j\\\nson'", False),
        (f"{_DOI_CHECK} \n echo --json", False),
        (_DOI_CHECK, False),
        ('python /audit/validate_reference_"dois.py" REFERENCES.md --json', True),
        (f"< /dev/null {_DOI_CHECK} --json > result.json", True),
        (f"0<&3 {_DOI_CHECK} --json", True),
        (f"exec {_DOI_CHECK} --json > result.json", True),
        (f"MODE=check command -p -- {_DOI_CHECK} --json", True),
        (f"if true; then {_DOI_CHECK} --json; fi", True),
        (f"if false; then true; else {_DOI_CHECK} --json > report.json; fi", True),
        (f"if true; then echo {_DOI_CHECK} --json; fi", False),
        ("make docs > build/log.txt", False),
    ],
)
def test_graph_doi_check_requires_bound_stdout_before_launch(tmp_path: Path, command: str, blocked: bool) -> None:
    request = _preflight_request(tmp_path)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=[command], canonical_recipe=None, allowed_artifacts=[])
    request["command_policy"][0]["command"] = command
    raw = _sparse_plan_document()["validation_requirements"][0]
    raw.update(commands=[command], working_directories=[str(tmp_path)], canonical_recipe=None, allowed_artifacts=[])
    (requirement,) = validation_requirements_from_document({"validation_requirements": [raw]}, tmp_path)
    late = runtime._late_validation_quality_blockers(requirement, repository_root=tmp_path, authorization="review-only")
    report = runtime.preflight_validation(request)
    assert report["units"][0]["configuration_errors"] == list(late)
    assert report["status"] == ("blocked" if blocked else "ready")
    if blocked:
        assert "single terminal stdout redirect" in late[0]
        assert "kind: report" in late[0]
    assert not list(tmp_path.iterdir())


def test_doi_reports_cannot_share_a_destination_across_commands(tmp_path: Path, subtests: pytest.Subtests) -> None:
    request = _preflight_request(tmp_path)
    root = tmp_path.parent / f"{tmp_path.name}-isolated"
    paths = [root / "references.json", root / "readme.json"]
    artifacts = [asdict(ValidationArtifact(str(path), "report", "outside-repository", "isolated-output-directory")) for path in paths]
    commands = [f"validate_reference_dois.py {name}.md --json > '{path}'" for name, path in zip(("REFERENCES", "README"), paths, strict=True)]
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=commands, working_directories=[str(tmp_path)] * 2, canonical_recipe=None, allowed_artifacts=artifacts, isolation_root=str(root))
    request["command_policy"] = [{**request["command_policy"][0], "command": item} for item in commands]
    assert runtime.preflight_validation(request)["status"] == "ready"
    duplicate = commands[1].replace("readme.json", "references.json")
    write = f"echo done > '{paths[0]}'"

    def preflight(other: str, *, collision: bool) -> None:
        commands[1] = request["command_policy"][1]["command"] = other
        report = runtime.preflight_validation(request)
        assert report["status"] == ("blocked" if collision else "ready")
        if collision:
            assert "distinct path" in report["units"][0]["configuration_errors"][0]

    for marker in ("'DOC'", "DO\\\nC", " \\\n  DOC"):
        with subtests.test(marker=marker):
            example = f"cat <<{marker}\nexample > '{paths[0]}'\nDOC\n"
            preflight(example, collision=False)
            preflight(example + write, collision=True)
    continued = f"DO\\\nC\n{write}\nDOC\n"
    preflight("cat <<DOC\n" + continued, collision=True)
    preflight("cat <<'DOC'\n" + continued, collision=False)
    change = f"cd '../{root.name}' && echo done"
    preflight(f"{change} > summary.txt", collision=False)
    nested = tmp_path / "elsewhere" / "child"
    nested.mkdir(parents=True)
    (tmp_path / "link").symlink_to(nested, target_is_directory=True)
    preflight(f"cd './link/../../{root.name}' && echo done > references.json", collision=True)
    preflight(f"cd '{root}' && echo done > summary.txt", collision=False)
    preflight(f"cd '{root}' && echo done > references.json", collision=True)
    preflight("cd ./reports && echo done > summary.txt", collision=False)
    preflight(f"cd reports && echo done > '{paths[1]}'", collision=False)
    preflight("command -v cd && echo done > summary.txt", collision=False)
    preflight(f"builtin cd '{root}' && echo done > '{paths[1]}'", collision=False)
    preflight(f"(cd '../{root.name}' && true) && echo done > references.json", collision=False)
    for other in (duplicate, write, f"true 2>>'{paths[0]}'", f"({write})", f"{change} > references.json"):
        with subtests.test(command=other):
            preflight(other, collision=True)

    for uncertain in (
        f"command cd '{root}' && echo done > references.json",
        f"builtin cd '{root}' && echo done > references.json",
        "command -p -- builtin pushd ./reports && echo done > references.json",
        "builtin -- popd && echo done > references.json",
        "CDPATH=/proof; cd reports && echo done > references.json",
        "CDPATH=/proof cd reports && echo done > references.json",
        "! cd ./reports || echo done > references.json",
        "! pushd ./reports || echo done > references.json",
        "! popd || echo done > references.json",
        'cd "$REPORTS" && echo done > references.json',
        f"out='{paths[0]}'; echo done > \"$out\"",
        f"cd '../{root.name}' && cd missing && true; echo done > references.json",
    ):
        with subtests.test(command=uncertain):
            commands[1] = request["command_policy"][1]["command"] = uncertain
            report = runtime.preflight_validation(request)
            assert report["status"] == "blocked"
            assert "absolute" in report["units"][0]["configuration_errors"][0]


def test_doi_reports_cannot_collide_with_another_validator(tmp_path: Path) -> None:
    request = _preflight_request(tmp_path)
    root = tmp_path.parent / f"{tmp_path.name}-isolated"
    path = root / "report.json"
    artifact = ValidationArtifact(str(path), "report", "outside-repository", "isolated-output-directory")
    baseline = request["plan"]["coalesced_validation_units"][0]
    command = f"validate_reference_dois.py REFERENCES.md --json > '{path}'"
    baseline.update(commands=[command], canonical_recipe=None, isolation_root=str(root), allowed_artifacts=[asdict(artifact)])
    request["command_policy"][0]["command"] = command
    plan = runtime._graph_plan(request["plan"])
    late = _late_validation_plan()
    discovery = {**_late_validation_requirement(), "working_directory": str(tmp_path)}
    record = {"status": "completed", "evidence_id": "audit", "validation_requirements": [discovery]}

    def expand(output: Path) -> runtime.GraphPlan:
        second = f"validate_reference_dois.py README.md --json > '{root}/./{output.name}'"
        discovery["commands"] = [second]
        late.update(commands=[second], working_directories=[str(tmp_path)], isolation_root=str(root))
        late["allowed_artifacts"] = [{"path": str(output), "kind": "report", "repository_status": "outside-repository"}]
        additions = {"source_state": late["source_state"], "validation_requirements": [late]}
        return runtime._expanded_validation_plan(additions, plan, [record], tmp_path, authorization="review-only")

    expanded = expand(root / "readme.json")
    request["plan"] = _json_plan(expanded)
    planned = request["plan"]["coalesced_validation_units"]
    assert isinstance(planned, list)
    added = planned[-1]
    assert isinstance(added, dict)
    request["execution_prerequisites"].append({**request["execution_prerequisites"][0], "node_id": added["node_id"]})
    request["command_policy"].append({**request["command_policy"][0], "command": added["commands"][0]})
    assert runtime.preflight_validation(request)["status"] == "ready"
    with pytest.raises(ValueError, match="distinct path"):
        expand(path)
    added["commands"] = late["commands"]
    added["allowed_artifacts"] = baseline["allowed_artifacts"]
    request["command_policy"][-1]["command"] = added["commands"][0]
    units = runtime.preflight_validation(request)["units"]
    assert len(units) == 2
    for unit in units:
        (error,) = unit["configuration_errors"]
        assert "distinct path" in error
        assert str(path) in error
        assert all(item["node_id"] in error for item in units)
    assert not root.exists()


@pytest.mark.parametrize(("option", "kind", "blocked"), [("--json", "log", True), ("--json", "report", False), ("", "log", False)])
@pytest.mark.parametrize("redirect", [" 1> ", " 1>", " >", ">", " 2>checker.err >"])
def test_doi_report_kind_checked_before_execution_and_late_expansion(tmp_path: Path, option: str, kind: str, blocked: bool, redirect: str) -> None:
    request = _preflight_request(tmp_path)
    root = tmp_path.parent / f"{tmp_path.name}-isolated"
    output = root / "citation output.json"
    command = f"uv run validate_reference_dois.py REFERENCES.md --citation-cff CITATION.cff {option}{redirect}'{output}'"
    artifact = ValidationArtifact(str(output), kind, "outside-repository", "isolated-output-directory")
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=[command], canonical_recipe=None, allowed_artifacts=[asdict(artifact)], isolation_root=str(root))
    request["command_policy"][0]["command"] = command
    report = runtime.preflight_validation(request)
    raw = _sparse_plan_document()["validation_requirements"][0]
    raw.update(commands=[command], working_directories=[str(tmp_path)], canonical_recipe=None, isolation_root=str(root))
    raw["allowed_artifacts"] = [{"path": str(output), "kind": kind, "repository_status": "outside-repository"}]
    (requirement,) = validation_requirements_from_document({"validation_requirements": [raw]}, tmp_path)
    late = runtime._late_validation_quality_blockers(requirement, repository_root=tmp_path, authorization="review-only")
    assert not output.exists()
    if option == "--json" and "2>" in redirect:
        assert report["status"] == "blocked"
        assert report["units"][0]["configuration_errors"] == list(late)
        (message,) = late
        assert "single terminal stdout redirect" in message
        assert "kind: report" in message
        return
    assert report["status"] == ("blocked" if blocked else "ready")
    assert report["units"][0]["configuration_errors"] == list(late)
    if blocked:
        (message,) = late
        assert str(output) in message
        assert "kind: log" in message
        assert "kind: report" in message
    else:
        assert late == ()


@pytest.mark.parametrize("kind", ["report", "log"])
@pytest.mark.parametrize("redirect", ["> ", ">"])
def test_doi_redirect_compares_ignored_artifacts_from_repository_root(tmp_path: Path, kind: str, redirect: str) -> None:
    root = Path(_captured_rust_repository(tmp_path)["repository_root"])
    request = _preflight_request(root)
    subdirectory = root / "sub"
    subdirectory.mkdir()
    command = f"uv run validate_reference_dois.py ../REFERENCES.md --json {redirect}../target/dois.json"
    raw = _sparse_plan_document()["validation_requirements"][0]
    raw.update(commands=[command], working_directories=[str(subdirectory)], canonical_recipe=None)
    raw["allowed_artifacts"] = [{"path": "target/dois.json", "kind": kind, "repository_status": "ignored"}]
    (requirement,) = validation_requirements_from_document({"validation_requirements": [raw]}, root)
    unit = request["plan"]["coalesced_validation_units"][0]
    artifact = asdict(requirement.allowed_artifacts[0])
    unit.update(commands=[command], working_directories=[str(subdirectory)], canonical_recipe=None, allowed_artifacts=[artifact])
    request["command_policy"][0]["command"] = command
    report = runtime.preflight_validation(request)
    late = runtime._late_validation_quality_blockers(requirement, repository_root=root, authorization="review-only")
    assert report["units"][0]["configuration_errors"] == list(late)
    if kind == "report":
        assert report["status"] == "ready"
        assert not late
    else:
        assert report["status"] == "blocked"
        assert "kind: log" in late[0]
    assert not (root / "target").exists()


def test_preflight_absent_permitted_output_is_ready_and_not_created(tmp_path: Path) -> None:
    request = _preflight_request(tmp_path)
    isolation_root = tmp_path.parent / f"{tmp_path.name}-isolated"
    artifact = ValidationArtifact(str(isolation_root / "never-created-output"), "build", "outside-repository", "isolated-output-directory")
    request["plan"]["coalesced_validation_units"][0].update(allowed_artifacts=[asdict(artifact)], isolation_root=str(isolation_root))
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    assert report["units"][0]["output_observations"] == [{"path": artifact.path, "exists": False, "repository_status": "outside-repository", "required": False}]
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
    _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": payload})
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
