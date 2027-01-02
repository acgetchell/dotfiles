"""Prompt budgets and semantic routing guards collected before graph execution."""

import json
import re
import shlex
from dataclasses import asdict, replace
from io import BytesIO
from pathlib import Path
from string import Template

import pytest
from capture_scope import _contains_python_fence
from markdown_it import MarkdownIt
from review_graph_bootstrap import bootstrap_document
from review_graph_citations import DoiPlan, DoiRequest, ParsedBibliography
from review_graph_integrity import digest_json
from review_graph_plan import (
    EVIDENCE_SCHEMA_VERSION,
    NATIVE_EVIDENCE_BLOCK_OPEN,
    ValidationArtifact,
    classify_repository_paths,
    expand_compact_routing,
    load_routing_catalog,
    plan_from_document,
    validate_routing_ledger,
    validation_command_identity_digest,
    validation_environment_digest,
)
from review_graph_runtime import build_routing_projection_document
from review_graph_starter import prepare_release
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    VALIDATOR_CONTRACT,
    VALIDATOR_SKILL,
    _assessed_fixture_candidates,
    _sparse_plan,
    _sparse_plan_document,
)
from test_support_review_graph_capture import _capture, _commit_all, _git, _init_repo

pytestmark = pytest.mark.review_contract

ORDINARY_PROMPT_WORD_BUDGET = 2400

VALIDATOR_PROMPT_WORD_BUDGET = 850

ALL_SURFACE_PROMPT_WORD_BUDGET = 4200

TRACE_PRIORITIZED_RUST_LEAF_BUDGETS = {
    "rust-api-design": 1400,
    "rust-api-docs": 950,
    "rust-cargo-hygiene": 900,
    "rust-error-variants": 1400,
    "rust-invariant-performance": 1350,
    "rust-prelude-exports": 950,
    "rust-production-review": 950,
    "rust-scientific-correctness": 1500,
    "rust-test-quality": 950,
}

TRACE_PRIORITIZED_DOCUMENTATION_SKILL_BUDGETS = {
    "academic-authorship-boundary": 700,
    "cpp-api-docs": 950,
    "docs-review-orchestrator": 400,
    "repository-docs-review": 800,
    "scientific-citation-audit": 500,
    "scientific-crate-docs-review": 750,
    "scientific-software-docs-review": 900,
}

TRACE_PRIORITIZED_PYTHON_SKILL_BUDGETS = {
    "jupyter-notebook-review": 900,
    "python-api-design": 1100,
    "python-build-portability": 1050,
    "python-cli-review": 800,
    "python-error-handling": 750,
    "python-parse-dont-validate": 850,
    "python-production-review": 1100,
    "python-review-orchestrator": 400,
    "python-scientific-review": 750,
    "python-support-scripts": 800,
    "python-test-quality": 800,
}

TRACE_PRIORITIZED_SHARED_SKILL_BUDGETS = {"project-tooling-review": 850}

ALL_SURFACE_PATHS = (
    "api/Orders.cs",
    "web/Orders.tsx",
    "web/parse.js",
    "benches/report.rs",
    "src/lib.cpp",
    "include/lib.hpp",
    "src/lib.rs",
    "src/main.py",
    "docs/README.md",
    "justfile",
    "pyproject.toml",
    "Cargo.toml",
    "CMakeLists.txt",
)

ALL_ROUTER_IDS = ("review-graph", "cpp-review-orchestrator", "rust-review-orchestrator", "python-review-orchestrator", "docs-review-orchestrator")


def _word_count(paths: tuple[Path, ...]) -> int:
    """Count whitespace-delimited words across the UTF-8 documents in the instruction budget."""
    return sum(len(path.read_text(encoding="utf-8").split()) for path in paths)


def test_python_production_handoffs_match_the_invoking_coordinator() -> None:
    skill = (SKILL_ROOT / "python-production-review/SKILL.md").read_text(encoding="utf-8")
    before_graph, graph = skill.split("#### Review graph synthesis node")
    direct = before_graph.split("#### Direct Python coordinator")[1]
    workflow = (SKILL_ROOT / "python-review-orchestrator/references/standalone-workflow.md").read_text(encoding="utf-8")
    for handoff in (direct, workflow):
        assert "per-specialist review trace" in " ".join(handoff.split())
        assert "shared validation ledger" in handoff
    assert "SynthesisBundle" not in before_graph
    assert "SynthesisBundle" in graph.split("### Standalone Mode")[0]


def test_rename_and_deletion_triage_inspects_the_reviewed_tree_after_head_moves(tmp_path: Path) -> None:
    """dotfiles#327 documented a binary that had moved to a benchmark in the reviewed commit."""
    for workflow in ("local-validation", "pr-through-merge"):
        gate = (SKILL_ROOT / workflow / "SKILL.md").read_text(encoding="utf-8")
        assert "../review-graph/references/pr-feedback.md#findings-on-renamed-or-deleted-paths" in gate
    triage = (SKILL_ROOT / "review-graph/references/pr-feedback.md").read_text(encoding="utf-8")
    rule = triage.split("## Findings on renamed or deleted paths\n", 1)[1].split("\n## ", 1)[0]

    repo = tmp_path / "fixture"
    _init_repo(repo)
    _git(repo, "config", "diff.renames", "false")
    old, new = "src/main.rs", "benches/control.rs"
    (repo / old).parent.mkdir()
    (repo / new).parent.mkdir()
    (repo / old).write_text("fn main() {}\n", encoding="utf-8")
    removed = repo / "src/removed.rs"
    removed.write_text("// deleted\n", encoding="utf-8")
    (repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / old).rename(repo / new)
    removed.unlink()
    _commit_all(repo)
    reviewed = _git(repo, "rev-parse", "HEAD").strip()
    (repo / new).rename(repo / old)
    removed.write_text("// restored later\n", encoding="utf-8")
    _commit_all(repo)

    def inspect(command: str, **paths: str) -> str:
        example = next(span for span in rule.split("`") if span.startswith(f"git {command} "))
        args = (Template(arg).substitute(base=base, reviewed=reviewed, **paths) for arg in shlex.split(example)[2:])
        return _git(repo, command, *args)

    assert set(inspect("diff").splitlines()) == {f"R100\t{old}\t{new}", "D\tsrc/removed.rs"}
    assert inspect("ls-tree", reviewed_path=old) == ""
    assert inspect("ls-tree", reviewed_path="src/removed.rs") == ""
    assert [line.split("\t")[-1] for line in inspect("ls-tree", reviewed_path=new).splitlines()] == [new]
    assert inspect("ls-tree", reviewed_path=f":(literal){new}") == ""


def test_local_validation_repeats_on_final_content_without_publishing() -> None:
    policy = (SKILL_ROOT.parent / "AGENTS.md").read_text(encoding="utf-8")
    local = " ".join((SKILL_ROOT / "local-validation/SKILL.md").read_text(encoding="utf-8").split())
    for name in ("local-validation", "pr-through-merge"):
        assert f"[`${name}`](skills/{name}/SKILL.md)" in policy
    assert "Do not stage, commit, push, open a PR or change merge settings" in local
    checks, repeat = local.split("## Complete all three local gates", 1)[1].split("## Fix and repeat", 1)
    assert checks.index("`just review`") < checks.index("`just security`") < checks.index("`just ci`")
    assert "just review-uncommitted` only when it covers the entire requested change" in checks
    assert "repeat all three gates" in repeat
    assert "same content" in repeat
    assert "## Preserve paid-review consent" in repeat
    assert "Stop on `action_required` or `awaiting_confirmation`" in repeat
    assert "../../AGENTS.md#coderabbit-paid-review-consent" in repeat
    assert "## Report the result" in repeat
    assert "**blocked**" in repeat


def test_pr_delivery_returns_to_local_validation_after_hosted_or_queue_fixes() -> None:
    delivery = " ".join((SKILL_ROOT / "pr-through-merge/SKILL.md").read_text(encoding="utf-8").split())
    publish, rest = delivery.split("## Validate and publish each batch", 1)[1].split("## Manage requested auto-merge", 1)
    assert publish.index("Before every initial or corrective push") < publish.index("../local-validation/SKILL.md") < publish.index("Push the validated batch")
    assert "same base tip, scope and content" in publish
    assert "requires fresh validation" in publish
    assert "refresh all hosted results and threads" in publish
    hosted, completion = rest.split("## Reconcile each hosted head", 1)[1].split("## Follow the PR through merge", 1)
    assert "Wait for all CI and security reports and in-progress reviews" in hosted
    assert "../codecov-test-gaps/SKILL.md" in hosted
    assert "current head SHA, including when its status is green or informational" in hosted
    assert "partial branches" in hosted
    for correction in (hosted, completion):
        assert "(#validate-and-publish-each-batch)" in correction


def test_hosted_review_gate_requires_head_evidence_after_a_capacity_skip() -> None:
    """In dotfiles#328 a green status skipped review. In dotfiles#44 a completed review left an earlier changes request open."""
    gate = (SKILL_ROOT / "pr-through-merge/SKILL.md").read_text(encoding="utf-8")
    hosted = gate.split("## Reconcile each hosted head\n", 1)[1].split("\n## ", 1)[0]
    evidence, skipped = " ".join(hosted.split()).split("`Review rate limited`", 1)
    for requirement in (
        "/commits/{head}/status",
        "`state`",
        "`description`",
        "`user.login`",
        "`commit_id == head`",
        "review outcome",
        "`reviewDecision`",
        "unresolved",
    ):
        assert requirement in evidence
    assert "`success`" in evidence
    assert "Hold merge and queue submission" in skipped
    assert skipped.index("@coderabbitai rate limit") < skipped.index("@coderabbitai review")
    assert "../local-validation/SKILL.md#preserve-paid-review-consent" in skipped


def test_ready_pr_defaults_to_auto_merge_and_draft_stops_after_publication() -> None:
    shared = " ".join((SKILL_ROOT.parent / "AGENTS.md").read_text(encoding="utf-8").split())
    delivery = " ".join((SKILL_ROOT / "pr-through-merge/SKILL.md").read_text(encoding="utf-8").split())
    assert "ready PR, enable auto-merge by default" in shared
    assert "For a draft PR, keep it in draft" in shared
    scope, policy = delivery.split("## Manage requested auto-merge", 1)
    assert "Default to auto-merge for a ready PR" in scope
    assert "Preserve an existing draft" in scope
    assert scope.index("../local-validation/SKILL.md") < scope.index("`gh pr create --draft`") < scope.index("verify `isDraft` is true")
    assert "For a draft or open-only request" in scope
    assert "then stop" in scope
    assert policy.index("`isDraft`") < policy.index("`enablePullRequestAutoMerge`")


def test_requested_auto_merge_tracks_protected_heads_and_respects_cancellation() -> None:
    """dotfiles#411 arose when a blocking review and pending builds delayed the auto-merge request itself."""
    gate = (SKILL_ROOT / "pr-through-merge/SKILL.md").read_text(encoding="utf-8")
    policy, hosted = gate.split("## Manage requested auto-merge", 1)[1].split("## Reconcile each hosted head", 1)
    header, separator, *rows = (line.split("|") for line in policy.splitlines() if line.startswith("|"))
    assert header[1].strip() == "Situation"
    assert separator[1].strip() == "---"
    decisions = {row[1].strip(): row[2].strip() for row in rows}
    assert decisions["Draft"] == decisions["Open only"] == "Leave unchanged"
    assert decisions["Auto-merge excluded"] == "Do not enable"
    assert list(decisions)[:3] == ["Draft", "Open only", "Auto-merge excluded"]
    assert decisions["Required checks pending or a blocking `CHANGES_REQUESTED` review"] == "Enable now"
    assert decisions["Already active, including after a corrective push"] == "Preserve"
    assert decisions["Confirmed automatic reset or resolved safety hold"] == "Re-enable"
    assert decisions["Manual cancellation or unclear cause"] == "Stop"
    assert decisions["Unprotected base or unknown rules"] == "Hold"
    closure = "A closure path remains or is unverified for an issue that must stay open"
    assert decisions[closure] == "Hold"
    assert list(decisions).index(closure) < list(decisions.values()).index("Preserve")
    # A corrective push can leave checks pending even after the maintainer cancelled.
    actions = list(decisions.values())
    assert actions.index("Stop") < actions.index("Re-enable") < actions.index("Enable now")
    assert actions.index("Hold") < actions.index("Preserve") < actions.index("Enable now")
    assert policy.index("`headRefOid`") < policy.index("`enablePullRequestAutoMerge`") < policy.rindex("`autoMergeRequest`")
    assert "`baseRefName`" in policy
    assert "`expectedHeadOid`" in policy
    assert "`AutoMergeDisabledEvent`" in policy
    assert "mandatory conditions GitHub cannot enforce" in " ".join(policy.split())
    assert "disable any armed auto-merge" not in " ".join(hosted.split())


def test_auto_merge_keeps_direct_merge_and_queue_safeguards_separate() -> None:
    gate = " ".join((SKILL_ROOT / "pr-through-merge/SKILL.md").read_text(encoding="utf-8").split())
    assert "does not authorize a direct merge" in gate
    assert "wait for the checks and use a SHA-conditional merge" not in gate
    completion = gate.split("## Follow the PR through merge", 1)[1]
    assert "`--match-head-commit`" in completion
    assert "`enqueuePullRequest`" in completion
    assert "`expectedHeadOid`" in completion
    assert "merge-group checks" in completion
    assert "`MERGED`" in completion
    assert "`headRefOid`" in completion
    assert "`mergeCommit.oid`" in completion
    assert "git merge-base --is-ancestor" in completion


@pytest.mark.parametrize(
    ("path", "router"),
    [
        ("src/lib.rs", "rust-review-orchestrator"),
        ("include/api.hpp", "cpp-review-orchestrator"),
        ("src/app.py", "python-review-orchestrator"),
        ("README.md", "docs-review-orchestrator"),
    ],
)
def test_path_matches_require_semantic_assessment_before_planning(path: str, router: str) -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    with pytest.raises(ValueError, match="semantic applicability decisions required"):
        expand_compact_routing(catalog, consulted_routers=["review-graph", router], captured_paths=[path], overrides=[])


@pytest.mark.parametrize(
    ("path", "router", "missing_catalog_id"),
    [
        ("examples/const_det_4x4.rs", "rust-review-orchestrator", "rust.errors"),
        ("benches/common/exact.rs", "rust-review-orchestrator", "rust.simplification"),
        ("tests/proptest_interval.rs", "rust-review-orchestrator", "rust.scientific"),
        ("crates/core/benches/common/exact.rs", "rust-review-orchestrator", "rust.iter-control"),
        ("crates/core/Cargo.toml", "rust-review-orchestrator", "rust.debuggability"),
        ("src/app.py", "python-review-orchestrator", "python.parse"),
        ("pkg/_ordering.py", "python-review-orchestrator", "python.runtime"),
        ("scripts/worker.py", "python-review-orchestrator", "python.errors"),
        # Preserve the original script paths as classifier inputs, independent of this checkout.
        ("agents/.agents/skills/rust-review-orchestrator/scripts/review_fixture.py", "python-review-orchestrator", "python.support-scripts"),
        ("agents/.agents/skills/python-build-portability/scripts/test_windows_boundaries.py", "python-review-orchestrator", "python.build"),
        ("packages/core/tests/fixtures/data/generate.py", "python-review-orchestrator", "python.tests"),
        ("src/api.pyi", "python-review-orchestrator", "python.api-design"),
        ("scripts/check.py", "python-review-orchestrator", "python.style"),
        ("src/api.pyi", "python-review-orchestrator", "python.style"),
        ("README.md", "docs-review-orchestrator", "docs.repository"),
    ],
)
def test_partial_assessment_reports_the_remaining_candidate(path: str, router: str, missing_catalog_id: str) -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    routers = ["review-graph", router]
    assessments = _assessed_fixture_candidates([path], routers, {})
    assert any(entry["catalog_id"] == missing_catalog_id for entry in assessments)
    partial_assessments = [entry for entry in assessments if entry["catalog_id"] != missing_catalog_id]
    assert partial_assessments

    with pytest.raises(ValueError, match="semantic applicability decisions required") as error:
        expand_compact_routing(catalog, consulted_routers=routers, captured_paths=[path], overrides=partial_assessments)

    assert str(error.value) == f"semantic applicability decisions required for path-matched candidates: {missing_catalog_id}"


@pytest.mark.parametrize(
    ("example", "literal"),
    [
        ("> - ~~~Python\n>   print(42)\n>   ~~~\n", "````text\n```python\n```\n````\n"),
        ("1.  Example\n\n    ```python\n    print(42)\n    ```\n", "Prose.\n\n    ```python\n    print(42)\n    ```\n"),
        ("<!--\n~~~text\n-->\n\n~~~python\nprint(42)\n~~~\n", "<!--\n~~~python\nprint(42)\n~~~\n-->\n"),
        ("```sh\n \t\n  uv run python - <<'PY'\nprint(42)\nPY\n```\n", "```sh\n \t\ncat <<'PY'\nprint(42)\nPY\n```\n"),
        ("```sh\ncd pkg && uv run python - <<'PY'\nprint(42)\nPY\n```\n", "```sh\ncd pkg && cat <<'PY'\nprint(42)\nPY\n```\n"),
        ("```sh\nuv run --locked python <<'PY'\nprint(42)\nPY\n```\n", "```sh\npython script.py <<'PY'\nprint(42)\nPY\n```\n"),
        ("```bash\ncd pkg && python3<<END\nprint(42)\nEND\n```\n", "```bash\npython3-tool <<END\nprint(42)\nEND\n```\n"),
        ("```sh\npython - <<-'PY'\n\tprint(42)\n\tPY\n```\n", "```sh\npython - <<-'PY'\n\tprint(42)\n PY\n```\n"),
        ("```sh\npython - <<-END\nprint(42)\nEND\n```\n", "```sh\npython - <<END\nprint(42)\n\tEND\n```\n"),
    ],
)
def test_markdown_distinguishes_python_examples_from_literal_fences(example: str, literal: str) -> None:
    assert _contains_python_fence(BytesIO(example.encode()))
    assert not _contains_python_fence(BytesIO(literal.encode()))


@pytest.mark.parametrize("path", [".cargo/config.toml", ".cargo/config", "config.toml"])
def test_cargo_configuration_only_discovery(tmp_path: Path, path: str) -> None:
    """Classify the captured config before asking for any specialist decisions."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_bytes(b"[build]\njobs = 2\n")
    _commit_all(repo)
    capture = _capture(repo, "baseline")
    assert capture["captured_scope_paths"] == [path]
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    choices, discovery = prepare_release(capture, artifacts)
    signals = classify_repository_paths([path])
    routers = choices["consulted_routers"]
    matches = {entry["catalog_id"]: entry["matched_paths"] for entry in discovery["routing_projection"]["entries"]}
    if path == "config.toml":
        assert "rust" not in signals
        assert "rust-review-orchestrator" not in routers
        assert "rust.build" not in matches
        return
    assert "rust" in signals
    assert "rust-review-orchestrator" in routers
    assert matches["repo.rust"] == matches["rust.build"] == [path]


@pytest.mark.parametrize("path", [".cargo/config.toml", ".cargo/config"])
def test_compact_routing_requires_cargo_build_assessment(path: str) -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    routers = ["review-graph", "rust-review-orchestrator"]
    overrides = _assessed_fixture_candidates([path], routers, {})
    build = next(entry for entry in overrides if entry["catalog_id"] == "rust.build")
    others = [entry for entry in overrides if entry != build]
    with pytest.raises(ValueError, match=r"semantic applicability decisions required.*rust\.build"):
        expand_compact_routing(catalog, consulted_routers=routers, captured_paths=[path], overrides=others)
    with pytest.raises(ValueError, match="reason must be a nonblank string"):
        expand_compact_routing(catalog, consulted_routers=routers, captured_paths=[path], overrides=[*others, {**build, "reason": " "}])
    decisions = expand_compact_routing(catalog, consulted_routers=routers, captured_paths=[path], overrides=overrides)
    decision = next(entry for entry in decisions if entry.catalog_id == "rust.build")
    assert decision.disposition == "not-applicable"
    assert decision.reason == build["reason"]


def test_markdown_only_capture_routes_fenced_python_to_style_review(tmp_path: Path) -> None:
    """Staged examples select style review while literal fence text in the worktree does not."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    guide = repo / "guide.md"
    guide.write_text("Prose.\n")
    _commit_all(repo)
    guide.write_text("```sh\nuv run python - <<'PY'\nprint(42)\nPY\n```\n")
    _git(repo, "add", "guide.md")
    guide.write_text("```sh\ncat <<'PY'\nuv run python - <<'END'\nprint(42)\nEND\nPY\n```\n")
    template = _sparse_plan_document()
    template.update(
        consulted_routers=["review-graph"],
        routing_overrides=[],
        concrete_change_target=True,
        change_target="git diff --cached -- guide.md",
        scope_mode="staged-only",
    )
    template["validation_requirements"][0]["working_directories"] = [str(repo)]
    for mode, selected in (("staged", True), ("worktree", False)):
        capture = _capture(repo, mode)
        document = bootstrap_document(capture, template)
        projection = build_routing_projection_document(document)
        assert ("python-review-orchestrator" in projection["consulted_routers"]) == selected
        if selected:
            assert next(entry for entry in projection["entries"] if entry["catalog_id"] == "python.style")["matched_paths"] == ["guide.md"]
            plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=repo)
            assert plan.dispatch_allowed, plan.blockers
            style = next(node for node in plan.actual_worker_nodes if node.skill_id == "python-style-hygiene")
            assert style.coverage == ("guide.md",)


@pytest.mark.parametrize("mode", ["staged", "baseline"])
def test_planner_rejects_missing_or_substituted_python_examples(tmp_path: Path, mode: str) -> None:
    """Only the Markdown paths with Python examples in the selected Git capture may affect routing."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "notes.md").write_text("Original notes.\n")
    _commit_all(repo)
    (repo / "guide.md").write_text("~~~python\nprint(42)\n~~~\n")
    (repo / "notes.md").write_text("Updated notes.\n")
    _git(repo, "add", ".")
    capture = _capture(repo, mode)
    assert capture["captured_python_example_paths"] == ["guide.md"]
    template = _sparse_plan_document()
    template.update(consulted_routers=["review-graph"], routing_overrides=[], concrete_change_target=mode == "staged")
    if mode == "staged":
        template.update(change_target="git diff --cached -- .", scope_mode="staged-only")
    document = bootstrap_document(capture, template)
    del document["captured_python_example_paths"]
    for override in ({}, {"captured_python_example_paths": []}, {"captured_python_example_paths": ["notes.md"]}):
        with pytest.raises(ValueError, match="captured source manifest does not match independent recapture: captured_python_example_paths"):
            plan_from_document(document | override, repository_root=repo)
    with pytest.raises(ValueError, match="captured source manifest does not match independent recapture: captured_scope_paths"):
        plan_from_document(document | {"captured_paths": [], "captured_path_line_bounds": {}}, repository_root=repo)


def test_markdown_example_preserves_explicit_style_assessment_for_python_source() -> None:
    paths = ["guide.md", "tool.py"]
    routers = ["review-graph", "python-review-orchestrator"]
    assessments = _assessed_fixture_candidates(paths, routers, {})
    with pytest.raises(ValueError, match=r"required for path-matched candidates: python\.style$"):
        expand_compact_routing(
            load_routing_catalog(ROUTING_CATALOG),
            consulted_routers=routers,
            captured_paths=paths,
            python_example_paths=["guide.md"],
            overrides=[item for item in assessments if item["catalog_id"] != "python.style"],
        )


@pytest.fixture(scope="module")
def comparison_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Capture the same two-file change in each comparison mode."""
    repo = tmp_path_factory.mktemp("comparison") / "repo"
    _init_repo(repo)
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("original\n")
    _commit_all(repo)
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("changed\n")
    _git(repo, "add", ".")
    return repo


@pytest.mark.parametrize("mode", ["branch", "staged", "worktree"])
def test_generated_comparison_requires_the_entire_independent_surface(comparison_repo: Path, mode: str, subtests: pytest.Subtests) -> None:
    capture = _capture(comparison_repo, mode, *(("--base", "HEAD") if mode == "branch" else ()))
    for quoted in (False, True):
        with subtests.test(quoted=quoted):
            _assert_independent_surface(comparison_repo, capture, quoted=quoted)


def _assert_independent_surface(repo: Path, capture: dict[str, object], *, quoted: bool) -> None:
    decision = {"catalog_id": "repo.independent", "disposition": "selected", "reason": "Inspect both captured changes.", "review_surface": ["a.txt"]}
    decision.update(owners=["repository"], applicability_evidence=["Both text files have changed."])
    template = {**_sparse_plan_document(), "consulted_routers": ["review-graph"], "routing_overrides": [decision]}
    template.pop("change_target", None)
    template["concrete_change_target"] = True
    document = bootstrap_document(capture, template)
    if quoted:
        executable, arguments = document["change_target"].split(" ", 1)
        document["change_target"] = f"'{executable}'  {arguments}"
    with pytest.raises(ValueError, match=r"independent review surface omits captured changes: b\.txt"):
        plan_from_document(document, repository_root=repo)
    decision["review_surface"] = ["b.txt", "a.txt"]
    template["change_target"] = document["change_target"]
    document = bootstrap_document(capture, template)
    document["additional_nodes"] = [
        {
            "node_id": "focused-review",
            "skill_id": "repository-independent-review",
            "skill_path": "$SKILLS_ROOT/repository-independent-review/SKILL.md",
            "mode": "independent-review",
            "priority": "correctness-invariants",
            "coverage": ["a.txt"],
            "change_target": "git diff --cached HEAD -- a.txt",
        }
    ]
    complete = plan_from_document(document, repository_root=repo)
    (independent,) = (node for node in complete.actual_worker_nodes if node.mode == "independent-review" and node.node_id != "focused-review")
    focused = next(node for node in complete.actual_worker_nodes if node.node_id == "focused-review")
    assert set(independent.coverage) == {"a.txt", "b.txt"}
    assert focused.coverage == ("a.txt",)
    assert focused.change_target == "git diff --cached HEAD -- a.txt"


def test_sparse_routing_expands_to_exhaustive_catalog_records() -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    decisions = expand_compact_routing(
        catalog,
        consulted_routers=("review-graph", "rust-review-orchestrator"),
        captured_paths=("src/lib.rs",),
        overrides=_assessed_fixture_candidates(
            ["src/lib.rs"],
            ["review-graph", "rust-review-orchestrator"],
            {"rust.errors": "Only typed error propagation changed; no shared state or scheduling contract"},
        ),
        change_target="git diff origin/main...HEAD",
    )

    assessment = validate_routing_ledger(catalog, decisions, consulted_routers=("review-graph", "rust-review-orchestrator"))
    by_id = {decision.catalog_id: decision for decision in decisions}
    assert assessment.feasible
    assert len(decisions) == sum(entry.router_id in {"review-graph", "rust-review-orchestrator"} for entry in catalog)
    assert by_id["repo.rust"].disposition == "selected"
    assert by_id["rust.errors"].skill_id == "rust-error-variants"
    assert by_id["rust.errors"].disposition == "selected"
    assert by_id["rust.concurrency"].disposition == "not-applicable"
    assert {item.catalog_id for item in decisions if item.disposition == "selected"} == {
        "repo.rust",
        "repo.independent",
        "repo.synthesis",
        "rust.errors",
        "rust.synthesis",
    }
    assert by_id["rust.concurrency"].review_surface == ("src/lib.rs",)
    assert by_id["rust.synthesis"].disposition == "selected"


def test_sparse_routing_rejects_catalog_owned_identity_fields() -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    with pytest.raises(ValueError, match="catalog-owned fields"):
        expand_compact_routing(
            catalog,
            consulted_routers=("review-graph", "rust-review-orchestrator"),
            captured_paths=("src/lib.rs",),
            overrides=(
                {
                    "applicability_evidence": ["typed errors changed"],
                    "catalog_id": "rust.errors",
                    "disposition": "selected",
                    "reason": "typed errors changed",
                    "review_surface": ["src/lib.rs"],
                    "skill_id": "substituted-skill",
                },
            ),
        )


@pytest.mark.parametrize("mode", ["baseline", "branch"])
def test_python_support_script_candidates(mode: str) -> None:
    helpers = [
        "scripts/worker.py",
        "tools/check.py",
        "tooling/check.py",
        "tooling/helpers/check.py",
        "agents/.agents/skills/rust-review-orchestrator/scripts/instruction_receipt.py",
        "packages/core/tools/check.py",
        "packages/core/tooling/helpers/check.py",
    ]
    script_tests = [
        "agents/.agents/skills/example/scripts/test_windows.py",
        "packages/core/scripts/integration/release_test.py",
        "packages/core/tools/test_check.py",
        "packages/core/tooling/helpers/check_test.py",
    ]
    fixtures = ["tests/fixtures/generate.py", "packages/core/tests/fixtures/data/generate.py"]
    sources = ["src/calc.py", "packages/core/src/scripts_api.py"]
    tests = ["packages/core/test/check.py", "packages/core/tests/test_api.py"]
    adjacent = "packages/core/examples/test_demo.py"
    projection = build_routing_projection_document(
        {
            "capture_mode": mode,
            "scope_mode": mode,
            "captured_paths": [*helpers, *script_tests, *fixtures, *sources, *tests, adjacent],
            "consulted_routers": ["review-graph", "python-review-orchestrator"],
        }
    )
    matches = {entry["catalog_id"]: set(entry["matched_paths"]) for entry in projection["entries"]}
    assert matches["python.support-scripts"] == {*helpers, *script_tests, *fixtures}
    assert matches["python.cli"] == {*helpers, *script_tests, *sources, *tests, adjacent}
    assert matches["python.build"] == {*helpers, *script_tests, *fixtures, *sources, *tests}
    assert matches["python.tests"] == {*script_tests, *fixtures, *tests}


def test_nested_python_project_routes_metadata_and_stubs_like_the_root() -> None:
    configs = ["pyproject.toml", "packages/core/pyproject.toml"]
    inputs = [*configs, "uv.lock", "packages/core/uv.lock", "packages/core/src/api.pyi"]
    projection = build_routing_projection_document({"captured_paths": inputs, "consulted_routers": ["review-graph", "python-review-orchestrator"]})
    matches = {entry["catalog_id"]: set(entry["matched_paths"]) for entry in projection["entries"]}
    assert matches["repo.python"] == matches["python.build"] == set(inputs)
    assert matches["python.cli"] == set(configs)
    assert matches["python.tests"] == set(configs)


def test_routing_projection_is_complete_compact_and_hashed() -> None:
    captured_path = "src/lib.rs"
    projection = build_routing_projection_document(
        {"captured_paths": [captured_path], "consulted_routers": ["review-graph", "rust-review-orchestrator"]},
        catalog_path=ROUTING_CATALOG,
        skill_roots=(SKILL_ROOT,),
    )

    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    expected_ids = {entry.catalog_id for entry in catalog if entry.router_id in {"review-graph", "rust-review-orchestrator"}}
    projected = {entry["catalog_id"]: entry for entry in projection["entries"]}
    assert set(projected) == expected_ids
    assert projected["rust.errors"]["matched_paths"] == [captured_path]
    assert projected["rust.concurrency"]["matched_paths"] == [captured_path]
    assert projection["projection_digest"].startswith("sha256:")


@pytest.mark.parametrize("mode", ["baseline", "branch"])
def test_rust_specialists_project_their_own_candidates(mode: str) -> None:
    source, test, bench, example = "src/lib.rs", "tests/proptest_interval.rs", "benches/common/exact.rs", "examples/const_det_4x4.rs"
    paths = [source, test, bench, example]
    projection = build_routing_projection_document(
        {"capture_mode": mode, "scope_mode": mode, "captured_paths": paths, "consulted_routers": ["review-graph", "rust-review-orchestrator"]}
    )
    assert projection["unmatched_captured_paths"] == []
    matches = {entry["catalog_id"]: set(entry["matched_paths"]) for entry in projection["entries"]}
    assert matches["rust.errors"] == {source, bench, example}
    for specialist in ("rust.debuggability", "rust.iter-control", "rust.simplification", "rust.scientific", "rust.style"):
        assert matches[specialist] == set(paths), specialist


@pytest.mark.parametrize("mode", ["baseline", "branch"])
def test_workspace_member_has_the_same_rust_candidates_as_the_root(mode: str) -> None:
    paths = ["src/sample.rs", "src/bin/cli.rs", "Cargo.toml", "tests/sample.rs", "examples/use.rs", "benches/profile.rs", "fuzz/fuzz_targets/input.rs"]
    prefix = "crates/core/"
    projection = build_routing_projection_document(
        {
            "capture_mode": mode,
            "scope_mode": mode,
            "captured_paths": [*paths, *(prefix + path for path in paths)],
            "consulted_routers": ["review-graph", "rust-review-orchestrator", "docs-review-orchestrator"],
        }
    )
    matches = {row["catalog_id"]: set(row["matched_paths"]) for row in projection["entries"]}
    for name, matched in matches.items():
        if name.startswith("rust.") or name == "docs.rust-api":
            assert matched.intersection(paths) == {path.removeprefix(prefix) for path in matched if path.startswith(prefix)}, name
    assert prefix + "src/sample.rs" in matches["rust.invariants"]
    assert prefix + "tests/sample.rs" in matches["rust.tests"]


def test_runtime_audit_precedes_evidence_only_python_synthesis(tmp_path: Path) -> None:
    paths = ["pkg/_ordering.py"]
    routers = ["review-graph", "python-review-orchestrator"]
    selected = {"python.runtime": "Verify stable ordering on equal keys", "python.style": "Inspect the embedded Python boundary"}
    document = _sparse_plan_document()
    document.update(captured_paths=paths, consulted_routers=routers, routing_overrides=_assessed_fixture_candidates(paths, routers, selected))
    plan = plan_from_document(document, repository_root=tmp_path)
    assert plan.dispatch_allowed, plan.blockers
    runtime = next(node for node in plan.actual_worker_nodes if "python.runtime" in node.requirement_ids)
    synthesis = next(node for node in plan.actual_worker_nodes if node.mode == "synthesis" and node.skill_id == "python-production-review")
    assert runtime.mode == "audit"
    assert set(runtime.coverage) == set(paths)
    assert runtime.node_id in synthesis.predecessors


def test_diagnostic_controls_reach_rust_synthesis_independently_of_error_changes(tmp_path: Path) -> None:
    paths = ["crates/core/src/repair.rs", "crates/core/tests/capture.rs"]
    routers = ["review-graph", "rust-review-orchestrator"]
    decisions = _assessed_fixture_candidates(paths, routers, {"rust.debuggability": "Scope repair events to the caller's subscriber"})
    document = _sparse_plan_document()
    document.update(captured_paths=paths, consulted_routers=routers, routing_overrides=decisions)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=tmp_path)

    assert plan.dispatch_allowed, plan.blockers
    assert "rust.errors" not in plan.selected_review_requirements
    reviewer = next(node for node in plan.actual_worker_nodes if node.skill_id == "rust-debuggability")
    synthesis = next(node for node in plan.actual_worker_nodes if node.skill_id == "rust-production-review")
    assert set(reviewer.coverage) == set(paths)
    assert reviewer.node_id in synthesis.predecessors


def test_skill_review_incident_requires_documentation_and_pytest_decisions() -> None:
    docs = [
        "agents/.agents/skills/local-validation/SKILL.md",
        "agents/.agents/skills/pr-through-merge/SKILL.md",
        "agents/.agents/skills/project-tooling-review/references/github-actions.md",
        "agents/.agents/skills/review-graph/references/pr-feedback.md",
    ]
    test = "tests/skills/review-graph/test_review_graph_contracts.py"
    routers = ["review-graph", "docs-review-orchestrator", "python-review-orchestrator"]
    paths = [*docs, test]
    projection = build_routing_projection_document(
        {"captured_paths": paths, "consulted_routers": routers}, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,)
    )
    matched = {entry["catalog_id"]: entry["matched_paths"] for entry in projection["entries"]}
    assert matched["repo.documentation"] == matched["docs.repository"] == docs
    assert {signal.split(": ", 1)[0] for signal in projection["classifier_signals"]["documentation"]} == set(docs)
    assert matched["python.tests"] == [test]
    assert projection["unmatched_captured_paths"] == []
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    with pytest.raises(ValueError, match="semantic applicability decisions required") as missing:
        expand_compact_routing(catalog, consulted_routers=routers, captured_paths=paths, overrides=[])
    assert all(owner in str(missing.value) for owner in ("docs.repository", "python.tests"))


def test_compact_tooling_scope_retains_literal_classifier_paths() -> None:
    paths = ["<example>/skills/demo/SKILL.md", "skills/demo/references/a: b.md"]
    routers = ["review-graph", "docs-review-orchestrator"]
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    decisions = expand_compact_routing(catalog, captured_paths=paths, consulted_routers=routers, overrides=_assessed_fixture_candidates(paths, routers, {}))
    assert set(next(decision.review_surface for decision in decisions if decision.catalog_id == "repo.tooling")) == set(paths)


def test_routing_regression_fixtures_enforce_selected_and_excluded_ownership() -> None:
    fixture = Path(__file__).with_name("fixtures") / "routing_regressions.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))["cases"]

    for case in cases:
        projection = build_routing_projection_document(
            {"captured_paths": case["paths"], "consulted_routers": case["consulted_routers"]}, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,)
        )
        projected = {entry["catalog_id"]: entry for entry in projection["entries"]}
        for catalog_id, expected_matches in case["expected_matches"].items():
            assert projected[catalog_id]["matched_paths"] == expected_matches, case["id"]
        catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
        decisions = expand_compact_routing(
            catalog,
            consulted_routers=case["consulted_routers"],
            captured_paths=case["paths"],
            overrides=_assessed_fixture_candidates(case["paths"], case["consulted_routers"], {}),
        )
        decisions_by_id = {decision.catalog_id: decision for decision in decisions}
        # Projection fixtures deliberately consult extra routers to test exclusions.
        assert set(decisions_by_id) == {entry.catalog_id for entry in catalog if entry.router_id in case["consulted_routers"]}
        for catalog_id, expected_matches in case["expected_matches"].items():
            decision = decisions_by_id[catalog_id]
            assert decision.review_surface == tuple(expected_matches), case["id"]
            assert decision.disposition == ("selected" if catalog_id == "repo.tooling" and expected_matches else "not-applicable"), case["id"]


@pytest.mark.parametrize(
    ("paths", "router"),
    [
        (["justfile", "README.md"], "docs-review-orchestrator"),
        (["justfile", "CMakePresets.json"], "cpp-review-orchestrator"),
        (["tooling/examples.toml", "README.md"], "docs-review-orchestrator"),
    ],
)
@pytest.mark.parametrize("explicit_scope", [False, True])
def test_tooling_scope_combines_classifier_and_projection_unless_overridden(paths: list[str], router: str, explicit_scope: bool) -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    reason = "Targeted tooling scope; shared contracts have their own selected specialist"
    overrides = (
        [{"catalog_id": "repo.tooling", "disposition": "selected", "reason": reason, "applicability_evidence": [reason], "review_surface": paths[:1]}]
        if explicit_scope
        else []
    )
    routers = ["review-graph", router]
    overrides.extend(_assessed_fixture_candidates(paths, routers, {}))
    decisions = expand_compact_routing(catalog, consulted_routers=routers, captured_paths=paths, overrides=overrides)
    tooling = next(decision for decision in decisions if decision.catalog_id == "repo.tooling")
    expected = paths[:1] if explicit_scope else paths
    assert tooling.disposition == "selected"
    assert set(tooling.review_surface) == set(expected)
    assert len(tooling.review_surface) == len(expected)
    assert validate_routing_ledger(catalog, decisions, consulted_routers=routers).feasible


@pytest.mark.parametrize(
    ("catalog_id", "path", "reason"),
    [
        ("python.cli", "tests/fixtures/generate_ess.py", "Fixture utility exposes substantial argument validation and a versioned JSON output contract"),
        (
            "docs.scientific-software",
            "benches/diagnostic_backends/Cargo.lock",
            "Changed numerical backend dependency is evidence for a documented precision claim",
        ),
    ],
)
def test_projection_exclusions_preserve_semantic_overrides(catalog_id: str, path: str, reason: str) -> None:
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    language_router = "python-review-orchestrator" if path.endswith(".py") else "rust-review-orchestrator"
    routers = ["review-graph", language_router, "docs-review-orchestrator"]
    decisions = expand_compact_routing(
        catalog,
        consulted_routers=routers,
        captured_paths=[path, "README.md"],
        overrides=[
            *[item for item in _assessed_fixture_candidates([path, "README.md"], routers, {}) if item["catalog_id"] != catalog_id],
            {"catalog_id": catalog_id, "disposition": "selected", "reason": reason, "applicability_evidence": [reason], "review_surface": [path]},
        ],
    )
    decision = next(item for item in decisions if item.catalog_id == catalog_id)
    assert decision.disposition == "selected"
    assert decision.review_surface == (path,)
    assert validate_routing_ledger(catalog, decisions, consulted_routers=routers).feasible


@pytest.mark.parametrize("operation", ["commands", "doi_plan"])
def test_documented_validation_inputs_reproduce_planner_digests(tmp_path: Path, operation: str) -> None:
    """Apply the published field selections to complete dispatches without executing either operation."""
    repository = tmp_path / "consumer"
    repository.mkdir()
    unit = _sparse_plan(repository=repository).coalesced_validation_units[0]
    if operation == "doi_plan":
        source = repository / "REFERENCES.md"
        source.write_text("DOI: 10.1234/example\n", encoding="utf-8")
        report = tmp_path / "proof" / "résultats.json"
        report.parent.mkdir()
        request = DoiRequest(str(source), None, str(report))
        unit = replace(
            unit,
            commands=(),
            canonical_recipe=None,
            doi_plan=DoiPlan.build(request, ParsedBibliography.read(request.inputs)),
            isolation_root=str(report.parent),
            allowed_artifacts=(ValidationArtifact(str(report), "report", "outside-repository", "isolated-output-directory"),),
        )
    contract = VALIDATOR_CONTRACT.with_name("result-contract.md").read_text(encoding="utf-8")
    (fields,) = (json.loads(token.content) for token in MarkdownIt().parse(contract) if token.type == "fence" and token.info == "json")
    dispatch = asdict(unit)
    assert digest_json({key: dispatch[key] for key in fields[operation]}) == validation_command_identity_digest(unit)
    assert digest_json({key: dispatch[key] for key in fields["environment"]}) == validation_environment_digest(unit)


def test_published_evidence_examples_match_the_verifier_version() -> None:
    references = SKILL_ROOT / "review-graph" / "references"
    evidence_contract = (references / "evidence-contract.md").read_text(encoding="utf-8")
    for contract in (
        evidence_contract,
        (references / "node-contract.md").read_text(encoding="utf-8"),
        (SKILL_ROOT / "review-validator/references/result-contract.md").read_text(encoding="utf-8"),
    ):
        versions = re.findall(r"^(?:- )?(?:Evidence schema version|(?:evidence_)?schema_version): (\d+)$", contract, re.MULTILINE)
        assert set(versions) == {str(EVIDENCE_SCHEMA_VERSION)}
    blocks = re.findall(r"^(<!-- review-graph-evidence-v\d+\n)([^\n]+)\n-->$", evidence_contract, re.MULTILINE)
    assert {json.loads(body)["result_type"] for _, body in blocks} == {"<review-node-result|independent-review-result>", "validation-result"}
    for marker, body in blocks:
        assert marker == NATIVE_EVIDENCE_BLOCK_OPEN
        assert json.loads(body)["schema_version"] == EVIDENCE_SCHEMA_VERSION


def test_ordinary_validator_and_all_surface_prompt_budgets() -> None:
    review_prompt = (
        SKILL_ROOT / "repo-review" / "SKILL.md",
        SKILL_ROOT / "review-graph" / "SKILL.md",
        SKILL_ROOT / "review-graph" / "references" / "runtime-contract.md",
    )
    validator_prompt = (VALIDATOR_SKILL, VALIDATOR_CONTRACT)
    projection = build_routing_projection_document(
        {"captured_paths": list(ALL_SURFACE_PATHS), "consulted_routers": list(ALL_ROUTER_IDS)}, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,)
    )
    catalog = load_routing_catalog(ROUTING_CATALOG, skill_roots=(SKILL_ROOT,))
    ordinary_words = _word_count(review_prompt)
    validator_words = _word_count(validator_prompt)
    projection_words = len(json.dumps(projection, indent=2, sort_keys=True).split())
    all_surface_words = ordinary_words + projection_words

    assert len(projection["entries"]) == len(catalog)
    assert set(projection["classifier_signals"]) == {"cpp", "documentation", "python", "rust", "tooling", "csharp", "javascript", "typescript", "benchmark"}
    assert ordinary_words <= ORDINARY_PROMPT_WORD_BUDGET, f"ordinary coordinator prompt proxy is {ordinary_words} words"
    assert validator_words <= VALIDATOR_PROMPT_WORD_BUDGET, f"validator prompt proxy is {validator_words} words"
    assert all_surface_words <= ALL_SURFACE_PROMPT_WORD_BUDGET, f"all-surface prompt proxy is {all_surface_words} words"


@pytest.mark.parametrize(
    "budgets",
    [
        pytest.param(TRACE_PRIORITIZED_RUST_LEAF_BUDGETS, id="rust"),
        pytest.param(TRACE_PRIORITIZED_DOCUMENTATION_SKILL_BUDGETS, id="documentation"),
        pytest.param(TRACE_PRIORITIZED_PYTHON_SKILL_BUDGETS, id="python"),
        pytest.param(TRACE_PRIORITIZED_SHARED_SKILL_BUDGETS, id="shared"),
    ],
)
def test_trace_prioritized_prompt_budgets(budgets: dict[str, int]) -> None:
    for skill_id, budget in budgets.items():
        entrypoint = SKILL_ROOT / skill_id / "SKILL.md"
        words = _word_count((entrypoint,))

        assert words <= budget, f"{skill_id} graph/orchestrator entrypoint is {words} words"


def test_dry_has_one_owner_for_direct_and_routed_reviews(tmp_path: Path) -> None:
    """The installed instructions and skill links must resolve to the guide delivered by the planner."""
    guide = SKILL_ROOT / "review-graph/references/dry.md"
    paths = ["src/catalog.py", "scripts/export.py", "src/report.cpp", "src/report.rs", "tests/contract.rs", "README.md", "justfile"]
    selected = {
        "cpp.functional": "Compare report pipelines",
        "python.simplification": "Compare the export script with the catalog selector",
        "rust.simplification": "Compare reports with the test calculation",
        "docs.repository": "Check documented command defaults",
    }
    repository = tmp_path / "consumer"
    _init_repo(repository)
    for path in paths:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    _commit_all(repository)
    document = _sparse_plan_document()
    routers = list(ALL_ROUTER_IDS)
    document.update(consulted_routers=routers, routing_overrides=_assessed_fixture_candidates(paths, routers, selected))
    document["validation_requirements"][0]["working_directories"] = [str(repository)]
    plan = plan_from_document(bootstrap_document(_capture(repository, "baseline"), document), repository_root=repository)
    assert plan.dispatch_allowed, plan.blockers
    owners = {requirement: node for node in plan.actual_worker_nodes for requirement in node.requirement_ids}
    direct = ("csharp-service-boundaries", "javascript-parse-dont-validate", "typescript-async-ui")
    instructions = [SKILL_ROOT.parent / "AGENTS.md", *(SKILL_ROOT / skill / "SKILL.md" for skill in direct)]
    for requirement in (*selected, "repo.tooling"):
        node = owners[requirement]
        assert str(guide) in node.static_references
        instructions.append(Path(node.skill_path))
    parser = MarkdownIt()
    for source in instructions:
        links = (
            token.attrGet("href") for block in parser.parse(source.read_text(encoding="utf-8")) for token in block.children or () if token.type == "link_open"
        )
        assert any(isinstance(link, str) and link.endswith("/dry.md") and (source.parent / link).samefile(guide) for link in links), source


def test_standalone_production_runs_the_embedded_python_check() -> None:
    production = SKILL_ROOT / "python-production-review"
    security = (production / "SKILL.md").read_text().split("### Security And Privacy")[1].split("### ")[0]
    assert "Standalone" in security
    assert "scripts/embedded_python.py" in security
    assert (production / "scripts/embedded_python.py").is_file()
    assert "missing evidence" in security
    assert "blocked" in security


@pytest.mark.parametrize("path", ["src/controller.py", "tests/fixtures/conftest.py"])
def test_source_reader_owns_embedded_python_even_for_fixture_only_review(tmp_path: Path, path: str) -> None:
    routers = ["review-graph", "python-review-orchestrator"]
    rule = SKILL_ROOT / "python-production-review/references/embedded-python.md"
    check = SKILL_ROOT / "python-production-review/scripts/embedded_python.py"
    routing = (SKILL_ROOT / "python-review-orchestrator/references/check-routing.md").read_text()
    row = next(line for line in routing.splitlines() if line.startswith("| `python-style-hygiene`"))
    assert "embedded-python.md" in row
    assert "fixture-only" in row
    for owner in ("python-style-hygiene", "python-support-scripts", "python-test-quality"):
        assert "python-production-review/references/embedded-python.md" in (SKILL_ROOT / owner / "SKILL.md").read_text()
    document = _sparse_plan_document()
    decisions = _assessed_fixture_candidates([path], routers, {"python.style": "Check for embedded Python across this source surface"})
    document.update(captured_paths=[path], consulted_routers=routers, routing_overrides=decisions)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=tmp_path)
    assert plan.dispatch_allowed, plan.blockers
    reader = next(node for node in plan.actual_worker_nodes if node.skill_id == "python-style-hygiene")
    synthesis = next(node for node in plan.actual_worker_nodes if node.skill_id == "python-production-review")
    assert reader.coverage == (path,)
    assert reader.node_id in synthesis.predecessors
    assert {str(rule), str(check)} <= set(reader.static_references)
    assert "scripts/embedded_python.py" in rule.read_text()


def test_standalone_rust_production_owns_embedded_rust_check() -> None:
    production = SKILL_ROOT / "rust-production-review"
    trust = (production / "SKILL.md").read_text().split("### 2. Reconcile unsafe and trust boundaries")[1].split("### ")[0]
    assert "Standalone" in trust
    assert "scripts/embedded_rust.py" in trust
    assert "references/embedded-rust.md" in trust
    assert "missing evidence" in trust
    assert "blocked" in trust
    assert (production / "scripts/embedded_rust.py").is_file()


@pytest.mark.parametrize("path", ["src/controller.rs", "build.rs", "tools/fixtures/input.rs"])
def test_source_reader_owns_embedded_rust_even_for_fixture_only_review(tmp_path: Path, path: str) -> None:
    routers = ["review-graph", "rust-review-orchestrator"]
    document = _sparse_plan_document()
    decisions = _assessed_fixture_candidates([path], routers, {"rust.style": "Check embedded Rust across the scoped source"})
    document.update(captured_paths=[path], consulted_routers=routers, routing_overrides=decisions)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=tmp_path)
    assert plan.dispatch_allowed, plan.blockers
    reader = next(node for node in plan.actual_worker_nodes if node.skill_id == "rust-style-hygiene")
    synthesis = next(node for node in plan.actual_worker_nodes if node.skill_id == "rust-production-review")
    assert reader.coverage == (path,)
    assert reader.node_id in synthesis.predecessors
    rule = SKILL_ROOT / "rust-production-review/references/embedded-rust.md"
    check = SKILL_ROOT / "rust-production-review/scripts/embedded_rust.py"
    assert {str(rule), str(check)} <= set(reader.static_references)
    assert "scripts/embedded_rust.py" in rule.read_text()
    routing = (SKILL_ROOT / "rust-review-orchestrator/references/check-routing.md").read_text()
    row = next(line for line in routing.splitlines() if "| `rust-style-hygiene` |" in line)
    assert "embedded-rust.md" in row
    assert "fixture-only" in row
    for owner in ("rust-style-hygiene", "rust-build-portability", "rust-test-quality", "python-support-scripts"):
        assert "rust-production-review/references/embedded-rust.md" in (SKILL_ROOT / owner / "SKILL.md").read_text()


def test_python_only_rust_fixture_reaches_the_same_source_reader(tmp_path: Path) -> None:
    path = "scripts/test_generate.py"
    routers = ["review-graph", "python-review-orchestrator", "rust-review-orchestrator"]
    reason = "The Python fixture writes a Rust module and invokes Cargo"
    overrides = _assessed_fixture_candidates([path], routers, {"python.style": reason})
    for catalog_id in ("repo.rust", "rust.style"):
        overrides.append({"catalog_id": catalog_id, "disposition": "selected", "reason": reason, "applicability_evidence": [reason], "review_surface": [path]})
    document = _sparse_plan_document()
    document.update(captured_paths=[path], consulted_routers=routers, routing_overrides=overrides)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=tmp_path)
    assert plan.dispatch_allowed, plan.blockers
    reader = next(node for node in plan.actual_worker_nodes if node.skill_id == "rust-style-hygiene")
    assert reader.coverage == (path,)
    assert str(SKILL_ROOT / "rust-production-review/scripts/embedded_rust.py") in reader.static_references
    assert "rust-production-review/references/embedded-rust.md" in (SKILL_ROOT / "python-style-hygiene/SKILL.md").read_text()
