"""Applicable coverage survives truthful partial publication and archive classification."""

import json
import shutil
from argparse import Namespace
from pathlib import Path
from typing import Any, cast

import pytest
import review_graph_runtime as runtime
from capture_scope import _scope_data
from review_graph_bootstrap import bootstrap_document
from review_graph_discovery import SourceDiscovery
from review_graph_plan import plan_from_document
from review_graph_reuse import source_snapshot
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    _assessed_fixture_candidates,
    _complete_structural_fixture_routing,
    _materialize,
    _publish,
    _set_fixture_routing,
    _sparse_plan_document,
)
from test_support_review_graph_capture import _capture, _commit_all, _init_repo
from test_support_review_graph_evidence import _payload
from test_support_review_graph_lifecycle import _baseline_planning_inputs, _compile_repair_fixture_entry

ACTIVE = ["docs/current.md", "docs/remaining.md"]
ARCHIVES = ["docs/archive/history.md", "docs/archive/CHANGELOG.md"]


def test_direct_specialists_reach_repository_synthesis_and_accept_benchmark_handoffs(tmp_path: Path) -> None:
    repository = tmp_path / "consumer"
    _init_repo(repository)
    routes = {
        "csharp.service": ("csharp-service-boundaries", "api/OrdersController.cs"),
        "csharp.parse": ("csharp-parse-dont-validate", "api/OrdersController.cs"),
        "csharp.tests": ("csharp-test-quality", "api/OrdersTests.cs"),
        "typescript.async-ui": ("typescript-async-ui", "web/Orders.tsx"),
        "javascript.parse": ("javascript-parse-dont-validate", "web/parseOrders.ts"),
        "javascript.tests": ("javascript-test-quality", "web/tests/orders.test.js"),
        "scientific.benchmarking": ("scientific-benchmarking", "benchmarks/queries.json"),
    }
    paths = sorted({"justfile", *(path for _, path in routes.values())})
    for path in paths:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    _commit_all(repository)
    capture = _capture(repository, "baseline")
    routers = ["review-graph"]
    assessments = _assessed_fixture_candidates(paths, routers, {key: f"Review {path}" for key, (_, path) in routes.items()})
    for row in assessments:
        path = routes[row["catalog_id"]][1]
        assert path in row["review_surface"]
        row["review_surface"] = [path]
    document = _sparse_plan_document()
    document.update(consulted_routers=routers, routing_overrides=assessments)
    document["validation_requirements"][0]["working_directories"] = [str(repository)]
    plan = plan_from_document(bootstrap_document(capture, document), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    _, entries, _ = _materialize(tmp_path, capture, plan)
    nodes = dict(plan.requirement_to_node)
    dispatches = {item["node_id"]: item["dispatch"] for item in entries["dispatches"]}
    synthesis = next(node for node in plan.actual_worker_nodes if node.skill_id == "repository-production-review")
    for key, (skill, path) in routes.items():
        dispatch = dispatches[nodes[key]]
        assert dispatch["skill_id"] == skill
        assert dispatch["owned_paths"] == [path]
        assert str(SKILL_ROOT / "review-graph/references/dry.md") in dispatch["reference_paths"]
        assert nodes[key] in synthesis.predecessors
    tooling = dispatches[nodes["repo.tooling"]]
    assert {"catalog_id": "scientific.benchmarking", "skill_id": "scientific-benchmarking"} in tooling["handoff_destinations"]


@pytest.mark.parametrize("mode", ["worktree", "baseline"])
def test_rust_ownership_dispatch_preserves_parent_context_and_workspace_scope(tmp_path: Path, mode: str) -> None:
    """An added private child needs its unchanged declaration even in a one-file review."""
    fixture = Path(__file__).resolve().parents[1] / "rust-review-orchestrator/fixtures/ownership"
    repository = tmp_path / "sampling"
    child = "src/chain/step_serde.rs"
    _init_repo(repository)
    shutil.copytree(fixture, repository, dirs_exist_ok=True, ignore=shutil.ignore_patterns("target", "step_serde.rs"))
    _commit_all(repository)
    shutil.copyfile(fixture / child, repository / child)
    capture = _capture(repository, mode)
    paths = cast("list[str]", capture["captured_scope_paths"])
    routers = ["review-graph", "rust-review-orchestrator"]
    selected = {"rust.style": "Follow the private module declaration", "rust.build": "Inspect the optional encoding feature"}
    if mode == "baseline":
        routers.append("docs-review-orchestrator")
        selected.update({"rust.simplification": "Compare both reports and their tests", "docs.repository": "Check the workspace conventions"})
    template = _sparse_plan_document()
    del template["concrete_change_target"]
    template.update(consulted_routers=routers, routing_overrides=_assessed_fixture_candidates(paths, routers, selected))
    template["validation_requirements"][0]["working_directories"] = [str(repository)]
    if mode == "worktree":
        template["scope_mode"] = "changed-file-only"
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    _, entries, _ = _materialize(tmp_path, capture, plan, state_verification_command=f"capture_scope.py --mode {mode}")
    dispatches = {item["node_id"]: item["dispatch"] for item in entries["dispatches"]}
    nodes = dict(plan.requirement_to_node)
    style = dispatches[nodes["rust.style"]]
    assert Path(style["skill_path"]) == SKILL_ROOT / "rust-style-hygiene/SKILL.md"
    if mode == "worktree":
        assert style["owned_paths"] == [child]
        context = SourceDiscovery((".",), (), ()).select(source_snapshot(capture))
        assert {"Cargo.toml", "README.md", "src/lib.rs", "src/chain.rs"} <= set(context)
    else:
        assert set(style["owned_paths"]) == {path for path in paths if path.endswith(".rs")}
        assert {"wire/api.rs", "wire/frame/size.rs", "tests/chain.rs", "tests/chain/support.rs", "src/energy.rs", child} <= set(style["owned_paths"])
        simplification = dispatches[nodes["rust.simplification"]]
        assert {"src/chain.rs", "src/energy.rs", "tests/chain/support.rs"} <= set(simplification["owned_paths"])
        assert str(SKILL_ROOT / "review-graph/references/dry.md") in simplification["reference_paths"]


@pytest.mark.parametrize("mode", ["baseline", "worktree"])
def test_rust_style_coverage_is_per_skill_and_focused_scope_stays_focused(tmp_path: Path, mode: str) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    conventional = ["src/lib.rs", "tests/smoke.rs", "benches/common/helpers.rs", "examples/demo.rs"]
    nested_module = "crates/helper/src/geometry/predicates.rs"
    other_rust = ["build.rs", nested_module, "tools/fixtures/input.rs"]
    for path in [*conventional, *other_rust]:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("pub fn demo() {}\n")
    capture = _scope_data(git, repository, mode, None, ())
    if mode == "worktree":
        template["routing_overrides"] = []
        template["consulted_routers"] = ["review-graph", "rust-review-orchestrator"]
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    document = bootstrap_document(capture, template)
    projection = runtime.build_routing_projection_document(document)
    # Project every captured Rust input, including generators and fixtures.
    # The unchanged state.rs belongs only to the baseline.
    paths = [*conventional, *other_rust]
    if mode == "baseline":
        paths.append("state.rs")
    matched = next(item["matched_paths"] for item in projection["entries"] if item["catalog_id"] == "rust.style")
    assert set(matched) == set(paths)
    override = {
        "catalog_id": "rust.style",
        "disposition": "selected",
        "reason": "Check Rust file conventions across the projected review surface",
        "applicability_evidence": matched,
        "owners": ["rust"],
        "review_surface": matched,
    }
    _set_fixture_routing(document, override)
    build = next(item for item in document["routing_overrides"] if item["catalog_id"] == "rust.build")
    build["review_surface"] = list(dict.fromkeys([*build["review_surface"], *other_rust]))
    plan = plan_from_document(document, repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    style_id = dict(plan.requirement_to_node)["rust.style"]
    style = next(node for node in plan.actual_worker_nodes if node.node_id == style_id)
    assert set(style.coverage) == set(paths)
    _lifecycle, dispatches, _path = _materialize(tmp_path, capture, plan)
    assert set(next(item for item in dispatches["dispatches"] if item["node_id"] == style_id)["dispatch"]["owned_paths"]) == set(paths)
    # Other reviewers still own the missing paths; union coverage cannot discharge style.
    assert set(paths[2:]) <= {path for node in plan.actual_worker_nodes if node.node_id != style_id and node.mode == "audit" for path in node.coverage}
    override["review_surface"] = paths[:2]
    if mode == "worktree":
        iterator = next(item for item in document["routing_overrides"] if item["catalog_id"] == "rust.iter-control")
        iterator["review_surface"] = [nested_module]
    narrowed = plan_from_document(document, repository_root=repository)
    if mode == "baseline":
        assert not narrowed.dispatch_allowed
        assert any("rust.style whole-repository coverage" in blocker and all(path in blocker for path in paths[2:]) for blocker in narrowed.blockers)
    else:
        assert narrowed.dispatch_allowed, narrowed.blockers
        assert next(node for node in narrowed.actual_worker_nodes if "rust.style" in node.requirement_ids).coverage == tuple(paths[:2])
        assert next(node for node in narrowed.actual_worker_nodes if "rust.iter-control" in node.requirement_ids).coverage == (nested_module,)


@pytest.mark.parametrize(
    ("path", "specialists", "declined"),
    [
        ("examples/const_det_4x4.rs", ("rust.errors", "rust.iter-control", "rust.simplification"), "rust.scientific"),
        ("benches/common/exact.rs", ("rust.errors", "rust.iter-control", "rust.simplification"), "rust.scientific"),
        ("tests/proptest_interval.rs", ("rust.scientific", "rust.iter-control"), "rust.simplification"),
    ],
)
def test_focused_rust_dispatch_respects_semantic_decisions(tmp_path: Path, path: str, specialists: tuple[str, ...], declined: str) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    target = repository / path
    target.parent.mkdir(parents=True)
    target.write_text("pub fn demo() {}\n")
    (repository / "unrelated.rs").write_text("pub fn unrelated() {}\n")
    capture = _scope_data(git, repository, "worktree", None, (path,))
    template.update(scope_mode="changed-file-only", consulted_routers=["review-graph", "rust-review-orchestrator"], routing_overrides=[])
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    overrides = {item["catalog_id"]: item for item in template["routing_overrides"]}
    overrides[declined].update(
        disposition="not-applicable",
        reason="No numerical change" if declined == "rust.scientific" else "The independent oracle introduces no duplicate helpers",
    )
    for specialist in specialists:
        # Let the planner assign the default surface from the specialist's own projection.
        del overrides[specialist]["review_surface"]
    plan = plan_from_document(bootstrap_document(capture, template), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    assert declined not in dict(plan.requirement_to_node)
    _lifecycle, dispatches, _path = _materialize(tmp_path, capture, plan)
    owned = {item["node_id"]: item["dispatch"]["owned_paths"] for item in dispatches["dispatches"]}
    for specialist in specialists:
        assert owned[dict(plan.requirement_to_node)[specialist]] == [path]


@pytest.mark.parametrize("focus", ["sampler", "ising", "simulate", None], ids=["demo", "export", "command", "whole-library"])
def test_rust_cli_dispatch_keeps_library_example_boundaries(tmp_path: Path, focus: str | None) -> None:
    """Carry the semantic decisions from rust-cli-design/library-examples.md through dispatch."""
    git, repository, template, _ = _baseline_planning_inputs(tmp_path)
    demo, exporter, command = "examples/sampler.rs", "examples/ising.rs", "examples/simulate.rs"
    examples = {demo, exporter, command}
    (repository / "examples").mkdir()
    for path in examples:
        (repository / path).touch()
    requested = () if focus is None else (f"examples/{focus}.rs",)
    capture = _scope_data(git, repository, "worktree" if requested else "baseline", None, requested)
    if requested:
        template.update(scope_mode="changed-file-only", consulted_routers=["review-graph", "rust-review-orchestrator"])
    template["routing_overrides"] = []
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    cli = next(item for item in template["routing_overrides"] if item["catalog_id"] == "rust.cli")
    candidates = set(requested) or examples
    assert set(cli["review_surface"]) == candidates
    reasons = {exporter: "Unexpected arguments overwrite notebook inputs", command: "Documented step count accepts zero"}
    selected = sorted(candidates & reasons.keys())
    if selected:
        cli.update(reason="Check only the affected process contracts", review_surface=selected, applicability_evidence=[reasons[path] for path in selected])
    else:
        cli.update(disposition="not-applicable", reason="Fixed sampler only prints a summary")

    plan = plan_from_document(bootstrap_document(capture, template), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    _, entries, _ = _materialize(tmp_path, capture, plan)
    dispatches = [item["dispatch"] for item in entries["dispatches"] if item["dispatch"]["skill_id"] == "rust-cli-design"]
    assert [sorted(dispatch["owned_paths"]) for dispatch in dispatches] == ([selected] if selected else [])
    for dispatch in dispatches:
        assert Path(dispatch["skill_path"]) == SKILL_ROOT / "rust-cli-design/SKILL.md"


@pytest.mark.parametrize("mode", ["baseline", "release-readiness"])
def test_rust_iterator_coverage_is_independent_of_style_and_build(tmp_path: Path, mode: str) -> None:
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path, instructions=True)
    source = "src/lib.rs"
    test = "tests/proptest_interval.rs"
    bench = "crates/core/benches/common/exact.rs"
    example = "examples/const_det_4x4.rs"
    required = [source, test, bench, example, "crates/core/src/api.rs", "crates/core/tests/check.rs", "crates/core/examples/common/demo.rs"]
    rust_paths = [*required, "build.rs", "tools/fixtures/input.rs"]
    (repository / "AGENTS.md").write_text(f"Exclude generated {bench} from iterator review.\n")
    for path in rust_paths:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("pub fn demo() {}\n")
    capture = _scope_data(git, repository, "baseline", None, ())
    template.update(scope_mode=mode, release_readiness=mode == "release-readiness")
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    document = bootstrap_document(capture, template)
    overrides = {item["catalog_id"]: item for item in document["routing_overrides"]}
    for owner in ("rust.style", "rust.build"):
        overrides[owner].update(disposition="selected", review_surface=[*rust_paths, "state.rs"], reason="Inspect all Rust files.")
    # Numerical evidence can be specific to a single test even when other candidates match.
    overrides["rust.scientific"]["review_surface"] = [test]
    iterator = overrides["rust.iter-control"]
    iterator["instruction_paths"] = ["AGENTS.md"]
    plan = plan_from_document(document, repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    _lifecycle, dispatches, _path = _materialize(tmp_path, capture, plan)
    owned = {item["node_id"]: set(item["dispatch"]["owned_paths"]) for item in dispatches["dispatches"]}
    nodes = dict(plan.requirement_to_node)
    assert owned[nodes["rust.iter-control"]] == set(required)
    assert owned[nodes["rust.scientific"]] == {test}
    for owner in ("rust.style", "rust.build"):
        assert owned[nodes[owner]] == {*rust_paths, "state.rs"}

    iterator["review_surface"] = [path for path in required if path not in {bench, example}]
    blocker = f"rust.iter-control whole-repository coverage omits required paths: {bench}, {example}"
    narrowed = plan_from_document(document, repository_root=repository)
    assert not narrowed.dispatch_allowed
    assert blocker in narrowed.blockers

    iterator.update(disposition="exact-evidence-reused", evidence_id="review:iterators")
    incomplete_reuse = plan_from_document(document, repository_root=repository)
    assert not incomplete_reuse.dispatch_allowed
    assert blocker in incomplete_reuse.blockers

    iterator["review_surface"] = required
    reused = plan_from_document(document, repository_root=repository)
    assert reused.dispatch_allowed, reused.blockers
    assert "rust.iter-control" not in dict(reused.requirement_to_node)
    assert set(next(item.planned_paths for item in reused.reused_review_identities if item.requirement_id == "rust.iter-control")) == set(required)

    iterator["disposition"] = "selected"
    del iterator["evidence_id"]
    document["review_scope_exclusions"] = [
        {"catalog_id": "rust.iter-control", "path": bench, "reason": "Generated benchmark helper", "policy_source": "AGENTS.md"}
    ]
    excluded = plan_from_document(document, repository_root=repository)
    assert excluded.dispatch_allowed, excluded.blockers
    surfaces = {item.catalog_id: set(item.review_surface) for item in excluded.routing_decisions}
    assert surfaces["rust.iter-control"] == set(required) - {bench}
    assert bench in surfaces["rust.style"] & surfaces["rust.build"]


def _fixture(
    tmp_path: Path, *, exclude_before: bool = False, citation_only_archives: bool = False, with_dois: bool = False, barrier: bool = False
) -> tuple[dict[str, Any], Namespace, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Prepare a partial inspection request with scope exclusions attributed to repository instructions."""
    git, repository, template, _capture = _baseline_planning_inputs(tmp_path, instructions=True)
    if barrier:
        template.update(concrete_change_target=True, change_target="captured fixture", independent_review_after_audits=True)
    (repository / "AGENTS.md").write_text("Historical archives and generated changelog archives are excluded from citation maintenance.\n")
    for path in [*ACTIVE, *ARCHIVES]:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Historical archive; retained for provenance\n" if path in ARCHIVES else "# Current scientific references\n")
    if with_dois:
        for name in ACTIVE:
            (repository / name).write_text("DOI: https://doi.org/10.1234/test\n", encoding="utf-8")
    capture = _scope_data(git, repository, "baseline", None, ())
    _set_fixture_routing(
        template,
        {
            "catalog_id": "docs.citations",
            "disposition": "selected",
            "reason": "Audit active scientific references.",
            "applicability_evidence": ACTIVE,
            "review_surface": [*ACTIVE, *ARCHIVES],
            "owners": ["documentation"],
            "instruction_paths": ["AGENTS.md"],
        },
    )
    exclusions = [
        {
            "catalog_id": "docs.citations",
            "path": path,
            "reason": "Header designates historical content excluded by the citation policy.",
            "policy_source": "AGENTS.md",
        }
        for path in ARCHIVES
    ]
    if exclude_before:
        template["review_scope_exclusions"] = exclusions
    _complete_structural_fixture_routing(template, cast("list[str]", capture["captured_scope_paths"]))
    if citation_only_archives:
        _set_fixture_routing(
            template,
            {
                "catalog_id": "repo.tooling",
                "disposition": "selected",
                "reason": "Inspect the active repository validation policy.",
                "applicability_evidence": ["AGENTS.md"],
                "review_surface": ["AGENTS.md"],
                "owners": ["tooling"],
            },
        )
        for override in template["routing_overrides"]:
            if override["catalog_id"] != "docs.citations":
                override["review_surface"] = [path for path in override.get("review_surface", []) if path not in ARCHIVES]
    plan = plan_from_document(bootstrap_document(capture, template), catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    if citation_only_archives:
        assert [item.catalog_id for item in plan.routing_decisions if set(item.review_surface) & set(ARCHIVES)] == ["docs.citations"]
    lifecycle, dispatches, dispatch_path = _materialize(tmp_path, capture, plan)
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(capture))
    args = Namespace(dispatches=dispatch_path, current_capture=capture_path, journal=tmp_path / "execution.jsonl", output=tmp_path / "result.json")
    entry = next(item for item in dispatches["dispatches"] if "docs.citations" in item["dispatch"]["requirement_ids"])
    request = {
        **lifecycle,
        "artifact_store": str(tmp_path / "continued"),
        "node_id": entry["node_id"],
        "reason": "Finish applicable citation inspection without changing source.",
        "review_scope_exclusions": [{**item, "policy_source": str(repository / "AGENTS.md")} for item in exclusions],
    }
    return request, args, entry, dispatches, template


def _compile(entry: dict[str, Any], payload: dict[str, Any], lifecycle: dict[str, Any], args: Namespace) -> dict[str, Any]:
    """Publish and compile a partial result, record its journal outcome, and return the normalized evidence."""
    _publish(entry, payload)
    options = Namespace(
        dispatches=args.dispatches,
        journal=args.journal,
        node_id=entry["node_id"],
        before_capture=args.current_capture,
        after_capture=args.current_capture,
        payload=None,
        workspace_before=None,
        workspace_after=None,
        output=args.journal.parent / (entry["node_id"] + ".compiled.json"),
        status=None,
        limitation=None,
    )
    if payload["status"] == "blocked":
        # A generic CLI summary cannot replace the worker's per-path reasons.
        options.limitation = ["Partial inspection remains."]
        with pytest.raises(ValueError, match="canonical structured payload"):
            runtime._compile_node_from_files(lifecycle, options)
        options.limitation = None
    result = runtime._compile_node_from_files(lifecycle, options)
    if payload["status"] == "blocked":
        reasons = [item["reason"] for key in ("scope_limitations", "unresolved_uncertainties") for item in payload.get(key, [])]
        assert result["journal_event"]["reason"] == "; ".join(reasons)
    return json.loads(Path(entry["metadata_path"]).read_bytes())["normalized_record"]


def _partial(entry: dict[str, Any], *, finding: bool = False) -> dict[str, Any]:
    """Build a blocked audit reporting a citation finding on the first inspected path."""
    payload = _payload([ACTIVE[0]], dispatch=entry["dispatch"])
    payload.update(
        status="blocked",
        scope_limitations=[{"path": path, "reason": "Not yet substantively inspected."} for path in entry["dispatch"]["owned_paths"] if path != ACTIVE[0]],
    )
    planned = entry["dispatch"]["command_policy"]["planned_validation_units"][0]
    payload["validation_requirements"] = [
        {
            "requirement_id": planned["requirement_ids"][0],
            "planned_validation_digest": planned["planned_validation_digest"],
            "owner": "review-validator",
            "reason": "Required repository gate.",
            "expected_evidence": "Checks pass.",
        }
    ]
    if finding:
        payload["findings"] = [
            {
                "severity": "P2",
                "location": ACTIVE[0] + ":1",
                "summary": "Missing primary citation",
                "evidence": "The active claim has no primary reference.",
                "remediation": "Add its primary source.",
            }
        ]
    return payload


def test_archive_exclusions_apply_before_dispatch_and_active_omissions_still_reject(tmp_path: Path) -> None:
    request, args, entry, dispatches, _template = _fixture(tmp_path, exclude_before=True)
    assert entry["dispatch"]["owned_paths"] == ACTIVE
    assert entry["dispatch"]["review_scope_exclusions"] == request["review_scope_exclusions"]
    assert any(set(ARCHIVES) <= set(item["dispatch"]["owned_paths"]) for item in dispatches["dispatches"] if item != entry)
    with pytest.raises(ValueError, match="inspection of every owned path"):
        _publish(entry, _payload([ACTIVE[0]], dispatch=entry["dispatch"]))
    record = _compile(entry, _payload(ACTIVE, dispatch=entry["dispatch"]), request, args)
    assert record["status"] == "no-findings"
    assert record["files_inspected"] == ACTIVE


@pytest.mark.parametrize("partial", [False, True], ids=["replacement", "continuation"])
def test_restarted_audit_precedes_fresh_independent_review(tmp_path: Path, *, partial: bool) -> None:
    request, args, old, dispatches, _template = _fixture(tmp_path, barrier=True)
    payload = {**_partial(old, finding=True), "status": "completed"}
    _compile(old, payload, request, args)
    for item in dispatches["dispatches"]:
        if item["dispatch"]["mode"] == "audit" and item["node_id"] != old["node_id"]:
            _compile_repair_fixture_entry(item, request, args.journal)
    (independent,) = (item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    source = _compile_repair_fixture_entry(independent, request, args.journal)
    prior = {Path(path): Path(path).read_bytes() for path in source.values()}
    if partial:
        result = runtime.continue_partial_audit(request, args)
        mapping = result["audit_continuation"]["replacement_node_ids"]
    else:
        runtime.append_journal_event(args.journal, request, runtime.JournalEventRequest(old["node_id"], "invalidated", reason="Redo audit."))
        result = runtime.replace_invalidated_audit(request, args)
        mapping = result["audit_replacement"]["replacement_node_ids"]
    assert independent["node_id"] not in result["retained_node_ids"]
    lifecycle = result["lifecycle_input"]
    plan = runtime._graph_plan(lifecycle["plan"])
    journal = Path(result["journal_path"])
    updated = json.loads(Path(result["dispatches_path"]).read_bytes())
    entries = {entry["node_id"]: entry for entry in updated["dispatches"]}
    audit = entries[mapping[old["node_id"]]]
    fresh = entries[mapping[independent["node_id"]]]
    assert fresh["dispatch"]["fresh_context"]
    assert not fresh["dispatch"]["predecessor_evidence_ids"]
    observations = [item for ref in plan.delivery_history for item in runtime._read_delivery_history(ref)["observations"]]
    (previous,) = (item for item in observations if item["evidence_id"] == independent["dispatch"]["evidence_id"])
    assert previous["evidence_source"] == source
    assert previous["replacement_node_ids"] == [fresh["node_id"]]
    assert previous["disposition"] == "recheck"
    current = {**lifecycle, "current_source_state": lifecycle["source_state"]}

    def ready() -> list[str]:
        events, _, _ = runtime.read_execution_journal(journal, plan=plan, source_state=tuple(current["source_state"]))
        return cast("list[str]", runtime.next_ready_nodes(current, journal_events=events, dispatch_set=updated)["ready_node_ids"])

    pending = ready()
    assert audit["node_id"] in pending
    assert fresh["node_id"] not in pending
    if partial:
        successor = _payload(ACTIVE[1:], dispatch=audit["dispatch"])
        successor.update(status="completed", validation_requirements=payload["validation_requirements"])
        _compile(audit, successor, lifecycle, Namespace(dispatches=Path(result["dispatches_path"]), journal=journal, current_capture=args.current_capture))
    else:
        _compile_repair_fixture_entry(audit, lifecycle, journal)
    assert fresh["node_id"] in ready()
    _compile_repair_fixture_entry(fresh, lifecycle, journal)
    assert fresh["node_id"] not in ready()
    assert all(path.read_bytes() == content for path, content in prior.items())


@pytest.mark.parametrize("finding", [False, True])
@pytest.mark.parametrize("exclude_archives", [False, True])
def test_continuation_preserves_evidence_and_requires_remaining_inspection(tmp_path: Path, finding: bool, exclude_archives: bool) -> None:
    request, args, old, dispatches, _template = _fixture(tmp_path)
    if not exclude_archives:
        request["review_scope_exclusions"] = []
    payload = _partial(old, finding=finding)
    original = _compile(old, payload, request, args)
    validator = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "validation")
    _compile_repair_fixture_entry(validator, request, args.journal)
    history = {
        path: path.read_bytes()
        for path in (args.journal, args.dispatches, *(Path(old[key]) for key in ("artifact_path", "metadata_path", "worker_payload_path")))
    }
    result = runtime.continue_partial_audit(request, args)
    assert runtime.continue_partial_audit(request, args) == result
    lifecycle = result["lifecycle_input"]
    for field in ("review_lifecycle", "worker_budget", "recovery_finalization_reserve", "coalesced_validation_units"):
        assert lifecycle["plan"][field] == request["plan"][field]
    assert result["retained_node_ids"] == [validator["node_id"]]
    entries = json.loads(Path(result["dispatches_path"]).read_bytes())
    new_id = result["audit_continuation"]["replacement_node_ids"][old["node_id"]]
    new = next(item for item in entries["dispatches"] if item["node_id"] == new_id)
    assert next(item for item in entries["dispatches"] if item["node_id"] == validator["node_id"]) == validator
    assert set(new["dispatch"]["owned_paths"]) == set(ACTIVE if exclude_archives else [*ACTIVE, *ARCHIVES])
    context = new["dispatch"]["coverage_reuse"]
    assert runtime.reused_paths(context) == (ACTIVE[0],)
    assert context["original_findings"] == original["findings"]
    assert context["original_validation_requirements"] == original["validation_requirements"]
    remaining = [path for unit in context["units"] if unit["disposition"] == "recheck" for path in unit["owned_paths"]]
    successor = _payload(remaining, dispatch=new["dispatch"])
    successor["validation_requirements"] = payload["validation_requirements"]
    successor["status"] = "completed" if finding else "no-findings"
    contract = json.loads(Path(new["worker_payload_contract_path"]).read_bytes())
    for invalid in ([ACTIVE[0], *remaining], remaining[1:]):
        with pytest.raises(ValueError, match=r"recheck|every owned path|scope limitation"):
            runtime.review_worker_payload_write(contract, json.dumps({**successor, "files_inspected": invalid}).encode())
    with pytest.raises(ValueError, match="validation requirements"):
        runtime.review_worker_payload_write(contract, json.dumps({**successor, "validation_requirements": []}).encode())
    record = _compile(
        new,
        successor,
        lifecycle,
        Namespace(dispatches=Path(result["dispatches_path"]), journal=Path(result["journal_path"]), current_capture=args.current_capture),
    )
    assert record["status"] == ("completed" if finding else "no-findings")
    assert record["files_inspected"] == remaining
    assert len(record["findings"]) == int(finding)
    if finding:
        assert record["findings"][0]["source_findings"] == [{"evidence_id": original["evidence_id"], "finding_id": original["findings"][0]["finding_id"]}]
    assert all(path.read_bytes() == content for path, content in history.items())
    with pytest.raises(ValueError, match="superseded"):
        runtime.append_journal_event(args.journal, request, runtime.JournalEventRequest(old["node_id"], "in-flight"))


@pytest.mark.parametrize("damage", ["source", "overlap", "missing-reason", "wrong-policy", "uncertainty", "in-flight", "stopped"])
def test_continuation_rejects_unsafe_or_incomplete_inputs(tmp_path: Path, damage: str) -> None:
    request, args, old, dispatches, _template = _fixture(tmp_path)
    payload = _partial(old)
    if damage == "uncertainty":
        payload["unresolved_uncertainties"] = [{"kind": "semantic", "reason": "Active source semantics remain uncertain."}]
    _compile(old, payload, request, args)
    if damage == "source":
        capture = json.loads(args.current_capture.read_bytes())
        capture["captured_worktree_fingerprint"] = "changed"
        args.current_capture.write_text(json.dumps(capture))
    elif damage == "overlap":
        request["review_scope_exclusions"][0]["path"] = ACTIVE[0]
    elif damage == "missing-reason":
        request["review_scope_exclusions"][0]["reason"] = ""
    elif damage == "wrong-policy":
        request["review_scope_exclusions"][0]["policy_source"] = "unbound.md"
    elif damage == "in-flight":
        other = next(item for item in dispatches["dispatches"] if item != old and item["dispatch"]["mode"] == "audit")
        runtime.append_journal_event(args.journal, request, runtime.JournalEventRequest(other["node_id"], "in-flight"))
    elif damage == "stopped":
        runtime.review_control(
            {
                "plan": request["plan"],
                "source_state": request["source_state"],
                "artifact_store": str(tmp_path / "stop"),
                "action": "stop",
                "reason": "User stopped this run.",
            },
            args,
        )
    with pytest.raises(ValueError, match=r"unchanged|omitted paths|scope exclusions|bound skill|uncertainties|quiescent|stopped"):
        runtime.continue_partial_audit(request, args)
    assert not Path(request["artifact_store"]).exists()


@pytest.mark.parametrize("progress", [False, True])
def test_repeated_partial_continuation_requires_progress_and_preserves_findings(tmp_path: Path, progress: bool) -> None:
    request, args, old, _dispatches, _template = _fixture(tmp_path)
    exclusions = request.pop("review_scope_exclusions")
    initial = _partial(old, finding=True)
    _compile(old, initial, request, args)
    first = runtime.continue_partial_audit(request, args)
    lifecycle = first["lifecycle_input"]
    entries = json.loads(Path(first["dispatches_path"]).read_bytes())
    new_id = first["audit_continuation"]["replacement_node_ids"][old["node_id"]]
    new = next(item for item in entries["dispatches"] if item["node_id"] == new_id)
    next_args = Namespace(dispatches=Path(first["dispatches_path"]), journal=Path(first["journal_path"]), current_capture=args.current_capture)
    payload = _payload([ACTIVE[1]] if progress else [], dispatch=new["dispatch"])
    payload.update(
        status="blocked",
        validation_requirements=initial["validation_requirements"],
        scope_limitations=[{"path": path, "reason": "Inspection remains outstanding."} for path in (ARCHIVES if progress else [*ARCHIVES, ACTIVE[1]])],
    )
    _compile(new, payload, lifecycle, next_args)
    next_request = {**lifecycle, "node_id": new_id, "artifact_store": str(tmp_path / "second"), "reason": "Finish the remaining scope."}
    if not progress:
        with pytest.raises(ValueError, match="requires progress"):
            runtime.continue_partial_audit(next_request, next_args)
        return
    second = runtime.continue_partial_audit({**next_request, "review_scope_exclusions": exclusions}, next_args)
    final_id = second["audit_continuation"]["replacement_node_ids"][new_id]
    final_entry = next(item for item in json.loads(Path(second["dispatches_path"]).read_bytes())["dispatches"] if item["node_id"] == final_id)
    assert runtime.reused_paths(final_entry["dispatch"]["coverage_reuse"]) == tuple(ACTIVE)
    assert all(unit["disposition"] == "reused" for unit in final_entry["dispatch"]["coverage_reuse"]["units"])
    final_payload = _payload([], dispatch=final_entry["dispatch"])
    final_payload.update(status="completed", validation_requirements=initial["validation_requirements"])
    record = _compile(
        final_entry,
        final_payload,
        second["lifecycle_input"],
        Namespace(dispatches=Path(second["dispatches_path"]), journal=Path(second["journal_path"]), current_capture=args.current_capture),
    )
    assert record["files_inspected"] == []
    assert [finding["location"] for finding in record["findings"]] == [ACTIVE[0] + ":1"]
    assert len(second["lifecycle_input"]["plan"]["audit_continuations"]) == 2


def test_late_exclusions_reconcile_global_inventory_without_false_owned_coverage(tmp_path: Path) -> None:
    request, args, old, _dispatches, _template = _fixture(tmp_path, citation_only_archives=True)
    _compile(old, _partial(old), request, args)
    with pytest.raises(ValueError, match="captured_path_dispositions"):
        runtime.continue_partial_audit(request, args)
    request["captured_path_dispositions"] = [
        {
            "paths": ARCHIVES,
            "disposition": "archive",
            "reason": "Only historical citation artifacts; no remaining active maintenance contract.",
            "catalog_ids": [],
        }
    ]
    result = runtime.continue_partial_audit(request, args)
    inventory = result["lifecycle_input"]["plan"]["captured_path_inventory"]
    assert inventory["unassessed_captured_paths"] == []
    assert set(ARCHIVES) <= set(inventory["unassigned_captured_paths"])
    assert any(set(item["paths"]) == set(ARCHIVES) and item["disposition"] == "archive" for item in inventory["dispositions"])


@pytest.mark.parametrize("remove_archive", [False, True])
@pytest.mark.parametrize("template_exclusions", [False, True])
@pytest.mark.parametrize("changed_path", [ACTIVE[0], "state.rs"])
def test_mutation_after_partial_continuation_retains_applicable_exclusions(
    tmp_path: Path, *, remove_archive: bool, template_exclusions: bool, changed_path: str
) -> None:
    request, args, old, _dispatches, template = _fixture(tmp_path)
    payload = _partial(old)
    _compile(old, payload, request, args)
    continued = runtime.continue_partial_audit(request, args)
    lifecycle = continued["lifecycle_input"]
    entries = json.loads(Path(continued["dispatches_path"]).read_bytes())
    new = next(item for item in entries["dispatches"] if "docs.citations" in item["dispatch"]["requirement_ids"])
    successor = _payload([ACTIVE[1]], dispatch=new["dispatch"])
    successor["validation_requirements"] = payload["validation_requirements"]
    _compile(
        new,
        successor,
        lifecycle,
        Namespace(dispatches=Path(continued["dispatches_path"]), journal=Path(continued["journal_path"]), current_capture=args.current_capture),
    )
    previous_capture = json.loads(args.current_capture.read_bytes())
    repository = Path(previous_capture["repository_root"])
    (repository / changed_path).write_text("# Updated current scientific references\n" if changed_path in ACTIVE else "pub fn state() { assert!(true); }\n")
    if remove_archive:
        (repository / ARCHIVES[1]).unlink()
        for override in template["routing_overrides"]:
            override["review_surface"] = [path for path in override.get("review_surface", []) if path != ARCHIVES[1]]
    expected = [dict(item) for item in request["review_scope_exclusions"] if not remove_archive or item["path"] != ARCHIVES[1]]
    if template_exclusions:
        expected[0]["reason"] = "The current planning policy still excludes this historical citation archive."
        tooling = next(item for item in lifecycle["plan"]["routing_decisions"] if item["catalog_id"] == "repo.tooling")
        expected.append({**expected[0], "catalog_id": "repo.tooling", "policy_source": tooling["skill_path"]})
        template["review_scope_exclusions"] = [dict(expected[0]), dict(expected[-1])]
    original_template = json.dumps(template, sort_keys=True)
    original_plan = json.dumps(lifecycle["plan"], sort_keys=True)
    advanced = runtime.advance_after_mutation(
        {
            **lifecycle,
            "previous_capture": previous_capture,
            "new_capture": _scope_data("git", repository, "baseline", None, ()),
            "changed_paths": [changed_path, *([ARCHIVES[1]] if remove_archive else [])],
            "planning_template": template,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "repair_epoch": 1,
            "artifact_store": str(tmp_path / "after-continuation-repair"),
            "state_verification_command": "capture_scope.py --mode baseline",
            "journal_path": continued["journal_path"],
            "dispatches_path": continued["dispatches_path"],
        }
    )
    assert advanced["lifecycle_input"]["plan"]["review_scope_exclusions"] == expected
    if changed_path in ACTIVE:
        citations = next(item["dispatch"] for item in advanced["dispatch_set"]["dispatches"] if "docs.citations" in item["dispatch"]["requirement_ids"])
        assert citations["owned_paths"] == ACTIVE
        assert citations["review_scope_exclusions"] == [item for item in expected if item["catalog_id"] == "docs.citations"]
    else:
        assert new["dispatch"]["evidence_id"] in advanced["reused_evidence_ids"]
        reused = next(item for item in advanced["lifecycle_input"]["plan"]["reused_review_identities"] if item["requirement_id"] == "docs.citations")
        assert reused["planned_paths"] == ACTIVE
    tooling_dispatch = next(item["dispatch"] for item in advanced["dispatch_set"]["dispatches"] if "repo.tooling" in item["dispatch"]["requirement_ids"])
    assert (ARCHIVES[0] in tooling_dispatch["owned_paths"]) is not template_exclusions
    if remove_archive:
        assert all(ARCHIVES[1] not in item["dispatch"]["owned_paths"] for item in advanced["dispatch_set"]["dispatches"])
    assert advanced["lifecycle_input"]["plan"]["audit_continuations"] == lifecycle["plan"]["audit_continuations"]
    assert json.dumps(template, sort_keys=True) == original_template
    assert json.dumps(lifecycle["plan"], sort_keys=True) == original_plan


def test_continuation_retains_doi_snapshot_across_report_allocations(tmp_path: Path) -> None:
    request, args, old, _, _ = _fixture(tmp_path, with_dois=True)
    payload = _partial(old)
    requirement = {
        "requirement_id": "citation-metadata",
        "owner": "review-validator",
        "reason": "Check active reference",
        "working_directory": old["dispatch"]["repository_root"],
        "environment": "isolated Python",
        "expected_evidence": "DOI report",
        "dependency_policy": "stop-on-failure",
        "doi_check": {"markdown": ACTIVE[0]},
    }
    payload["validation_requirements"].append(requirement)
    original = _compile(old, payload, request, args)
    result = runtime.continue_partial_audit(request, args)
    entries = json.loads(Path(result["dispatches_path"]).read_bytes())
    new_id = result["audit_continuation"]["replacement_node_ids"][old["node_id"]]
    new = next(item for item in entries["dispatches"] if item["node_id"] == new_id)
    successor = _payload([ACTIVE[1]], dispatch=new["dispatch"])
    successor["validation_requirements"] = payload["validation_requirements"]
    contract = json.loads(Path(new["worker_payload_contract_path"]).read_bytes())
    for change in ({"doi_check": {"markdown": ACTIVE[1]}}, {"reason": "Changed purpose"}):
        altered = {**successor, "validation_requirements": [payload["validation_requirements"][0], {**requirement, **change}]}
        with pytest.raises(ValueError, match="partial audit must preserve"):
            runtime.review_worker_payload_write(contract, json.dumps(altered).encode())
    record = _compile(
        new,
        successor,
        result["lifecycle_input"],
        Namespace(dispatches=Path(result["dispatches_path"]), journal=Path(result["journal_path"]), current_capture=args.current_capture),
    )
    before, after = (runtime.DoiPlan.from_document(row["validation_requirements"][1]["doi_plan"]) for row in (original, record))
    assert before.snapshot == after.snapshot
    assert before.request.report != after.request.report
