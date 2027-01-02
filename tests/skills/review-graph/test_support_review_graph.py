"""Shared structural builders for review graph tests."""

import json
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from capture_scope import _scope_data, persist_capture
from graph_paths import REFERENCES, SKILL_ROOT
from research_repo_tools.process import run_command_bytes
from review_graph_integrity import digest_bytes, digest_json
from review_graph_plan import GraphPlan, plan_from_document
from review_graph_runtime import build_routing_projection_document, compile_validation, main, materialize_dispatches, publish_worker_payload_bytes
from review_graph_timing import _seconds, timing_documents
from review_graph_validation_outputs import dispatch_write_paths

ROUTING_CATALOG = REFERENCES / "routing-catalog.json"
VALIDATOR_SKILL = SKILL_ROOT / "review-validator" / "SKILL.md"
VALIDATOR_CONTRACT = SKILL_ROOT / "review-validator" / "references" / "graph-dispatch.md"
STATE_FIXTURE = "tests/skills/review-graph/fixtures/state.rs"
SCHEMA_ROOT = REFERENCES / "schemas"


def _publish(entry: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Publish fixture evidence through the contract written for this worker."""
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    return publish_worker_payload_bytes(contract, json.dumps(payload).encode())


def _fixture_observations(entry: dict[str, Any], capture: dict[str, Any], snapshots: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Publish full immutable captures and optional workspace seals at the dispatched paths."""
    from review_graph_runtime import _publish_workspace_observation  # noqa: PLC0415

    observations = entry["dispatch"]["validation_observations"]
    for phase, observation in observations.items():
        persist_capture(capture, Path(observation["capture_path"]))
        if snapshots is not None:
            _publish_workspace_observation(
                Path(observation["workspace_path"]), json.dumps({**snapshots[phase], "capture_digest": digest_json(capture)}).encode()
            )
    return observations


def _prepare_fixture_timing(entry: dict[str, Any]) -> None:
    """Explicitly approve a fixture shell without executing the dispatched command."""
    writes, _manifest = timing_documents(entry["dispatch"], None if entry["dispatch"]["validation_unit"].get("doi_plan") else {"shell_argv": ["/bin/sh", "-c"]})
    for path, content in writes.items():
        path.write_bytes(content)


def _fixture_launches(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Load the timing transport for a test worker, preparing it if needed."""
    path = Path(entry["dispatch"]["timing_prerequisite"]["manifest_path"])
    if not path.exists():
        _prepare_fixture_timing(entry)
    return json.loads(path.read_bytes())["launches"]


def _run_fixture_launch(entry: dict[str, Any], index: int, *, env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[bytes], str]:
    """Run the exact fixture command with the validator timer and report its measured duration."""
    launch = _fixture_launches(entry)[index]
    run = subprocess.run(launch["execute_command"], env=env, capture_output=True, check=False, timeout=60)  # noqa: S603 - test-owned launch.
    finished = json.loads(Path(launch["receipt_path"]).read_bytes().splitlines()[-1])
    assert finished["status"] == "completed"
    assert finished["exit_code"] == run.returncode
    return run, f"{finished['elapsed_seconds']}s"


def _fixture_receipts(entry: dict[str, Any], payload: dict[str, Any]) -> None:
    """Model saved receipts for lifecycle fixtures whose commands and outcomes are synthetic."""
    for launch, row in zip(_fixture_launches(entry), payload["executions"], strict=True):
        spec = json.loads(Path(launch["launch"]["path"]).read_bytes())
        started = {**spec, "event": "attempt-started"}
        finished = {"event": "finished", "exit_code": row["exit_code"]}
        if row["exit_code"] is None:
            finished.update(status="launch-failed", command_started=False, elapsed_seconds=0, error_type="PermissionError", errno=1)
        else:
            status = "interrupted" if row["result"] == "blocked" else "completed"
            finished.update(status=status, command_started=True, elapsed_seconds=float(_seconds(row["elapsed"])))
        if "doi_plan" in spec and row["exit_code"] == 2 and row["evidence"].startswith("PermissionError:"):
            finished["failure"] = {"errno": 1, "diagnostic": row["evidence"]}
        if "doi_plan" in spec and row["exit_code"] in (0, 1):
            finished["report_digest"] = digest_bytes(Path(spec["doi_plan"]["request"]["report"]).read_bytes())
        with Path(launch["receipt_path"]).open("xb") as stream:
            stream.write((json.dumps(started) + "\n" + json.dumps(finished) + "\n").encode())


def _compile_timed_fixture(document: dict[str, Any], *, store: Path | None = None) -> tuple[bytes, dict[str, Any]]:
    """Model the approved launches before exercising the real compiler on synthetic results."""
    dispatch, payload = document["dispatch"], document["payload"]
    unit = dispatch["validation_unit"]
    if store is not None:
        dispatch.update(mode="validation", node_id=unit["node_id"], source_state=unit["source_state"])
        dispatch["timing_prerequisite"] = {"manifest_path": str(store / "fixture.timing.json"), "write_paths": dispatch_write_paths(dispatch)}
    if unit["commands"] and any(row["exit_code"] is not None for row in payload["executions"]):
        _fixture_receipts({"dispatch": dispatch}, payload)
    return compile_validation(document)


def _prepare_all_fixture_timing(dispatch_set: dict[str, Any]) -> None:
    """Prepare missing validator transport for lifecycle-only execution fixtures."""
    for entry in dispatch_set["dispatches"]:
        dispatch = entry["dispatch"]
        if dispatch["mode"] == "validation" and not Path(dispatch["timing_prerequisite"]["manifest_path"]).exists():
            _prepare_fixture_timing(entry)


def _finalize_fixture_proof(result: dict[str, Any], *, output: Path) -> dict[str, Any]:
    """Finalize a continuation through the CLI and read its saved proof."""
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
                result["capture_path"],
                "--output",
                str(output),
            ]
        )
        == 0
    )
    return json.loads(output.read_bytes())


def _captured_rust_repository(tmp_path: Path, *, branch: bool = False) -> dict[str, Any]:
    """Capture fresh Git state with the real source, ignore rules and instructions."""
    git = shutil.which("git")
    assert git is not None
    repository = tmp_path / "repository"
    repository.mkdir()
    source_root = SKILL_ROOT.parents[2]
    for name in (".gitignore", "AGENTS.md"):
        (repository / name).write_bytes((source_root / name).read_bytes())
    source = repository / STATE_FIXTURE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"pub fn previous_state() {}\n" if branch else (source_root / STATE_FIXTURE).read_bytes())
    for arguments in (
        ("init", "--initial-branch=main"),
        ("config", "user.email", "review@example.com"),
        ("config", "user.name", "Review Test"),
        ("add", "."),
        ("commit", "-m", "Initial fixture"),
    ):
        run_command_bytes(git, ("-C", str(repository), *arguments))
    base = None
    if branch:
        base = run_command_bytes(git, ("-C", str(repository), "rev-parse", "HEAD")).stdout.decode().strip()
        source.write_bytes((source_root / STATE_FIXTURE).read_bytes())
        run_command_bytes(git, ("-C", str(repository), "add", STATE_FIXTURE))
        run_command_bytes(git, ("-C", str(repository), "commit", "-m", "Update fixture state"))
    return _scope_data(git, repository, "branch" if branch else "baseline", base, (STATE_FIXTURE,))


def _sparse_plan_document(*, source: str = STATE_FIXTURE) -> dict[str, Any]:
    """Build a compact Rust routing fixture with a no-op baseline for graph tests.

    The two selected audits share a source file so tests can exercise distinct
    evidence owners. Tests that need verified source state supply a real capture.
    """
    # Only the sample under tests/ matches test-target candidates. Other fixtures
    # supply their own root state.rs and may add actual test targets later.
    skipped = ("rust.style",)
    if source == STATE_FIXTURE:
        skipped += ("rust.debuggability", "rust.scientific", "rust.iter-control", "rust.simplification", "rust.tests")
    return {
        "captured_paths": [source],
        "concrete_change_target": False,
        "consulted_routers": ["review-graph", "rust-review-orchestrator"],
        "execution_profile": "grouped",
        "release_readiness": False,
        "routing_overrides": [
            {
                "applicability_evidence": ["state.rs changes Rust state behavior"],
                "catalog_id": "rust.invariants",
                "disposition": "selected",
                "owners": ["rust"],
                "reason": "state transition behavior changed",
                "review_surface": [source],
            },
            {
                "catalog_id": "rust.build",
                "disposition": "selected",
                "reason": "Fixture explicitly exercises the Rust build owner and its independent evidence",
                "applicability_evidence": ["The synthetic source participates in a build contract"],
                "owners": ["rust"],
                "review_surface": [source],
            },
            *(
                {
                    "catalog_id": catalog_id,
                    "disposition": "not-applicable",
                    "reason": "This synthetic two-audit protocol fixture exercises state and build evidence",
                    "applicability_evidence": ["This single state function has no file convention, tests, diagnostics, loops or arithmetic"],
                    "owners": ["rust"],
                    "review_surface": [source],
                }
                for catalog_id in skipped
            ),
        ],
        "scope_mode": "baseline",
        "validation_requirements": [
            {
                "allowed_artifacts": [],
                "artifact_owner": "repository",
                "authority": "repository baseline",
                "baseline": True,
                "canonical_recipe": "true",
                "capture_command": "capture_scope.py --mode baseline",
                "captured_paths": [source],
                "commands": ["true"],
                "dependency_policy": "stop-on-failure",
                "elapsed_time_budget": "30s",
                "environment": "current host",
                "evidence_id": None,
                "execution_strategy": "sequential",
                "expected_evidence": "baseline command completes",
                "features": [],
                "independence_basis": "none",
                "meaningful_skips": [],
                "mutation_classification": "non-mutating under validation-only",
                "mutation_lock": "repository read-only",
                "planning_blocker": None,
                "platform": "current host",
                "request": "validate compact routing fixture",
                "requested_scope": "baseline",
                "required": True,
                "requirement_id": "baseline-validation",
                "selection_reason": "bounded graphs require baseline validation",
                "source_state": ["scope", "worktree", "repository"],
                "toolchain": "system",
                "working_directories": [str(SKILL_ROOT.parents[2])],
            }
        ],
    }


def _assessed_fixture_candidates(paths: list[str], routers: list[str], selected: dict[str, str]) -> list[dict[str, Any]]:
    """Supply explicit judgments for structural fixtures; never production routing."""
    projection = build_routing_projection_document(
        {"captured_paths": paths, "consulted_routers": routers}, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,)
    )
    return [
        {
            "catalog_id": entry["catalog_id"],
            "disposition": "selected" if entry["catalog_id"] in selected else "not-applicable",
            "reason": selected.get(entry["catalog_id"], "Fixture contract has no change to this specialist's concern"),
            "applicability_evidence": [selected.get(entry["catalog_id"], "Explicit fixture scope excludes this concern; path match is only a candidate")],
            "review_surface": entry["matched_paths"],
            "owners": ["documentation" if entry["catalog_id"].startswith("docs.") else entry["catalog_id"].split(".")[0]],
        }
        for entry in projection["entries"]
        if entry["target_kind"] == "leaf" and entry["matched_paths"] and not entry["catalog_id"].startswith("repo.")
    ]


def _run_test_git(git: str, *arguments: str) -> None:
    """Run a fixture Git command and raise on a failed setup step."""
    run_command_bytes(git, arguments)


def _baseline_capture() -> dict[str, Any]:
    """Build a baseline capture with fixed path bounds and source fingerprints."""
    return {
        "base_ref": None,
        "branch": "main",
        "capture_mode": "baseline",
        "captured_path_line_bounds": {STATE_FIXTURE: 3},
        "captured_scope_paths": [STATE_FIXTURE],
        "captured_worktree_fingerprint": "captured-worktree",
        "head": "head",
        "merge_base": None,
        "repository_root": str(SKILL_ROOT.parents[2]),
        "repository_state_fingerprint": "captured-repository",
        "requested_paths": [],
        "scope_fingerprint": "captured-scope",
        "status": [],
        "untracked_paths": [],
    }


def _json_plan(plan: GraphPlan) -> dict[str, object]:
    """Round-trip a plan through JSON so callers see the same field types as a saved plan."""
    value = json.loads(json.dumps(asdict(plan)))
    assert isinstance(value, dict)
    return cast("dict[str, object]", value)


def _sparse_plan(*, repository: Path = SKILL_ROOT.parents[2]) -> GraphPlan:
    """Parse the minimal planning document against the repository's real routing catalog."""
    return plan_from_document(_sparse_plan_document(), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)


def _set_fixture_routing(document: dict[str, Any], decision: dict[str, Any]) -> None:
    """Replace a fixture judgment when a test changes that owner's contract."""
    document["routing_overrides"] = [item for item in document["routing_overrides"] if item["catalog_id"] != decision["catalog_id"]]
    document["routing_overrides"].append(decision)


def _complete_structural_fixture_routing(document: dict[str, Any], paths: list[str]) -> None:
    """Make this broad protocol fixture's intentional all-owner selection explicit."""
    projection = build_routing_projection_document(
        {"captured_paths": paths, "consulted_routers": document["consulted_routers"]}, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,)
    )
    existing = {item["catalog_id"] for item in document["routing_overrides"]}
    document["routing_overrides"].extend(
        {
            "catalog_id": entry["catalog_id"],
            "disposition": "selected",
            "reason": "Protocol fixture deliberately exercises every candidate owner",
            "applicability_evidence": ["Synthetic multi-owner lifecycle and identity coverage"],
            "review_surface": entry["matched_paths"],
            "owners": ["documentation" if entry["catalog_id"].startswith("docs.") else entry["catalog_id"].split(".")[0]],
        }
        for entry in projection["entries"]
        if entry["target_kind"] == "leaf" and entry["matched_paths"] and entry["catalog_id"] not in existing and not entry["catalog_id"].startswith("repo.")
    )


def _late_handoff_replan() -> GraphPlan:
    """Build the Rust plan that results from a handoff discovered after initial routing."""
    document = _sparse_plan_document()
    document["consulted_routers"] = ["review-graph", "rust-review-orchestrator", "python-review-orchestrator"]
    document["routing_overrides"] = [
        *(item for item in document["routing_overrides"] if item["disposition"] == "not-applicable"),
        {
            "applicability_evidence": ["accepted build audit from the unchanged source state"],
            "catalog_id": "rust.build",
            "disposition": "exact-evidence-reused",
            "evidence_id": "review:audit-001",
            "owners": ["rust"],
            "reason": "the prior Rust build audit is exact for this source state",
            "review_surface": [STATE_FIXTURE],
        },
        {
            "applicability_evidence": ["accepted audit from the unchanged source state"],
            "catalog_id": "rust.invariants",
            "disposition": "exact-evidence-reused",
            "evidence_id": "review:audit-002",
            "owners": ["rust"],
            "reason": "the prior Rust invariant audit is exact for this source state",
            "review_surface": [STATE_FIXTURE],
        },
        {
            "applicability_evidence": ["accepted handoff identified notebook ownership"],
            "catalog_id": "repo.python",
            "disposition": "selected",
            "reason": "late handoff requires the Python surface router",
        },
        {
            "applicability_evidence": ["accepted handoff identified notebook semantics"],
            "catalog_id": "python.notebook",
            "disposition": "selected",
            "owners": ["python"],
            "reason": "late handoff requires a notebook audit",
            "review_surface": [STATE_FIXTURE],
        },
    ]
    return plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])


def _worker_input_document(artifact_store: Path, plan: GraphPlan, *, repository: Path = SKILL_ROOT.parents[2]) -> dict[str, Any]:
    """Build the request for a fixture plan before writing its worker inputs."""
    return {
        "artifact_store": str(artifact_store),
        "authorization": "review-only",
        "plan": _json_plan(plan),
        "repository_root": str(repository),
        "source_state": ["scope", "worktree", "repository"],
        "state_verification_command": "capture_scope.py --mode baseline",
    }


def _worker_input_fixture(tmp_path: Path, *, repository: Path = SKILL_ROOT.parents[2]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Materialize the sparse plan's worker inputs in a temporary artifact store."""
    document = _worker_input_document(tmp_path / "proof", _sparse_plan(repository=repository), repository=repository)
    return document, materialize_dispatches(document)


def _materialize(
    tmp_path: Path,
    capture: dict[str, Any],
    plan: Any,
    *,
    authorization: str = "review-only",
    state_verification_command: str = "capture_scope.py --mode baseline",
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    """Persist dispatches bound to the scope, worktree, and repository fingerprints in the capture."""
    state = [capture[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")]
    lifecycle = {"plan": _json_plan(plan), "source_state": state}
    entries = materialize_dispatches(
        {
            **lifecycle,
            "artifact_store": str(tmp_path / "old"),
            "repository_root": capture["repository_root"],
            "authorization": authorization,
            "state_verification_command": state_verification_command,
        }
    )
    dispatches = tmp_path / "dispatches.json"
    dispatches.write_text(json.dumps(entries))
    return lifecycle, entries, dispatches
