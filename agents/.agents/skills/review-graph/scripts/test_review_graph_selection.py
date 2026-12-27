"""Replay long literal branch selections across repair and commit boundaries."""

import json
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from capture_scope import _run_git, _scope_data
from review_graph_bootstrap import _long_selection, bootstrap_document, main as bootstrap, recapture_selection
from review_graph_git import covers_captured_worktree, fixed_branch_comparison, refresh_comparison_scope
from review_graph_integrity import digest_json
from review_graph_plan import plan_from_document
from review_graph_read_provenance import _capture_output
from review_graph_reuse import source_snapshot
from review_graph_runtime import advance_after_mutation, materialize_dispatches, resume_after_authorized_commit
from review_graph_selection import CaptureSelection, branch_sides_command
from review_graph_starter import starter_template
from test_support_review_graph import SKILL_ROOT, _run_test_git
from test_support_review_graph_sessions import _cli, _fixture, _invoke


def test_selection_arguments_round_trip_and_invalid_edits_preserve_source(tmp_path: Path) -> None:
    selection = CaptureSelection(tmp_path / "input.json", digest_json(["first"]))
    assert CaptureSelection.from_tail(tuple(selection.arguments())) == selection
    assert replace(selection, capture=tmp_path / "other.json").digest == selection.digest
    with pytest.raises(ValueError, match="absolute capture path"):
        replace(selection, capture=Path("relative.json"))
    with pytest.raises(ValueError, match="SHA-256 digest"):
        replace(selection, digest="bad")
    assert CaptureSelection.from_tail(("--paths-from-capture", "relative.json", "--paths-digest", selection.digest)) is None
    assert CaptureSelection.from_tail(("--paths-from-capture", str(selection.capture), "--paths-digest", "bad")) is None
    assert selection.arguments() == ["--paths-from-capture", str(tmp_path / "input.json"), "--paths-digest", digest_json(["first"])]


def test_selection_rejects_ambiguous_saved_paths_and_incomplete_command(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    capture.write_bytes(b'{"requested_paths":["first"],"requested_paths":["last"]}')
    with pytest.raises(ValueError, match="duplicate"):
        CaptureSelection(capture, digest_json(["last"])).read()
    with pytest.raises(ValueError, match="repair recapture"):
        recapture_selection("capture_scope.py --paths-from-capture capture.json", {})


@pytest.mark.parametrize("retained", [False, True])
def test_empty_branch_revision_reports_an_invalid_merge_base(tmp_path: Path, *, retained: bool) -> None:
    paths = ["example.txt"]
    capture = tmp_path / "capture.json"
    capture.write_text(json.dumps({"requested_paths": paths}))
    selection = CaptureSelection(capture, digest_json(paths)) if retained else None
    result = _run(branch_sides_command("", paths, selection), tmp_path, check=False)
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"branch comparison requires an immutable merge base" in result.stderr


def test_doi_selection_accounts_for_encoded_arguments(tmp_path: Path) -> None:
    paths = [f"{index:04}.md" for index in range(250)]
    capture = {"capture_mode": "baseline", "requested_paths": paths}
    source = tmp_path / "capture.json"
    source.write_text(json.dumps(capture))
    assert _long_selection(capture, source, {}) is None
    selection = _long_selection(capture, source, {"validation_requirements": [{"doi_check": {"markdown": "0001.md"}}]})
    assert selection is not None
    assert selection.read() == paths


@pytest.fixture
def long_branch(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Build a branch whose literal selection exceeds the inline limit and excludes a separate edit."""
    original, choices = _fixture(tmp_path)
    repo = Path(original["repository_root"])
    first = original["requested_paths"][0]
    second = Path(first).with_name("repair '$' target.rs").as_posix()
    (repo / second).write_text("pub fn original() {}\n")
    _run_test_git("git", "-C", str(repo), "add", "--", second)
    _run_test_git("git", "-C", str(repo), "commit", "-m", "Add second repair candidate")
    base = _run_git("git", repo, ("rev-parse", "HEAD")).decode().strip()
    (repo / first).write_text("pub fn in_scope() {}\n")
    (repo / "AGENTS.md").write_text("outside the selected scope\n")
    selected = sorted([first, second, ":(glob)*.md", *[f"long literal '$' selector {index:04d} with spaces.txt" for index in range(110)]])
    assert len(shlex.join(selected)) > 4096
    capture = _scope_data("git", repo, "branch", base, selected)
    assert capture["captured_scope_paths"] == [first]
    return capture, choices, second


def _run(command: str, repo: Path, *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(shlex.split(command), cwd=repo, capture_output=True, check=check, timeout=30)  # noqa: S603 - generated fixture commands.


def _assert_staged_selection(document: dict[str, Any], repo: Path, selection: CaptureSelection, other: str) -> None:
    """Verify that the plan accepts only the retained selection from this capture."""
    assert plan_from_document(document, repository_root=repo).dispatch_allowed
    bound = plan_from_document(document, repository_root=repo, selection=selection)
    assert bound.dispatch_allowed
    assert bound.capture_request["selection"]["digest"] == selection.digest
    unrelated = selection.capture.with_name("other selection.json")
    unrelated.write_text(json.dumps({"requested_paths": [other]}))
    with pytest.raises(ValueError, match="selection differs"):
        plan_from_document(document, repository_root=repo, selection=CaptureSelection(unrelated, digest_json([other])))


@pytest.mark.parametrize("explicit", [False, True])
def test_long_staged_comparison_reads_index_bytes_and_preserves_literal_selection(
    tmp_path: Path, long_branch: tuple[dict[str, Any], dict[str, Any], str], monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests, *, explicit: bool
) -> None:
    branch, choices, other = long_branch
    repo = Path(branch["repository_root"])
    selected = branch["captured_scope_paths"][0]
    index = repo / ".git/index"
    alternate = tmp_path / "clean alternate index"
    clean_bytes = index.read_bytes()
    alternate.write_bytes(clean_bytes)
    _run_test_git("git", "-C", str(repo), "add", "--", selected)
    staged_bytes = index.read_bytes()
    assert staged_bytes != clean_bytes
    (repo / selected).write_text("pub fn worktree_only() {}\n", encoding="utf-8")
    capture = _scope_data("git", repo, "staged", None, branch["requested_paths"])
    snapshot = source_snapshot(capture)
    assert capture["captured_scope_paths"] == [selected]
    source = tmp_path / "staged capture.json"
    source.write_text(json.dumps(capture), encoding="utf-8")
    template = starter_template(branch, choices)
    if explicit:
        template["change_target"] = shlex.join(["git", "--literal-pathspecs", "diff", "--cached", snapshot.head, "--", *snapshot.requested_paths])
    else:
        del template["change_target"]
    selection = _long_selection(capture, source, template)
    assert selection is not None
    document = bootstrap_document(capture, template, selection=selection)
    target = document["change_target"]
    assert len(target) <= 4096
    _assert_staged_selection(document, repo, selection, other)
    expected = _run_git("git", repo, ("diff", "--cached", snapshot.head, "--", selected))
    assert b"+pub fn in_scope()" in expected
    assert b"worktree_only" not in expected
    assert _run(target, repo).stdout == expected
    assert not fixed_branch_comparison(target, snapshot.head, snapshot.requested_paths)
    assert refresh_comparison_scope(target, capture, capture) == target
    inline = shlex.join(["git", "--literal-pathspecs", "diff", "--cached", snapshot.head, "--", selected])
    changed_inventory = {**capture, "captured_scope_paths": [selected, other]}
    assert refresh_comparison_scope(inline, capture, changed_inventory, selection=selection) == target

    # A Git hook can export an unrelated index. Both replay paths must use the
    # checkout that supplied the capture, without refreshing either index.
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    assert _scope_data("git", repo, "staged", None, branch["requested_paths"]) == capture
    with subtests.test(replay="manifest diff"):
        assert _run(target, repo).stdout == expected
    for retained in (None, selection):
        with subtests.test(replay="branch sides", retained=retained is not None):
            sides = _run(branch_sides_command(snapshot.head, snapshot.requested_paths, retained), repo).stdout
            assert sides.split(b"Staged\n", 1)[1].split(b"Worktree\n", 1)[0] == expected
            assert b"outside the selected scope" not in sides
    assert index.read_bytes() == staged_bytes
    assert alternate.read_bytes() == clean_bytes


def _assert_replay(dispatch_set: dict[str, Any], capture: dict[str, Any]) -> tuple[str, str]:
    """Replay both bounded commands and compare their capture and diff with the original selection."""
    review = next(item["dispatch"] for item in dispatch_set["dispatches"] if item["dispatch"]["mode"] == "independent-review")
    target, recapture = review["change_target"], review["state_verification_command"]
    assert isinstance(target, str)
    assert isinstance(recapture, str)
    assert review["planned_paths"] == capture["captured_scope_paths"]
    assert max(len(target), len(recapture)) <= 4096
    repo = Path(capture["repository_root"])
    assert json.loads(_run(recapture, repo).stdout) == capture
    expected = _run_git("git", repo, ("diff", capture["merge_base"], "--", *capture["requested_paths"]))
    diff = _run(target, repo).stdout
    assert diff == expected
    assert b"in_scope" in diff
    assert b"outside the selected scope" not in diff
    return target, recapture


def test_long_selection_survives_repair_and_commit(tmp_path: Path, long_branch: tuple[dict[str, Any], dict[str, Any], str]) -> None:
    initial, choices, second = long_branch
    status, output = _invoke(tmp_path, initial, choices)
    assert status == 0
    bundle = json.loads(output.read_bytes())
    target, recapture = _assert_replay(materialize_dispatches(bundle["materialization_input"]), initial)
    assert bundle["plan"]["coalesced_validation_units"][0]["capture_command"] == recapture
    assert fixed_branch_comparison(target, initial["merge_base"], initial["requested_paths"])
    assert not fixed_branch_comparison(target, initial["merge_base"], ["AGENTS.md"])
    repo = Path(initial["repository_root"])
    assert covers_captured_worktree(target, initial)
    baseline = _scope_data("git", repo, "baseline", None, [])
    assert isinstance(baseline["captured_scope_paths"], list)
    assert "AGENTS.md" in baseline["captured_scope_paths"]
    assert not covers_captured_worktree(target, baseline)
    (repo / second).write_text("pub fn repaired() {}\n")
    repaired = _scope_data("git", repo, "branch", initial["merge_base"], initial["requested_paths"])
    template = bundle["planning_input"]
    for override in template["routing_overrides"]:
        override["review_surface"] = repaired["captured_scope_paths"]
    epoch = advance_after_mutation(
        {
            **bundle["lifecycle_input"],
            "previous_capture": initial,
            "new_capture": repaired,
            "planning_template": template,
            "authorization_before": "review-only",
            "authorization_after": "review-and-fix",
            "repair_epoch": 1,
            "changed_paths": [second],
            "artifact_store": str(tmp_path / "repair"),
            "state_verification_command": recapture,
        }
    )
    assert epoch["newly_touched_paths"] == [second]
    assert _assert_replay(epoch["dispatch_set"], repaired) == (target, recapture)
    assert epoch["new_plan"]["coalesced_validation_units"][0]["capture_command"] == recapture
    _run_test_git("git", "-C", str(repo), "add", ".")
    _run_test_git("git", "-C", str(repo), "commit", "-m", "Commit reviewed repair")
    committed = _scope_data("git", repo, "branch", initial["merge_base"], initial["requested_paths"])
    node = epoch["new_plan"]["coalesced_validation_units"][0]["node_id"]
    handoff = resume_after_authorized_commit(
        {
            **epoch["lifecycle_input"],
            "previous_capture": repaired,
            "new_capture": committed,
            "journal_path": epoch["journal_path"],
            "dispatches_path": epoch["dispatches_path"],
            "artifact_store": str(tmp_path / "handoff"),
            "authorization": {
                "operation": "branch-commit",
                "repository_root": str(repo),
                "branch": committed["branch"],
                "source_state": epoch["new_source_state"],
                "user_authorization": "Commit the repair.",
            },
            "native_ci": {node: {"commands": [f"native-ci --commit {committed['head']}"], "checks": [{"name": "CI", "target": "linux"}]}},
        }
    )
    assert _assert_replay(handoff["dispatch_set"], committed) == (target, recapture)


def test_frozen_selection_detects_changed_manifest(tmp_path: Path, long_branch: tuple[dict[str, Any], dict[str, Any], str]) -> None:
    capture, choices, _second = long_branch
    capture_path, choices_path, bundle_path = (tmp_path / name for name in ("initial 'selection'.json", "choices.json", "bootstrap.json"))
    capture_path.write_text(json.dumps(capture))
    choices_path.write_text(json.dumps(choices))
    result = _cli(
        SKILL_ROOT / "review-graph/scripts/review_graph_bootstrap.py",
        "--capture",
        str(capture_path),
        "--starter-config",
        str(choices_path),
        "--output",
        str(bundle_path),
    )
    repo = Path(capture["repository_root"])
    retry = _run(shlex.join(json.loads(result.stdout)["preflight_retry_command"]), repo)
    _run(shlex.join(json.loads(retry.stdout)["next_command"]), repo)
    entries = json.loads(bundle_path.with_suffix(".preflight.dispatches.json").read_bytes())
    target, recapture = _assert_replay(entries, capture)
    audit = next(item["dispatch"] for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    observation = audit["audit_observations"]["before"]
    _run(observation["capture_command"], repo)
    assert _capture_output(observation["capture_command"], audit) == observation["capture_path"]
    capture_path.write_text(json.dumps({**capture, "requested_paths": ["AGENTS.md"]}))
    for command in (recapture, target):
        result = _run(command, repo, check=False)
        assert result.returncode != 0
        assert not result.stdout
        assert b"requested_paths digest mismatch" in result.stderr
    assert _capture_output(observation["capture_command"], audit) is None


def test_explicit_template_retains_diff_options_when_scope_grows(tmp_path: Path, long_branch: tuple[dict[str, Any], dict[str, Any], str]) -> None:
    before, choices, second = long_branch
    repo = Path(before["repository_root"])
    base, paths = before["merge_base"], before["requested_paths"]
    prefix = ["git", "--no-pager", "--literal-pathspecs", "diff", "--name-only", "-z", base]
    template = {**starter_template(before, choices), "change_target": shlex.join([*prefix, "--", *paths])}
    capture, planning, output = (tmp_path / name for name in ("initial.json", "template.json", "bootstrap.json"))
    capture.write_text(json.dumps(before))
    planning.write_text(json.dumps(template))
    assert bootstrap(["--capture", str(capture), "--input", str(planning), "--output", str(output)]) == 0
    bundle = json.loads(output.read_bytes())
    target = bundle["planning_input"]["change_target"]
    assert len(target) <= 4096
    assert _run(target, repo).stdout.split(b"\0")[:-1] == [before["captured_scope_paths"][0].encode()]
    (repo / second).write_text("pub fn repaired() {}\n")
    after = _scope_data("git", repo, "branch", base, paths)
    selection = recapture_selection(bundle["materialization_input"]["state_verification_command"], after)
    previous_target = shlex.join([*prefix, "--", *before["captured_scope_paths"]])
    assert refresh_comparison_scope(previous_target, before, after, selection=selection) == target
    assert _run(target, repo).stdout.split(b"\0")[:-1] == sorted([before["captured_scope_paths"][0].encode(), second.encode()])
