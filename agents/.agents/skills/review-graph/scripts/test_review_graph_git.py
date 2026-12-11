"""Regression evidence for semantic Git dependencies across external staging."""

import json
import os
import re
import shlex
from pathlib import Path

import pytest
from capture_scope import _scope_data
from review_graph_commit import _unchanged_comparison
from review_graph_git import (
    branch_comparison,
    captured_branch_comparison,
    covers_captured_worktree,
    fixed_branch_comparison,
    git_dependency_blockers,
    matches_branch_sides,
    refresh_comparison_scope,
    require_complete_change_surface,
)
from review_graph_integrity import digest_json
from review_graph_receipts import stage_receipt
from review_graph_runtime import _load_evidence_source, _metadata_evidence_blockers, compile_review, main, resume_after_external_metadata
from review_graph_selection import CaptureSelection, branch_sides_command
from test_support_review_graph import _run_test_git
from test_support_review_graph_capture import _commit_all, _git, _init_repo
from test_support_review_graph_evidence import _accept, _discovery_payload, _publish_worker_bytes
from test_support_review_graph_handoffs import _staging_fixture


def test_documented_branch_discovery_preserves_index_and_exposes_staged_reversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repository"
    _init_repo(repo)
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    _git(repo, "config", "diff.autoRefreshIndex", "true")
    source, stable = repo / "source.txt", repo / "stable.txt"
    unstaged = repo / "unstaged.txt"
    source.write_text("base\n")
    stable.write_text("stable\n")
    unstaged.write_text("original\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    source.write_text("committed\n")
    _commit_all(repo)
    source.write_text("base\n")
    _git(repo, "add", source.name)
    unstaged.write_text("edited\n")
    (repo / "new.txt").touch()
    stat = stable.stat()
    os.utime(stable, ns=(stat.st_atime_ns, stat.st_mtime_ns - 2_000_000_000))
    index = repo / ".git/index"
    original = index.read_bytes()
    guide = Path(__file__).resolve().parents[2] / "repo-review/references/check-routing.md"
    examples = guide.read_text()

    def inspect(command: str) -> str:
        assert f"`{command}`" in examples
        args = shlex.split(command.replace("<merge-base>", base))
        result = _git(repo, *args[1:])
        assert index.read_bytes() == original, command
        return result

    assert inspect("git --no-pager diff --cached <merge-base>") == ""
    assert inspect("git --no-pager diff --cached --name-status HEAD") == "M\tsource.txt\n"
    assert "-committed\n+base\n" in inspect("git --no-pager diff --cached HEAD")
    assert inspect("git --no-pager -c diff.autoRefreshIndex=false diff --numstat <merge-base>") == "1\t1\tunstaged.txt\n"
    assert fixed_branch_comparison(f"git --no-pager -c diff.autoRefreshIndex=false diff {base}", base)
    assert "-original\n+edited\n" in inspect("git --no-pager -c diff.autoRefreshIndex=false diff <merge-base>")
    assert "-original\n+edited\n" in inspect("git --no-pager -c diff.autoRefreshIndex=false diff")
    assert inspect("git --no-pager --no-optional-locks status --short").splitlines() == ["M  source.txt", " M unstaged.txt", "?? new.txt"]
    assert inspect("git ls-files --others --exclude-standard") == "new.txt\n"


def test_branch_sides_predicate_handles_unverifiable_commands(tmp_path: Path) -> None:
    base, paths = "a" * 40, ("scope",)
    assert matches_branch_sides(branch_sides_command(base, paths, None), base, paths)
    assert not matches_branch_sides("helper --branch-sides '", base, paths)
    assert not matches_branch_sides(branch_sides_command("HEAD", paths, None), "HEAD", paths)
    manifest = tmp_path / "capture.json"
    target = branch_sides_command(base, paths, CaptureSelection(manifest, digest_json(list(paths))))
    assert not matches_branch_sides(target, base, paths)
    manifest.write_text(json.dumps({"requested_paths": list(paths)}))
    assert matches_branch_sides(target, base, paths)
    manifest.write_text(json.dumps({"requested_paths": ["other"]}))
    assert not matches_branch_sides(target, base, paths)


@pytest.mark.parametrize("restriction", [(), ("group", "other.txt")])
def test_retained_comparison_checks_only_changes_selected_by_literal_path(tmp_path: Path, restriction: tuple[str, ...]) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "group").mkdir()
    changed = ("group/a.txt", "group/b.txt", "other.txt")
    for path in changed:
        (repo / path).write_text("original\n")
    _commit_all(repo)
    for path in changed:
        (repo / path).write_text("changed\n")
    _git(repo, "add", ".")
    capture = _scope_data("git", repo, "staged", None, restriction)
    manifest = tmp_path / "selection.json"
    prefix = ["git", "--literal-pathspecs", "diff", "--cached", _git(repo, "rev-parse", "HEAD").strip()]
    for requested, selected in ((["group/a.txt"], changed[:1]), (["group"], changed[:2]), (["."], changed)):
        manifest.write_text(json.dumps({"requested_paths": requested}))
        target = CaptureSelection(manifest, digest_json(requested)).diff_command(prefix)
        require_complete_change_surface(target, capture, selected)
        with pytest.raises(ValueError, match=f"omits captured changes: {re.escape(selected[-1])}$"):
            require_complete_change_surface(target, capture, selected[:-1])


def test_repair_accepts_regenerated_target_after_first_unstaged_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    for name in ("first.txt", "second.txt"):
        (repo / name).write_text("original\n")
    _commit_all(repo)
    (repo / "first.txt").write_text("staged\n")
    _git(repo, "add", "first.txt")
    previous = _scope_data("git", repo, "branch", "HEAD", ())
    (repo / "second.txt").write_text("repair\n")
    current = _scope_data("git", repo, "branch", "HEAD", ())
    target = captured_branch_comparison(current)
    assert "--branch-sides" in target
    assert "--branch-sides" not in captured_branch_comparison(previous)
    assert refresh_comparison_scope(target, previous, current) == target
    for changed in ({"merge_base": "f" * 40}, {"requested_paths": ["first.txt"]}):
        incompatible = {**current, **changed}
        with pytest.raises(ValueError, match="original comparison base or retained path selection"):
            refresh_comparison_scope(captured_branch_comparison(incompatible), previous, incompatible)


@pytest.mark.parametrize("scope", ["restricted", "root"])
def test_repaired_comparison_selects_literal_files_in_git(tmp_path: Path, scope: str) -> None:
    repo = tmp_path / "repository"
    _init_repo(repo)
    directory = repo / "$schema;R&D's"
    directory.mkdir()
    initial = directory / "initial.py"
    added = directory / "new.py" if scope == "restricted" else repo / ":(unknown).py"
    outside = repo / "outside.py"
    for path in (initial, added, outside):
        path.write_bytes(b"original\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    requested = [directory.name] if scope == "restricted" else []
    initial.write_bytes(b"first edit\n")
    previous = _scope_data("git", repo, "branch", base, requested)
    prefix = ["git", "diff", "--name-only", "-z", base]
    target = branch_comparison(prefix, requested)
    added.write_bytes(b"repair\n")
    current = _scope_data("git", repo, "branch", base, requested)
    updated = refresh_comparison_scope(target, previous, current)
    # A later out-of-scope edit distinguishes the original root selector from an expanded inventory.
    outside.write_bytes(b"outside\n")
    expected = {path.relative_to(repo).as_posix() for path in (initial, added)}
    if scope == "root":
        expected.add(outside.name)
    assert set(_git(repo, *shlex.split(updated)[1:]).split("\0")[:-1]) == expected
    assert fixed_branch_comparison(updated, base)
    assert _unchanged_comparison(updated, base)


@pytest.mark.parametrize("operand", ["$schema", '"$schema"', "src/*", "a;other", "a && other", "a >other", "a\nother"])
def test_comparison_checks_reject_shell_syntax_in_original_command(operand: str) -> None:
    base = "a" * 40
    command = f"git --literal-pathspecs diff {base} -- {operand}"
    assert not fixed_branch_comparison(command, base)
    assert not _unchanged_comparison(command, base)
    assert not covers_captured_worktree(command, {"head": base, "requested_paths": [operand], "captured_scope_paths": [operand]})


@pytest.mark.parametrize("option", ["--cached", "--staged", "HEAD", "origin/main", "&& git log -1", "a" * 40])
def test_fixed_branch_base_does_not_hide_index_moving_ref_or_compound_dependencies(option: str) -> None:
    base = "a" * 40
    assert not fixed_branch_comparison(f"git diff {base} {option} -- tool.py", base)
    assert fixed_branch_comparison(f"git --no-pager diff {base} -- tool.py", base)


@pytest.mark.parametrize(("width", "fixed"), [(40, True), (41, False), (63, False), (64, True)])
def test_fixed_branch_base_requires_a_complete_git_object_id(width: int, fixed: bool) -> None:
    base = "a" * width
    assert fixed_branch_comparison(f"git diff {base} -- tool.py", base) is fixed


@pytest.mark.parametrize("comparison", ["HEAD -- .", "HEAD", "HEAD -- tool.py state.rs"])
def test_whole_worktree_comparison_recognizes_bound_source(comparison: str) -> None:
    capture = {"head": "a" * 40, "requested_paths": [], "captured_scope_paths": ["tool.py", "state.rs"]}
    assert covers_captured_worktree(f"git --no-pager diff {comparison}", capture)


@pytest.mark.parametrize("comparison", ["HEAD -- tool.py", "--cached HEAD -- .", "--staged HEAD -- .", "origin/main -- .", "HEAD -- . && git status", "b" * 40])
def test_other_comparisons_do_not_narrow_the_declared_review_boundary(comparison: str) -> None:
    capture = {"head": "a" * 40, "requested_paths": [], "captured_scope_paths": ["tool.py", "state.rs"]}
    assert not covers_captured_worktree(f"git diff {comparison}", capture)


@pytest.mark.parametrize(
    ("staging", "mode"), [*((staging, mode) for staging in ("all", "subset", "mixed") for mode in ("baseline", "worktree")), ("deletion", "branch")]
)
def test_source_discovery_preserves_accepted_bytes_and_explains_each_node(tmp_path: Path, staging: str, mode: str) -> None:
    git, repository, request, audit, entries = _staging_fixture(tmp_path, staging=staging, mode=mode, independent=True)
    source = _accept(request, audit, _discovery_payload(audit))
    originals = {key: Path(path).read_bytes() for key, path in source.items()}
    result = resume_after_external_metadata(request)
    assert audit["node_id"] in result["preserved_node_ids"]
    assert result["node_counts"]["preserved"] == 1
    assert result["node_counts"]["recheck"] == len(entries["dispatches"]) - 1
    decisions = {item["node_id"]: item for item in result["node_decisions"]}
    reconciliation = decisions[audit["node_id"]]["discovery_reconciliation"]
    assert reconciliation["commands"] == _discovery_payload(audit)["commands_executed"]
    assert reconciliation["head"] == request["previous_capture"]["head"] == request["new_capture"]["head"]
    assert reconciliation["before_worktree_fingerprint"] == reconciliation["after_worktree_fingerprint"]
    for entry in entries["dispatches"]:
        node_mode = entry["dispatch"].get("mode", "validation")
        if node_mode in {"validation", "synthesis", "independent-review"}:
            assert decisions[entry["node_id"]]["disposition"] == "recheck"
            expected_reason = "validation-unverified" if node_mode == "validation" else f"{node_mode}-policy"
            assert decisions[entry["node_id"]]["reasons"][0]["reason_code"] == expected_reason
    for key, path in source.items():
        assert Path(path).read_bytes() == originals[key]
    record = _load_evidence_source(source, require_normalized=True).to_document()
    assert record is not None
    assert not _metadata_evidence_blockers(result["lifecycle_input"], [record])
    capture = request["new_capture"]
    assert _scope_data(git, repository, capture["capture_mode"], capture["base_ref"], ())["index_fingerprint"] == capture["index_fingerprint"]
    output = tmp_path / "result.json"
    output.write_text(json.dumps(result))
    receipt = stage_receipt("resume-after-external-metadata", output, result)
    assert receipt["node_counts"] == result["node_counts"]
    assert receipt["recheck_reason_counts"] == result["recheck_reason_counts"]


@pytest.mark.parametrize("timing", ["before", "across", "after", "unstaged"])
def test_inflight_discovery_compiles_through_real_cli(tmp_path: Path, timing: str) -> None:
    git, repository, request, audit, _entries = _staging_fixture(tmp_path)
    payload = _discovery_payload(audit, "git --no-pager diff --cached --stat")
    _publish_worker_bytes(audit, json.dumps(payload).encode())
    result = resume_after_external_metadata(request)
    assert result["node_counts"]["in_flight_pending_verification"] == 1
    before_capture = request["previous_capture"]
    if timing == "unstaged":
        before_capture = request["new_capture"]
        _run_test_git(git, "-C", str(repository), "restore", "--staged", "tool.py")
        result = resume_after_external_metadata(
            {
                **result["lifecycle_input"],
                "dispatches_path": result["dispatches_path"],
                "journal_path": result["journal_path"],
                "previous_capture": before_capture,
                "new_capture": _scope_data(git, repository, "baseline", None, ()),
                "artifact_store": str(tmp_path / "unstaged-again"),
            }
        )
        assert result["current_source_state"] == request["source_state"]
    before = tmp_path / "before.json"
    before.write_text(json.dumps(before_capture))
    assert (
        main(
            [
                "compile-node",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--node-id",
                audit["node_id"],
                "--before-capture",
                result["capture_path"] if timing == "after" else str(before),
                "--after-capture",
                str(before) if timing == "before" else result["capture_path"],
                "--output",
                str(tmp_path / "compiled.json"),
            ]
        )
        == 0
    )
    metadata = json.loads(Path(audit["metadata_path"]).read_text())
    assert metadata["normalized_record"]["git_dependencies"] == payload["git_dependencies"]
    assert metadata["evidence"]["git_mutated"] is False
    fingerprints = metadata["evidence"]["fingerprints"]
    expected_before = [before_capture[key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")]
    assert fingerprints["before"] == (result["current_source_state"] if timing == "after" else expected_before)
    assert not _metadata_evidence_blockers(result["lifecycle_input"], [metadata["normalized_record"]])


@pytest.mark.parametrize("kind", ["index", "head", "history", "unclassified"])
def test_semantic_dependencies_recheck_with_exact_reasons_and_current_state_acceptance(tmp_path: Path, kind: str) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    command = "git --no-pager diff --cached --stat"
    payload = _discovery_payload(audit, command)
    if kind == "unclassified":
        payload.pop("git_dependencies")
    else:
        payload["git_dependencies"][0].update(kind=kind, reason="The judgment depends on this Git metadata.")
    source = _accept(request, audit, payload)
    result = resume_after_external_metadata(request)
    assert audit["node_id"] in result["recheck_node_ids"]
    decision = next(item for item in result["node_decisions"] if item["node_id"] == audit["node_id"])
    assert decision["reasons"][0].get("command", command) == command
    record = _load_evidence_source(source, require_normalized=True).to_document()
    assert record is not None
    assert _metadata_evidence_blockers(result["lifecycle_input"], [record])
    dispatch = {
        **audit["dispatch"],
        "external_metadata_transitions": result["lifecycle_input"]["external_metadata_transitions"],
        "before_state": request["source_state"],
        "after_state": result["current_source_state"],
    }
    with pytest.raises(ValueError, match="current metadata state"):
        compile_review({"dispatch": dispatch, "payload": payload})
    dispatch["before_state"] = result["current_source_state"]
    _content, metadata = compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["normalized_record"]["observed_source_state"] == result["current_source_state"]


def test_external_read_cannot_be_preserved_without_captured_identity(tmp_path: Path) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    dependency = tmp_path / "dependency.toml"
    dependency.write_text('version = "1"\n')
    payload = _discovery_payload(audit)
    payload["nearby_contract_owners"].append(str(dependency))
    _accept(request, audit, payload)
    result = resume_after_external_metadata(request)
    decision = next(item for item in result["node_decisions"] if item["node_id"] == audit["node_id"])
    assert decision["disposition"] == "recheck"
    assert decision["reasons"][0]["path"] == str(dependency)
    assert decision["reasons"][0]["reason_code"] == "unproven-source-read"


@pytest.mark.parametrize("change", ["content", "head", "history"])
def test_discovery_cannot_hide_content_or_commit_changes(tmp_path: Path, change: str) -> None:
    git, repository, request, audit, _entries = _staging_fixture(tmp_path)
    _accept(request, audit, _discovery_payload(audit))
    if change == "content":
        (repository / "tool.py").write_text("value = 3\n")
    elif change == "head":
        _run_test_git(git, "-C", str(repository), "commit", "-m", "changed HEAD")
    else:
        _run_test_git(git, "-C", str(repository), "commit", "--amend", "-m", "rewritten history")
    request["new_capture"] = _scope_data(git, repository, "baseline", None, ())
    with pytest.raises(ValueError, match="only the index"):
        resume_after_external_metadata(request)
    assert not Path(request["artifact_store"]).exists()


@pytest.mark.parametrize(
    "command",
    [
        "git log -1",
        "git diff --no-index a b",
        "git -C elsewhere diff",
        "git diff HEAD~1",
        "git diff --ext-diff",
        "git diff --output=result",
        "git diff && git status",
        "git diff | head",
        "git diff $(git rev-parse HEAD)",
    ],
)
def test_source_discovery_does_not_exempt_unknown_commands(tmp_path: Path, command: str) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    with pytest.raises(ValueError, match="plain local git diff"):
        _accept(request, audit, _discovery_payload(audit, command))


def test_declarations_bind_to_ledger_and_do_not_override_other_commands(tmp_path: Path) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    payload = _discovery_payload(audit)
    payload["commands_executed"].append("git status --porcelain")
    assert git_dependency_blockers(payload)[0]["command"] == "git status --porcelain"
    payload["git_dependencies"][0]["command"] = "git diff --stat"
    with pytest.raises(ValueError, match="match commands_executed"):
        _accept(request, audit, payload)


def test_dependency_metadata_tampering_is_rejected(tmp_path: Path) -> None:
    _git, _repository, request, audit, _entries = _staging_fixture(tmp_path)
    source = _accept(request, audit, _discovery_payload(audit))
    metadata_path = Path(source["metadata_path"])
    metadata = json.loads(metadata_path.read_text())
    metadata["normalized_record"]["git_dependencies"][0]["kind"] = "index"
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="normalized record does not match"):
        resume_after_external_metadata(request)


def test_one_index_audit_does_not_invalidate_other_audits_across_two_staging_events(tmp_path: Path) -> None:
    git, repository, request, _audit, entries = _staging_fixture(tmp_path)
    audits = [entry for entry in entries["dispatches"] if entry["dispatch"].get("mode") == "audit"]
    assert len(audits) > 1
    sensitive = audits[0]["node_id"]
    for entry in audits:
        payload = _discovery_payload(entry)
        if entry["node_id"] == sensitive:
            payload["git_dependencies"] = [{"kind": "index", "reason": "Reviewing staged inclusion independently of the source findings."}]
            payload["commands_executed"] = []
        _accept(request, entry, payload)
    first = resume_after_external_metadata(request)
    assert first["node_counts"]["preserved"] == len(audits) - 1
    assert sensitive in first["recheck_node_ids"]
    assert first["recheck_reason_counts"]["semantic-git-dependency"] == 1
    _run_test_git(git, "-C", str(repository), "add", "state.rs")
    second = resume_after_external_metadata(
        {
            **first["lifecycle_input"],
            "dispatches_path": first["dispatches_path"],
            "journal_path": first["journal_path"],
            "previous_capture": request["new_capture"],
            "new_capture": _scope_data(git, repository, "baseline", None, ()),
            "artifact_store": str(tmp_path / "resumed-again"),
        }
    )
    assert second["preserved_node_ids"] == first["preserved_node_ids"]
    assert len(second["lifecycle_input"]["external_metadata_transitions"]) == 2
