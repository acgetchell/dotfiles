"""Runnable bootstrap preset, read-only preflight, and protocol accounting."""

import json
import os
import shlex
import subprocess
import sys
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _scope_data
from review_graph_bootstrap import PLANNING_SCHEMA, RUNTIME_SCHEMA, bootstrap_document, main
from review_graph_git import fixed_branch_comparison
from review_graph_handoffs import audit_observations
from review_graph_plan import DEFAULT_ROUTING_CATALOG, DEFAULT_SKILL_ROOT, plan_from_document
from review_graph_read_provenance import _capture_output
from review_graph_reuse import source_snapshot
from review_graph_runtime import (
    advance_after_mutation,
    main as runtime_main,
    materialize_dispatches,
    preflight_validation,
    publish_worker_payload_bytes,
    resume_after_external_metadata,
)
from review_graph_schema import SchemaValidationError, require_schema, require_schema_definition
from review_graph_starter import STARTER_EXAMPLE, STARTER_SCHEMA, starter_template
from review_graph_validation_outputs import obligation_identity
from test_support_review_graph import _run_fixture_launch, _run_test_git
from test_support_review_graph_evidence import _accept, _compact_audit_payload
from test_support_review_graph_lifecycle import _baseline_planning_inputs
from test_support_review_graph_sessions import _fixture, _invoke


def test_starter_comparison_is_commit_handoff_eligible(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    target = starter_template(capture, choices)["change_target"]
    assert fixed_branch_comparison(target, capture["merge_base"])
    assert shlex.split(target) == ["git", "--literal-pathspecs", "diff", capture["merge_base"], "--", *capture["requested_paths"]]


@pytest.mark.parametrize("name", ["uv-cache", "xdg-cache"])
def test_explicit_starter_cache_reuses_default_grant(tmp_path: Path, name: str) -> None:
    capture, choices = _fixture(tmp_path)
    path = str(Path(choices["artifact_root"]) / name)
    choices["external_artifacts"] = [{"path": path, "kind": "cache"}]
    status, output = _invoke(tmp_path, capture, choices)
    assert status == 0
    assert json.loads(output.read_bytes())["preflight_input"]["cache_paths"].count(path) == 1


def test_explicit_starter_cache_rejects_conflicting_kind(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    choices["external_artifacts"] = [{"path": str(Path(choices["artifact_root"]) / "xdg-cache"), "kind": "report"}]
    with pytest.raises(ValueError, match=r"\$.external_artifacts\[0\].kind.*cache"):
        starter_template(capture, choices)


def test_generated_branch_comparison_shows_edits_undone_on_later_sides(tmp_path: Path) -> None:
    original, choices = _fixture(tmp_path)
    repo = Path(original["repository_root"])
    (path,) = original["requested_paths"]
    (repo / path).write_bytes(b"pub fn intermediate_index() {}\n")
    _run_test_git("git", "-C", str(repo), "add", "--", path)
    (repo / path).write_bytes(b"pub fn previous_state() {}\n")
    capture = _scope_data("git", repo, "branch", original["merge_base"], [path])
    starter = starter_template(capture, choices)
    manual = {key: value for key, value in starter.items() if key != "change_target"}
    target = bootstrap_document(capture, manual)["change_target"]
    assert target == starter["change_target"]
    output = subprocess.run(shlex.split(target), cwd=repo, check=True, capture_output=True, timeout=30).stdout  # noqa: S603 - generated comparison.
    committed, staged_and_working = output.split(b"Staged\n")
    staged, working = staged_and_working.split(b"Worktree\n")
    assert b"-pub fn previous_state()" in committed
    assert b"+pub fn intermediate_index()" in staged
    assert b"-pub fn intermediate_index()" in working
    assert b"+pub fn previous_state()" in working


def test_whole_repository_routine_starter(tmp_path: Path) -> None:
    original, choices = _fixture(tmp_path)
    capture = _scope_data("git", Path(original["repository_root"]), "baseline", None, ())
    template = starter_template(capture, {**choices, "preset": "baseline"})
    assert template["release_readiness"] is False
    assert "change_target" not in template
    assert bootstrap_document(capture, template)["capture_mode"] == "baseline"


@pytest.mark.parametrize("delivery", [False, True])
def test_whole_repository_bootstrap_reports_and_retains_delivery_scope(tmp_path: Path, capsys: pytest.CaptureFixture[str], *, delivery: bool) -> None:
    git, repo, template, initial = _baseline_planning_inputs(tmp_path)
    _run_test_git(git, "-C", str(repo), "branch", "delivery-base")
    _run_test_git(git, "-C", str(repo), "switch", "-c", "delivery")
    (repo / "state.rs").write_text("fn delivered() {}\n")
    _run_test_git(git, "-C", str(repo), "commit", "-am", "Delivery")
    capture = _scope_data(git, repo, "baseline", "delivery-base" if delivery else None, ())
    validation = tmp_path / "validation"
    validation.mkdir()
    choices = json.loads(STARTER_EXAMPLE.read_bytes())
    choices.update(
        preset="baseline",
        artifact_root=str(validation),
        ignored_outputs=[],
        instruction_paths=[],
        command_policy={"disposition": "allowed", "reason": "Local fixture"},
        execution_prerequisites={"executables": ["env"], "native_available": True, "reason": "Local fixture"},
        **{key: template[key] for key in ("consulted_routers", "routing_overrides", "captured_path_dispositions")},
    )
    if delivery:
        choices["delivery_branch"] = "delivery"
    status, path = _invoke(tmp_path, capture, choices)
    receipt = json.loads(capsys.readouterr().out)
    assert status == 0, receipt
    bundle = json.loads(path.read_bytes())
    assert bundle["planning_input"]["captured_scope_paths"] == initial["captured_scope_paths"]
    if not delivery:
        assert receipt["independent_review"] == {"disposition": "not-applicable", "change_target": None, "path_count": 0}
        return
    target = bundle["planning_input"]["change_target"]
    assert starter_template(capture, choices)["change_target"] == target
    assert initial["head"] in shlex.split(target)
    assert receipt["independent_review"] == {"disposition": "selected", "change_target": target, "path_count": 1}
    assert next(node["coverage"] for node in bundle["plan"]["actual_worker_nodes"] if node["mode"] == "independent-review") == ["state.rs"]
    with pytest.raises(ValueError, match="delivery_branch"):
        starter_template(capture, {**choices, "delivery_branch": "other"})
    _run_test_git(git, "-C", str(repo), "branch", "-f", "delivery-base", "HEAD")
    (repo / "tool.py").write_text("value = 2\n")
    result = advance_after_mutation(
        {
            **bundle["lifecycle_input"],
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "artifact_store": str(tmp_path / "repairs"),
            "changed_paths": ["tool.py"],
            "repair_epoch": 1,
            "planning_template": bundle["planning_input"],
            "previous_capture": capture,
            "new_capture": _scope_data(git, repo, "baseline", str(capture["base_ref"]), ()),
            "state_verification_command": bundle["materialization_input"]["state_verification_command"],
        }
    )
    independent = next(node for node in result["new_plan"]["actual_worker_nodes"] if node["mode"] == "independent-review")
    assert independent["change_target"] == target
    assert independent["coverage"] == ("state.rs", "tool.py")


def test_direct_dispatch_uses_planned_branch_selection_without_a_capture_command(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    repo = Path(capture["repository_root"])
    document = bootstrap_document(capture, starter_template(capture, choices))
    document["validation_requirements"][0]["capture_command"] = "display only"
    plan = plan_from_document(document, repository_root=repo)
    bindings = materialize_dispatches(
        {
            "plan": json.loads(json.dumps(asdict(plan))),
            "source_state": document["source_state"],
            "authorization": "review-only",
            "artifact_store": str(tmp_path / "proof"),
            "repository_root": str(repo),
            "state_verification_command": "coordinator",
        }
    )
    validator = next(item["dispatch"] for item in bindings["dispatches"] if item["dispatch"]["mode"] == "validation")
    observation = validator["validation_observations"]["before"]
    subprocess.run(observation["capture_command"], check=True, capture_output=True, timeout=30)  # noqa: S603
    assert json.loads(Path(observation["capture_path"]).read_bytes()) == capture


def test_worker_recaptures_literal_dash_prefixed_paths(tmp_path: Path) -> None:
    original, choices = _fixture(tmp_path)
    repo = Path(original["repository_root"])
    selected = ["--output", "-notes.md", "ordinary file.txt"]
    for name in [*selected, "unselected.txt"]:
        (repo / name).write_text("new file\n")
    capture = _scope_data("git", repo, "branch", original["merge_base"], selected)
    assert capture["captured_scope_paths"] == selected
    document = bootstrap_document(capture, starter_template(capture, choices))
    command = document["validation_requirements"][0]["capture_command"]
    observations = audit_observations({"node_id": "audit", "state_verification_command": command}, tmp_path / "contract.json")
    for phase in ("before", "after"):
        observation = observations[phase]
        subprocess.run(shlex.split(observation["capture_command"]), check=True, capture_output=True, timeout=30)  # noqa: S603 - local fixture capture.
        assert json.loads(Path(observation["capture_path"]).read_bytes()) == capture


def test_quoted_capture_path_preserves_audit_after_staging(tmp_path: Path) -> None:
    original, choices = _fixture(tmp_path)
    repo = Path(original["repository_root"])
    selected = Path(original["requested_paths"][0]).with_name("$schema.rs").as_posix()
    (repo / selected).write_text("pub fn previous() {}\n")
    _run_test_git("git", "-C", str(repo), "add", "--", selected)
    (repo / selected).write_text("pub fn changed() {}\n")
    capture = _scope_data("git", repo, "branch", original["merge_base"], [selected])
    for override in choices["routing_overrides"]:
        override["review_surface"] = [selected]
    status, path = _invoke(tmp_path, capture, choices)
    assert status == 0
    bundle = json.loads(path.read_bytes())
    dispatches = materialize_dispatches(bundle["materialization_input"])
    dispatch_path = tmp_path / "dispatches.json"
    dispatch_path.write_text(json.dumps(dispatches))
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "audit")
    commands = tuple(item["capture_command"] for item in entry["dispatch"]["audit_observations"].values())
    assert len(commands) == 2
    for command in commands:
        subprocess.run(shlex.split(command), check=True, capture_output=True, timeout=30)  # noqa: S603 - framework-generated observation.
    dispatch = entry["dispatch"]
    prefix = dispatch["state_verification_command"]
    capture_path = dispatch["audit_observations"]["before"]["capture_path"]
    redirect = " > " + shlex.quote(capture_path)
    assert _capture_output(prefix + redirect, dispatch) == capture_path
    for nonliteral in (selected, f'"{selected}"', f"{shlex.quote(selected)}; true"):
        changed = prefix.replace(shlex.quote(selected), nonliteral)
        assert _capture_output(changed + redirect, {**dispatch, "state_verification_command": changed}) is None
    payload = _compact_audit_payload(entry, commands=commands)
    receipt = publish_worker_payload_bytes(json.loads(Path(entry["worker_payload_contract_path"]).read_bytes()), json.dumps(payload).encode())
    assert receipt["reuse_eligibility"]["blocker_count"] == 0
    request = {**bundle["lifecycle_input"], "journal_path": str(tmp_path / "journal.jsonl"), "dispatches_path": str(dispatch_path)}
    _accept(request, entry, payload)
    _run_test_git("git", "-C", str(repo), "add", "--", selected)
    resumed = resume_after_external_metadata(
        {
            **request,
            "previous_capture": capture,
            "new_capture": _scope_data("git", repo, "branch", original["merge_base"], [selected]),
            "artifact_store": str(tmp_path / "resumed"),
        }
    )
    assert entry["node_id"] in resumed["preserved_node_ids"]


@pytest.mark.parametrize("restricted", [False, True])
def test_large_branch_starter_materializes_independent_scope(tmp_path: Path, restricted: bool) -> None:
    original, choices = _fixture(tmp_path)
    repo = Path(original["repository_root"])
    directory = Path(original["captured_scope_paths"][0]).parent
    for index in range(90):
        (repo / directory / f"historical notes with a long filename {index:04d}.txt").write_text("new\n")
    (repo / "outside-scope.txt").write_text("other\n")
    capture = _scope_data("git", repo, "branch", original["merge_base"], [directory.as_posix()] if restricted else [])
    assert len(shlex.join(source_snapshot(capture).captured_scope_paths)) > 4096
    untracked = capture["untracked_paths"]
    assert isinstance(untracked, list)
    assert ("outside-scope.txt" in untracked) != restricted
    status, bundle = _invoke(tmp_path, capture, choices)
    assert status == 0
    output = tmp_path / "dispatch.json"
    assert runtime_main(["materialize-dispatches", "--input", str(bundle), "--output", str(output)]) == 0
    independent = next(entry["dispatch"] for entry in json.loads(output.read_bytes())["dispatches"] if entry["dispatch"]["mode"] == "independent-review")
    assert independent["planned_paths"] == capture["captured_scope_paths"]
    target = independent["change_target"]
    assert fixed_branch_comparison(target, original["merge_base"])
    assert shlex.split(target)[-2:] == ["--", directory.as_posix() if restricted else "."]


def test_starter_bootstrap_fixture(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, choices = _fixture(tmp_path)
    original_choices = deepcopy(choices)
    status, output = _invoke(tmp_path, capture, choices)
    captured = capsys.readouterr()
    assert status == 0, captured.err
    receipt = json.loads(captured.out)
    assert receipt["dispatch_allowed"]
    assert receipt["preflight_status"] == "ready"
    assert receipt["next_command"][2] == "materialize-dispatches"
    bundle = json.loads(output.read_text())
    document = bundle["planning_input"]
    require_schema(choices, STARTER_SCHEMA)
    require_schema(document, PLANNING_SCHEMA)
    require_schema_definition(bundle["preflight_input"], RUNTIME_SCHEMA, "preflight-validation")
    require_schema_definition(bundle["materialization_input"], RUNTIME_SCHEMA, "materialize-dispatches")
    for operation in ("compile-node", "finalize-proof", "journal-append", "next-ready", "snapshot-workspace"):
        require_schema_definition(bundle["lifecycle_input"], RUNTIME_SCHEMA, operation)
    assert document["scope_mode"] == "branch"
    requirement = document["validation_requirements"][0]
    assert requirement["baseline"]
    assert requirement["requested_scope"] == "branch"
    assert requirement["source_state"] == [capture[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")]
    assert requirement["captured_paths"] == capture["captured_scope_paths"]
    assert requirement["working_directories"] == [capture["repository_root"]]
    assert not requirement["requires_isolation"]
    assert requirement["isolation_root"] == choices["artifact_root"]
    unit = bundle["plan"]["coalesced_validation_units"][0]
    assert unit["allowed_artifacts"][-1]["status_source"] == "repository-rule"
    assert bundle["preflight_input"]["execution_prerequisites"][0]["node_id"] == unit["node_id"]
    assert bundle["preflight_input"]["command_policy"][0]["command"] == unit["commands"][0]
    assert any(node["mode"] == "independent-review" for node in bundle["plan"]["actual_worker_nodes"])
    assert choices == original_choices
    assert not list(Path(choices["artifact_root"]).iterdir())

    # Deterministic retry preserves immutable output, including the actual plan.
    original_bytes = output.read_bytes()
    assert _invoke(tmp_path, capture, choices)[0] == 0
    assert output.read_bytes() == original_bytes
    capsys.readouterr()
    # The saved bundle can rerun public preflight without hand-built plan/node IDs.
    preflight_path = tmp_path / "preflight.json"
    assert runtime_main(["preflight-validation", "--input", str(output), "--output", str(preflight_path)]) == 0
    assert json.loads(preflight_path.read_text()) == bundle["preflight_report"]
    capsys.readouterr()

    metrics = receipt["starter_metrics"]
    assert metrics["protocol_operations"] == ["bootstrap", "preflight-validation"]
    assert metrics["protocol_operation_count"] == 2
    assert metrics["cli_invocations"] == 1
    assert metrics["operator_input_bytes"] == (tmp_path / "choices.json").stat().st_size
    assert metrics["capture_input_bytes"] == (tmp_path / "capture.json").stat().st_size
    assert metrics["planning_input_bytes"] == len(json.dumps(document, sort_keys=True, separators=(",", ":")).encode())
    assert metrics["preflight_input_bytes"] == len(json.dumps(bundle["preflight_input"], sort_keys=True, separators=(",", ":")).encode())
    assert metrics["model_tokens"] is metrics["provider_cost"] is None
    print(json.dumps(metrics, sort_keys=True))


def test_generated_command_quotes_paths_and_preserves_ci_failure(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    document = bootstrap_document(capture, starter_template(capture, choices))
    command = document["validation_requirements"][0]["commands"][0]
    result = subprocess.run(  # noqa: S603 - generated command executes only the isolated stand-in.
        ["/bin/sh", "-c", command], cwd=tmp_path, env={**os.environ, "PATH": str(tmp_path / "host") + os.pathsep + os.defpath}, check=False
    )
    assert result.returncode == 7
    assert (Path(choices["artifact_root"]) / "ci.log").read_text().strip() == str(Path(choices["artifact_root"]) / "uv-cache")
    assert not (tmp_path / "no-shell-expansion").exists()


def test_starter_binds_all_original_plan_copies(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    status, output = _invoke(tmp_path, capture, choices)
    assert status == 0
    bundle = json.loads(output.read_bytes())
    binding = bundle["plan"]["review_lifecycle"]["run_control"]
    assert binding is not None
    assert bundle["lifecycle_input"]["plan"]["review_lifecycle"]["run_control"] == binding
    assert bundle["materialization_input"]["plan"]["review_lifecycle"]["run_control"] == binding


def test_bootstrap_resolves_symlinked_output_parent_and_retries_canonically(tmp_path: Path) -> None:
    capture, choices = _fixture(tmp_path)
    physical = tmp_path / "physical"
    physical.mkdir()
    alias = tmp_path / "temporary-alias"
    alias.symlink_to(physical, target_is_directory=True)
    capture_path, choices_path = tmp_path / "capture.json", tmp_path / "choices.json"
    capture_path.write_text(json.dumps(capture))
    choices_path.write_text(json.dumps(choices))
    output = alias / "bootstrap.json"
    argv = ["--capture", str(capture_path), "--starter-config", str(choices_path), "--output"]

    assert main([*argv, str(output)]) == 0
    original = output.read_bytes()
    bundle = json.loads(original)
    binding = bundle["plan"]["review_lifecycle"]["run_control"]
    assert Path(binding["identity"]["path"]).parent == physical.resolve() / "bootstrap.control"
    assert main([*argv, str(physical / "bootstrap.json")]) == 0
    assert output.read_bytes() == original


@pytest.mark.parametrize("field", ["authorization", "environment", "artifact_root", "ignored_outputs", "command_policy", "execution_prerequisites"])
def test_starter_requires_operator_choices(tmp_path: Path, field: str) -> None:
    capture, choices = _fixture(tmp_path)
    del choices[field]
    with pytest.raises(SchemaValidationError, match=rf"\$.{field}"):
        starter_template(capture, choices)


@pytest.mark.parametrize("field", ["source_state", "captured_paths", "capture_command", "node_id"])
def test_starter_does_not_accept_transcribed_runtime_identities(tmp_path: Path, field: str) -> None:
    capture, choices = _fixture(tmp_path)
    choices[field] = "operator-invented"
    with pytest.raises(SchemaValidationError, match="unknown field"):
        starter_template(capture, choices)


@pytest.mark.parametrize("mode", ["baseline", "worktree", "staged"])
def test_other_scopes_require_general_bootstrap(tmp_path: Path, mode: str) -> None:
    capture, choices = _fixture(tmp_path)
    capture["capture_mode"] = mode
    with pytest.raises(ValueError, match="nonempty branch capture"):
        starter_template(capture, choices)


@pytest.mark.parametrize("defect", ["policy", "native", "executable"])
def test_starter_preflight_blocks_before_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str], defect: str) -> None:
    capture, choices = _fixture(tmp_path)
    if defect == "policy":
        choices["command_policy"]["disposition"] = "blocked"
    elif defect == "native":
        choices["execution_prerequisites"]["native_available"] = False
    else:
        choices["execution_prerequisites"]["executables"] = [str(tmp_path / "missing")]
    status, output = _invoke(tmp_path, capture, choices)
    receipt = json.loads(capsys.readouterr().out)
    assert status == 2
    assert receipt["next_command"] is None
    assert not receipt["dispatch_allowed"]
    assert receipt["blockers"]
    bundle = json.loads(output.read_text())
    assert bundle["preflight_report"]["status"] == "blocked"
    assert not list(Path(choices["artifact_root"]).iterdir())


def test_public_example_is_schema_valid_and_requires_policy_inspection() -> None:
    choices = json.loads(STARTER_EXAMPLE.read_text())
    require_schema(choices, STARTER_SCHEMA)
    assert choices["command_policy"]["disposition"] == "blocked"
    assert not choices["execution_prerequisites"]["native_available"]


@pytest.mark.parametrize("defect", ["missing-root", "execution-isolation", "unignored-output", "overlap", "symlink-overlap"])
def test_output_combinations_fail_before_any_dispatch(tmp_path: Path, defect: str) -> None:
    capture, choices = _fixture(tmp_path)
    repository = Path(capture["repository_root"])
    if defect in {"overlap", "symlink-overlap"}:
        root = repository
        if defect == "symlink-overlap":
            root = tmp_path / "repository-link"
            root.symlink_to(repository, target_is_directory=True)
        choices["artifact_root"] = str(root)
        with pytest.raises(ValueError, match="overlap"):
            starter_template(capture, choices)
        return
    template = starter_template(capture, choices)
    requirement = template["validation_requirements"][0]
    if defect == "missing-root":
        requirement["isolation_root"] = None
        diagnostic = "outside-repository artifact requires a dispatched isolation root"
    elif defect == "execution-isolation":
        requirement["requires_isolation"] = True
        diagnostic = "isolated working directories"
    else:
        requirement["allowed_artifacts"].append({"path": "AGENTS.md", "kind": "report", "repository_status": "ignored"})
        diagnostic = "not ignored"
    with pytest.raises(ValueError, match=diagnostic):
        plan_from_document(
            bootstrap_document(capture, template), catalog_path=DEFAULT_ROUTING_CATALOG, skill_roots=(DEFAULT_SKILL_ROOT,), repository_root=repository
        )


def test_starter_does_not_replace_existing_bundle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, choices = _fixture(tmp_path)
    assert _invoke(tmp_path, capture, choices)[0] == 0
    capsys.readouterr()
    output = tmp_path / "bootstrap.json"
    original = output.read_bytes()
    choices["environment"] = "different executor"
    assert _invoke(tmp_path, capture, choices)[0] == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert output.read_bytes() == original


@pytest.mark.parametrize(
    ("required", "selected", "ready"),
    [
        ("use_default", None, True),
        ("use_default", "use_default", True),
        ("require_escalated", "require_escalated", True),
        ("require_escalated", "use_default", False),
        ("use_default", "require_escalated", False),
    ],
)
def test_starter_executor_permissions(tmp_path: Path, capsys: pytest.CaptureFixture[str], required: str, selected: str | None, ready: bool) -> None:
    capture, choices = _fixture(tmp_path)
    if required == "require_escalated":
        choices["features"].append("executor-permissions=require_escalated")
    if selected is not None:
        choices["execution_prerequisites"]["sandbox_permissions"] = selected
    status, output = _invoke(tmp_path, capture, choices)
    receipt = json.loads(capsys.readouterr().out)
    assert (status == 0) == ready
    assert receipt["dispatch_allowed"] == ready
    assert bool(receipt["next_command"]) == ready
    unit = json.loads(output.read_bytes())["preflight_report"]["units"][0]
    assert unit["executor_requirements"]["sandbox_permissions"] == required
    assert not list(Path(choices["artifact_root"]).iterdir())


@pytest.mark.parametrize("suffix", [".artifacts", ".ARTIFACTS", ".control", ".runtime"])
def test_bootstrap_rejects_directory_suffix_before_publication(tmp_path: Path, capsys: pytest.CaptureFixture[str], suffix: str) -> None:
    capture, choices = _fixture(tmp_path)
    source, config = tmp_path / "capture.json", tmp_path / "choices.json"
    source.write_text(json.dumps(capture), encoding="utf-8")
    config.write_text(json.dumps(choices), encoding="utf-8")
    output = tmp_path / f"review{suffix}"
    args = ["--capture", str(source), "--starter-config", str(config), "--output", str(output)]
    before = set(tmp_path.iterdir())
    if suffix == ".runtime":
        script = DEFAULT_SKILL_ROOT / "review-graph/scripts/review_graph_bootstrap.py"
        result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True, text=True, check=False, timeout=60)  # noqa: S603
        assert result.returncode == 2
        error = result.stderr
    else:
        assert main(args) == 2
        error = capsys.readouterr().err
    assert "reserved directory suffix" in error
    assert set(tmp_path.iterdir()) == before


def test_sibling_bootstraps_preserve_each_immutable_store(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    capture, choices = _fixture(tmp_path)
    source = tmp_path / "capture.json"
    source.write_text(json.dumps(capture), encoding="utf-8")

    def materialize(name: str) -> Path:
        root = tmp_path / f"{name}-validation"
        root.mkdir(exist_ok=True)
        template = starter_template(capture, {**choices, "artifact_root": str(root)})
        planning = tmp_path / f"{name}-input.json"
        planning.write_text(json.dumps(template), encoding="utf-8")
        output = tmp_path / f"{name}.json"
        assert main(["--capture", str(source), "--input", str(planning), "--output", str(output)]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["next_command"][2] == "materialize-dispatches"
        assert runtime_main(receipt["next_command"][2:]) == 0
        capsys.readouterr()
        return Path(json.loads(output.read_bytes())["materialization_input"]["artifact_store"])

    first = materialize("original")
    evidence = {path: path.read_bytes() for path in first.rglob("*") if path.is_file()}
    assert first / "synthesis-publication-plan.json" in evidence
    second = materialize("revised")
    assert second != first
    assert materialize("revised") == second
    assert {path: path.read_bytes() for path in first.rglob("*") if path.is_file()} == evidence


def test_starter_preflight_continuation_preserves_plan(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    capture, choices = _fixture(tmp_path)
    choices["features"].append("executor-permissions=require_escalated")
    assert _invoke(tmp_path, capture, choices)[0] == 2
    receipt = json.loads(capsys.readouterr().out)
    original_path = tmp_path / "bootstrap.json"
    original = original_path.read_bytes()
    saved = json.loads(original)
    prerequisite = saved["preflight_report"]["validation_reuse_prerequisite"]
    assert receipt["validation_reuse_prerequisite"] == prerequisite
    refreshed = {**prerequisite, "registry_present": not prerequisite["registry_present"]}
    monkeypatch.setattr("review_graph_runtime.validation_reuse_prerequisite", lambda _root: refreshed)
    choices["execution_prerequisites"]["sandbox_permissions"] = "require_escalated"
    (tmp_path / "choices.json").write_text(json.dumps(choices))
    assert main(receipt["preflight_retry_command"][2:]) == 0
    result = json.loads(capsys.readouterr().out)
    bundle = json.loads(Path(result["next_operation_inputs"]["input"]).read_bytes())
    assert result["validation_reuse_prerequisite"] == bundle["preflight_report"]["validation_reuse_prerequisite"] == refreshed
    for field in ("plan", "planning_input", "materialization_input", "lifecycle_input", "capture"):
        assert bundle[field] == saved[field]
    assert bundle["starter_metrics"]["protocol_operations"] == ["preflight-validation"]
    assert original_path.read_bytes() == original
    assert result["next_command"][2] == "materialize-dispatches"
    choices["environment"] = "changed planning identity"
    (tmp_path / "choices.json").write_text(json.dumps(choices))
    assert main(receipt["preflight_retry_command"][2:]) == 2
    assert "cannot change planning choices" in capsys.readouterr().err


def _recover_private_cache(request: dict[str, Any], root: Path, repo: Path) -> tuple[Path, Path]:
    """Preserve prior cache evidence and repeat preflight with an identical gate."""
    unit = request["plan"]["coalesced_validation_units"][0]
    identity = obligation_identity(deepcopy(unit), str(repo))
    cache = root / "uv-cache"
    member = cache / "archive-v0/debugpy/public_api.py"
    member.parent.mkdir(parents=True)
    member.write_bytes(b"prior data")
    alias = root.parent / "alias"
    alias.hardlink_to(member)
    report = preflight_validation(request)
    assert report["status"] == "blocked"
    [reason] = report["units"][0]["execution_blockers"]
    assert "multiple hard links" in reason
    assert str(member) in reason
    assert "same approved path" in reason
    assert "shared" in reason
    preserved = cache.rename(root.parent / "prior-cache")
    cache.mkdir(mode=0o700)
    assert preflight_validation(request)["status"] == "ready"
    assert obligation_identity(unit, str(repo)) == identity
    assert not list(cache.iterdir())
    return alias, preserved / member.relative_to(cache)


@pytest.mark.parametrize("grant", [True, False])
def test_confined_nested_cache_and_followup(tmp_path: Path, *, grant: bool) -> None:
    capture, choices = _fixture(tmp_path)
    repo = Path(capture["repository_root"])
    root = Path(choices["artifact_root"])
    xdg = root / "xdg-cache"
    choices["command_policy"]["reason"] = "Local Just recipe runs the confined cache fixture and echoes completion."
    choices["execution_prerequisites"].update(executables=["env", "just", sys.executable], reason="Native Just and the current Python interpreter")
    protected = tmp_path / "undeclared"
    child = shlex.join([sys.executable, "-I", str(Path(__file__).with_name("nested_cache_fixture.py")), str(protected)])
    (repo / "justfile").write_text(f"ci:\n    @{child}\n    @echo later\n")
    capture = _scope_data("git", repo, "branch", capture["merge_base"], capture["requested_paths"])
    status, output = _invoke(tmp_path, capture, choices)
    assert status == 0
    bundle = json.loads(output.read_bytes())
    request = bundle["preflight_input"]
    unit = request["plan"]["coalesced_validation_units"][0]
    assert str(xdg) in request["cache_paths"]
    assert f"XDG_CACHE_HOME={xdg}" in unit["environment"]
    alias, prior_member = _recover_private_cache(request, root, repo)
    entries = materialize_dispatches(bundle["materialization_input"])["dispatches"]
    entry = next(item for item in entries if item["dispatch"]["mode"] == "validation")
    if not grant:
        dispatch = entry["dispatch"]
        artifacts = dispatch["validation_unit"]["allowed_artifacts"]
        artifacts[:] = [item for item in artifacts if item["path"] != str(xdg)]
        del dispatch["timing_prerequisite"]["write_paths"][str(xdg)]
    run, _elapsed = _run_fixture_launch(entry, 0)
    log = (root / "ci.log").read_text()
    assert not protected.exists()
    assert (root / "uv-cache/receipt").read_bytes() == b"fresh"
    assert alias.samefile(prior_member)
    assert alias.read_bytes() == b"prior data"
    if grant:
        assert run.returncode == 0, (log, run.stderr)
        assert (xdg / "zizmor/tmp").read_bytes() == b"audit"
        assert log.splitlines() == ["undeclared write blocked", "later"]
    else:
        assert run.returncode != 0
        assert "PermissionError" in log
        assert "later" not in log
        assert not xdg.exists()
