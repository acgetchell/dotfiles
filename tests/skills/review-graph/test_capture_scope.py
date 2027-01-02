"""Behavioral tests for the review-graph scope capture helper."""

import json
import os
import shlex
import shutil
import sys
from collections.abc import Sequence  # noqa: TC003 - keep available for runtime annotation evaluation.
from dataclasses import asdict
from io import BytesIO
from typing import Any, cast
lazy from pathlib import Path

import capture_scope
import pytest
from capture_scope import _file_blob_id, _scope_data, captured_head_changes
from review_graph_git_objects import GitPathIdentity
from review_graph_integrity import digest_json
from review_graph_reuse import source_snapshot
from review_graph_source_change import recapture_request
from test_support_review_graph_capture import _capture, _capture_result, _commit_all, _git, _init_repo


@pytest.mark.parametrize(
    ("opener", "closer"),
    [
        (b"<SCRIPT src=x>", b"</script>"),
        (b"<!--", b"-->"),
        (b"<?xml", b"?>"),
        (b"<!DOCTYPE", b">"),
        (b"<![CDATA[", b"]]>"),
        (b"<div>", b""),
        (b'<x a="1">', b""),
        (b"[ref]: /url\n<custom>", b""),
    ],
)
def test_html_blocks_hide_fences_until_their_terminator(opener: bytes, closer: bytes) -> None:
    """Each HTML block type consumes fence-looking lines through its own closing line."""
    assert not capture_scope._contains_python_fence(BytesIO(b"\n".join([opener, b"~~~python", closer])))
    assert capture_scope._contains_python_fence(BytesIO(b"\n".join([opener, b"~~~text", closer, b"~~~python"])))


@pytest.mark.parametrize(
    "lines",
    [
        [b"<!-- one line -->", b"~~~python"],
        [b"> <!--", b"> ~~~text", b"~~~python"],
        [b"- > <!--", b"", b"  > ~~~python"],
        [b"~~~text", b"<!--", b"~~~", b"~~~python"],
        [b"Paragraph", b"<custom>", b"~~~python"],
        [b"    <!--", b"~~~python"],
    ],
)
def test_python_fences_at_html_block_boundaries(lines: list[bytes]) -> None:
    """Closing a container, literal HTML in code, and inline tags preserve subsequent Markdown fences."""
    assert capture_scope._contains_python_fence(BytesIO(b"\n".join(lines)))


@pytest.mark.parametrize("mode", ["baseline", "branch", "staged", "worktree"])
def test_capture_preserves_index_with_stale_stat_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Force Git's optional index refresh instead of relying on filesystem timing."""
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "config", "diff.autoRefreshIndex", "true")
    changed, unchanged = repo / "changed.txt", repo / "unchanged.txt"
    changed.write_text("committed\n")
    unchanged.write_text("unchanged\n")
    _commit_all(repo)
    changed.write_text("staged\n")
    _git(repo, "add", "changed.txt")
    changed.write_text("unstaged\n")
    metadata = unchanged.stat()
    os.utime(unchanged, ns=(metadata.st_atime_ns, metadata.st_mtime_ns - 2_000_000_000))
    index = (repo / ".git/index").read_bytes()
    staged_entries = _git(repo, "ls-files", "--stage")
    capture = _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, ())
    assert capture["status"] == ["MM changed.txt"]
    assert capture["captured_scope_paths"] == (["changed.txt", "unchanged.txt"] if mode == "baseline" else ["changed.txt"])
    assert _git(repo, "ls-files", "--stage") == staged_entries
    assert (repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("mode", ["baseline", "branch", "staged", "worktree"])
@pytest.mark.parametrize("driver_kind", ["command", "textconv"])
def test_capture_ignores_diff_drivers_that_hide_source_changes(tmp_path: Path, mode: str, driver_kind: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    source = repo / "source\t[*]\n.bin"
    source.write_bytes(b"\x00before\xff\n")
    _commit_all(repo)
    source.write_bytes(b"\x00after\xff\n")
    _git(repo, "add", "--", source.name)
    marker = repo / ".git/driver-ran"
    driver = repo / ".git/hide-diff.py"
    driver.write_bytes(Path(__file__).with_name("graph_tool.py").read_bytes())
    _git(repo, "config", f"diff.hide.{driver_kind}", shlex.join((sys.executable, str(driver))))
    _git(repo, "config", "diff.hide.trustExitCode", "true")
    (repo / ".git/info/attributes").write_text("*.bin diff=hide\n")
    index = (repo / ".git/index").read_bytes()
    staged_entries = _git(repo, "ls-files", "--stage")

    capture = _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, (source.name,))

    assert capture["captured_scope_paths"] == [source.name]
    assert not marker.exists()
    assert _git(repo, "ls-files", "--stage") == staged_entries
    assert (repo / ".git/index").read_bytes() == index


def test_baseline_delivery_includes_removed_staged_and_untracked_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "unchanged.txt").write_text("stable\n")
    removed = repo / "removed.txt"
    removed.write_text("first\nsecond\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    removed.unlink()
    _commit_all(repo)
    staged = repo / "staged.md"
    staged.write_text("```python\nvalue = 1\n```\n")
    _git(repo, "add", staged.name)
    staged.unlink()
    (repo / "new.txt").write_text("new\n")

    capture = _capture(repo, "baseline", "--base", base)
    assert capture["delivery_change_paths"] == ["new.txt", "removed.txt", "staged.md"]
    assert capture["captured_path_line_bounds"] == {"unchanged.txt": 1, "new.txt": 1, "removed.txt": 2, "staged.md": 3}
    assert capture["captured_python_example_paths"] == ["staged.md"]


def test_selection_capture_preserves_union_across_staging_and_detects_ignore_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n")
    _commit_all(repo)
    (repo / "new.txt").write_text("new\n")
    git = shutil.which("git") or "git"
    before = source_snapshot(_scope_data(git, repo, "baseline", None, ()))
    assert before.repository_selection_paths == ("new.txt", "tracked.txt")
    _git(repo, "add", "new.txt")
    staged = source_snapshot(_scope_data(git, repo, "baseline", None, ()))
    assert staged.repository_selection_paths == before.repository_selection_paths
    assert staged.index_fingerprint != before.index_fingerprint
    _git(repo, "rm", "--cached", "new.txt")
    (repo / ".git/info/exclude").write_text("new.txt\n")
    ignored = source_snapshot(_scope_data(git, repo, "baseline", None, ()))
    assert ignored.repository_selection_paths is not None
    assert "new.txt" not in ignored.repository_selection_paths
    assert before.repository_selection_paths != ignored.repository_selection_paths
    # Historical snapshots retain their exact serialized fields and hashes.
    historical = asdict(before)
    historical.pop("repository_selection_paths")
    historical.pop("repository_state_fingerprint")
    historical["repository_state_fingerprint"] = digest_json(historical).removeprefix("sha256:")
    with pytest.raises(ValueError, match="repository_selection_paths"):
        source_snapshot(historical)


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
def test_source_capture_uses_native_git_objects_without_mutating_git(tmp_path: Path, algorithm: str, monkeypatch: pytest.MonkeyPatch) -> None:
    run_git = capture_scope._run_git

    def without_per_file_hash(git: str, repository: Path, arguments: Sequence[str], *, payload: bytes | None = None) -> bytes:
        """Forward Git operations while detecting a regression to one hash-object process per file."""
        assert arguments[0] != "hash-object"
        return run_git(git, repository, arguments, payload=payload)

    monkeypatch.setattr(capture_scope, "_run_git", without_per_file_hash)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--object-format=" + algorithm)
    _git(repo, "config", "user.name", "Review Graph Test")
    _git(repo, "config", "user.email", "review-graph@example.invalid")
    (repo / "nested").mkdir()
    (repo / "nested" / "source.txt").write_text("original\n")
    (repo / "nested.c").write_text("original\n")
    (repo / "executable.sh").write_text("#!/bin/sh\n")
    (repo / "executable.sh").chmod(0o755)
    (repo / "link").symlink_to("nested/source.txt")
    _commit_all(repo)
    committed = _scope_data(shutil.which("git") or "git", repo, "baseline", None, ())
    assert committed["repository_git_tree_id"] == f"git:{algorithm}:tree:" + _git(repo, "rev-parse", "HEAD^{tree}").strip()
    (repo / "nested" / "source.txt").write_text("uncommitted\n")
    before_index = (repo / ".git/index").read_bytes()
    before_objects = {str(path.relative_to(repo / ".git/objects")) for path in (repo / ".git/objects").rglob("*")}
    captured = _scope_data(shutil.which("git") or "git", repo, "baseline", None, ())
    snapshot = source_snapshot(captured)
    identity = GitPathIdentity.parse(dict(snapshot.repository_path_fingerprints)["nested/source.txt"])
    assert identity.object_id == _git(repo, "hash-object", "--no-filters", "nested/source.txt").strip()
    assert identity.algorithm == algorithm
    assert captured["repository_git_tree_id"] != committed["repository_git_tree_id"]
    assert (repo / ".git/index").read_bytes() == before_index
    assert {str(path.relative_to(repo / ".git/objects")) for path in (repo / ".git/objects").rglob("*")} == before_objects
    _git(repo, "add", ".")
    assert captured["repository_git_tree_id"] == f"git:{algorithm}:tree:" + _git(repo, "write-tree").strip()


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
@pytest.mark.parametrize("content", [b"", b"\x00raw\r\n\xff", b"x" * (1024 * 1024 + 7)], ids=["empty", "binary", "multiple-chunks"])
def test_streamed_blob_identity_matches_native_raw_git(tmp_path: Path, algorithm: str, content: bytes) -> None:
    _git(tmp_path, "init", "--quiet", "--object-format=" + algorithm)
    path = tmp_path / "source.bin"
    path.write_bytes(content)
    assert _file_blob_id(path, len(content), algorithm) == _git(tmp_path, "hash-object", "--no-filters", "source.bin").strip()


@pytest.mark.parametrize("expected_size", [2, 4])
def test_streamed_blob_rejects_a_changed_file_size(tmp_path: Path, expected_size: int) -> None:
    path = tmp_path / "source.bin"
    path.write_bytes(b"raw")
    with pytest.raises(RuntimeError, match="file changed while capturing scope"):
        _file_blob_id(path, expected_size, "sha1")


def test_clean_filters_cannot_hide_changed_worktree_bytes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
    source = repo / "source.txt"
    source.write_bytes(b"source\n")
    _commit_all(repo)
    index = (repo / ".git/index").read_bytes()
    objects = {str(path.relative_to(repo / ".git/objects")) for path in (repo / ".git/objects").rglob("*")}
    filtered = _git(repo, "hash-object", "source.txt").strip()
    git = shutil.which("git") or "git"
    before = source_snapshot(_scope_data(git, repo, "baseline", None, ()))
    source.write_bytes(b"source\r\n")
    capture = _scope_data(git, repo, "baseline", None, ())
    after = source_snapshot(capture)
    assert _git(repo, "hash-object", "source.txt").strip() == filtered
    assert dict(before.repository_path_fingerprints)["source.txt"] != dict(after.repository_path_fingerprints)["source.txt"]
    assert before.git_tree_id != after.git_tree_id
    assert before.repository_state_fingerprint != after.repository_state_fingerprint
    assert captured_head_changes(git, repo, capture) == ("source.txt",)
    assert (repo / ".git/index").read_bytes() == index
    assert {str(path.relative_to(repo / ".git/objects")) for path in (repo / ".git/objects").rglob("*")} == objects


def test_baseline_capture_retains_staged_deletions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "removed.txt").write_text("removed\nsource\n")
    (repo / "retained.txt").write_text("unchanged\n")
    _commit_all(repo)
    _git(repo, "rm", "removed.txt")
    git = shutil.which("git") or "git"
    capture = _scope_data(git, repo, "baseline", None, ())
    assert capture["captured_scope_paths"] == ["removed.txt", "retained.txt"]
    bounds = capture["captured_path_line_bounds"]
    assert isinstance(bounds, dict)
    assert bounds["removed.txt"] == 2
    assert captured_head_changes(git, repo, capture) == ("removed.txt",)


def test_baseline_uses_staged_bounds_only_when_head_and_worktree_have_no_source(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.md"
    draft = repo / "draft.md"
    tracked.write_bytes(b"original\n")
    _commit_all(repo)
    for path in (tracked, draft):
        path.write_bytes(b"```python\npass\n```\n")
        _git(repo, "add", path.name)
        path.unlink()
    manifest = _capture(repo, "baseline")
    assert manifest["captured_scope_paths"] == ["draft.md", "tracked.md"]
    assert manifest["captured_path_line_bounds"] == {"draft.md": 3, "tracked.md": 1}
    assert manifest["captured_python_example_paths"] == ["draft.md"]
    assert manifest["repository_path_fingerprints"] == {"draft.md": "absent", "tracked.md": "absent"}


def test_path_boundary_excludes_unrelated_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    scoped = repo / "scoped"
    unrelated = repo / "unrelated"
    scoped.mkdir()
    unrelated.mkdir()
    (scoped / "tracked.txt").write_text("one\n", encoding="utf-8")
    (unrelated / "tracked.txt").write_text("one\n", encoding="utf-8")
    _commit_all(repo)

    (scoped / "tracked.txt").write_text("two\n", encoding="utf-8")
    (scoped / "new.txt").write_text("new\n", encoding="utf-8")
    (unrelated / "tracked.txt").write_text("two\n", encoding="utf-8")
    (unrelated / "new.txt").write_text("new\n", encoding="utf-8")

    manifest = _capture(repo, "worktree", "--path", "scoped")

    assert manifest["requested_paths"] == ["scoped"]
    assert manifest["captured_scope_paths"] == ["scoped/new.txt", "scoped/tracked.txt"]
    assert manifest["untracked_paths"] == ["scoped/new.txt"]
    status = manifest["status"]
    assert isinstance(status, list)
    assert all(isinstance(entry, str) and "unrelated" not in entry for entry in status)


def test_repository_state_fingerprint_covers_content_outside_path_boundary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    scoped = repo / "scoped.txt"
    unrelated = repo / "unrelated.txt"
    scoped.write_text("one\n", encoding="utf-8")
    unrelated.write_text("one\n", encoding="utf-8")
    _commit_all(repo)
    scoped.write_text("two\n", encoding="utf-8")

    first = _capture(repo, "worktree", "--path", "scoped.txt")
    unrelated.write_text("two\n", encoding="utf-8")
    second = _capture(repo, "worktree", "--path", "scoped.txt")

    assert first["scope_fingerprint"] == second["scope_fingerprint"]
    assert first["captured_worktree_fingerprint"] == second["captured_worktree_fingerprint"]
    assert first["repository_state_fingerprint"] != second["repository_state_fingerprint"]


def test_repository_state_fingerprint_covers_index_with_same_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\n", encoding="utf-8")
    _commit_all(repo)
    tracked.write_text("two\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")

    staged = _capture(repo, "worktree")
    _git(repo, "restore", "--staged", "tracked.txt")
    unstaged = _capture(repo, "worktree")

    assert staged["captured_worktree_fingerprint"] == unstaged["captured_worktree_fingerprint"]
    assert staged["repository_state_fingerprint"] != unstaged["repository_state_fingerprint"]


def test_repository_state_fingerprint_covers_untracked_content_outside_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "scoped.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)
    untracked = repo / "outside.txt"
    untracked.write_text("one\n", encoding="utf-8")

    first = _capture(repo, "worktree", "--path", "scoped.txt")
    untracked.write_text("two\n", encoding="utf-8")
    second = _capture(repo, "worktree", "--path", "scoped.txt")

    assert first["scope_fingerprint"] == second["scope_fingerprint"]
    assert first["captured_worktree_fingerprint"] == second["captured_worktree_fingerprint"]
    assert first["repository_state_fingerprint"] != second["repository_state_fingerprint"]


def test_baseline_includes_untracked_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)
    (repo / "new.txt").write_text("new\n", encoding="utf-8")

    manifest = _capture(repo, "baseline")

    assert manifest["captured_scope_paths"] == ["new.txt", "tracked.txt"]
    assert manifest["untracked_paths"] == ["new.txt"]


def test_baseline_path_identities_detect_repeated_dirty_edits_without_inventing_untouched_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "edited.txt").write_text("initial\n", encoding="utf-8")
    (repo / "LICENSE").write_text("unchanged\n", encoding="utf-8")
    _commit_all(repo)
    (repo / "edited.txt").write_text("first\n", encoding="utf-8")
    first = _capture(repo, "baseline")
    (repo / "edited.txt").write_text("later\n", encoding="utf-8")

    second = _capture(repo, "baseline")

    assert first["status"] == second["status"]
    before = cast("dict[str, str]", first["repository_path_fingerprints"])
    after = cast("dict[str, str]", second["repository_path_fingerprints"])
    assert {path for path in before if before[path] != after[path]} == {"edited.txt"}
    assert first["index_fingerprint"] == second["index_fingerprint"]


@pytest.mark.parametrize("field", ["repository_path_fingerprints", "repository_symlink_paths", "captured_scope_paths", "requested_paths", "index_fingerprint"])
def test_capture_fingerprint_binds_path_identity_and_context(tmp_path: Path, field: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "source.txt").write_text("original\n", encoding="utf-8")
    _commit_all(repo)
    capture = _capture(repo, "baseline")
    source_snapshot(capture)
    if field == "repository_path_fingerprints":
        capture[field] = {"source.txt": "f" * 64}
    elif field == "repository_symlink_paths":
        capture[field] = ["source.txt"]
    elif field == "index_fingerprint":
        capture[field] = "f" * 64
    else:
        capture[field] = ["substituted.txt"]

    with pytest.raises(ValueError, match="do not match its repository fingerprint"):
        source_snapshot(capture)


def test_baseline_path_identities_cover_rename_deletion_and_executable_mode(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    for name in ("old.txt", "deleted.txt", "script.sh"):
        (repo / name).write_text("content\n", encoding="utf-8")
    _commit_all(repo)
    first = _capture(repo, "baseline")
    (repo / "old.txt").rename(repo / "new.txt")
    (repo / "deleted.txt").unlink()
    (repo / "script.sh").chmod(0o755)

    second = _capture(repo, "baseline")

    before = cast("dict[str, str]", first["repository_path_fingerprints"])
    after = cast("dict[str, str]", second["repository_path_fingerprints"])
    assert {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)} == {"old.txt", "new.txt", "deleted.txt", "script.sh"}
    assert first["index_fingerprint"] == second["index_fingerprint"]


def test_untracked_executable_mode_changes_fingerprint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)
    script = repo / "untracked.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o644)

    regular = _capture(repo, "worktree", "--path", "untracked.sh")
    script.chmod(0o755)
    executable = _capture(repo, "worktree", "--path", "untracked.sh")

    assert regular["scope_fingerprint"] != executable["scope_fingerprint"]


def test_git_diff_presentation_config_does_not_change_fingerprint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\n", encoding="utf-8")
    _commit_all(repo)
    tracked.write_text("two\n", encoding="utf-8")

    default = _capture(repo, "worktree")
    _git(repo, "config", "diff.noprefix", "true")
    configured = _capture(repo, "worktree")

    assert default["scope_fingerprint"] == configured["scope_fingerprint"]


def test_staged_fingerprint_ignores_unstaged_content(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\n", encoding="utf-8")
    _commit_all(repo)
    tracked.write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    tracked.write_text("unstaged one\n", encoding="utf-8")

    first = _capture(repo, "staged")
    tracked.write_text("unstaged two\n", encoding="utf-8")
    second = _capture(repo, "staged")

    assert first["scope_fingerprint"] == second["scope_fingerprint"]
    assert first["captured_worktree_fingerprint"] != second["captured_worktree_fingerprint"]


def test_captured_line_bounds_cover_base_deletions_and_no_final_newline(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\ntwo\nthree\n", encoding="utf-8")
    _commit_all(repo)

    tracked.write_text("short\nlast", encoding="utf-8")
    modified = _capture(repo, "worktree", "--path", "tracked.txt")
    tracked.unlink()
    deleted = _capture(repo, "worktree", "--path", "tracked.txt")
    untracked = repo / "untracked.txt"
    untracked.write_text("first\nsecond", encoding="utf-8")
    no_final_newline = _capture(repo, "worktree", "--path", "untracked.txt")

    assert modified["captured_path_line_bounds"] == {"tracked.txt": 3}
    assert deleted["captured_path_line_bounds"] == {"tracked.txt": 3}
    assert no_final_newline["captured_path_line_bounds"] == {"untracked.txt": 2}


def test_after_capture_retries_staging_during_initial_untracked_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    (repo / "new.txt").write_bytes(b"new file\n")
    untracked = capture_scope._untracked_paths
    index = repo / ".git/index"
    staged = []

    def stage_after_listing(git: str, repository: Path, paths: Sequence[str]) -> list[str]:
        observed = untracked(git, repository, paths)
        if not staged:
            assert observed == ["new.txt"]
            _git(repository, "add", "new.txt")
            staged.append(index.read_bytes())
        return observed

    output = tmp_path / "capture.json"
    args = capture_scope._parser().parse_args(["--repo", str(repo), "--mode", "baseline", "--retry-index-race", "--output", str(output)])
    with monkeypatch.context() as patch:
        patch.setattr(capture_scope, "_untracked_paths", stage_after_listing)
        assert capture_scope._capture_main(args) == 0
    assert index.read_bytes() == staged[0]
    assert json.loads(output.read_bytes()) == _scope_data("git", repo, "baseline", None, ())


@pytest.mark.parametrize("repeated", [False, True])
def test_after_capture_retries_one_index_race_without_touching_staged_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], repeated: bool
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    path = repo / "source.txt"
    path.write_text("base\n")
    _commit_all(repo)
    path.write_text("worktree\n")
    status = capture_scope._status
    index = repo / ".git/index"
    staged = []

    def restage(repository: Path, paths: Sequence[str]) -> list[str]:
        if not staged or repeated:
            path.write_text(f"version {len(staged)}\n")
            _git(repository, "add", path.name)
            path.write_text("worktree\n")
        staged.append(index.read_bytes())
        return status(repository, paths)

    monkeypatch.setattr(capture_scope, "_status", restage)
    output = tmp_path / "capture.json"
    args = capture_scope._parser().parse_args(["--repo", str(repo), "--mode", "baseline", "--retry-index-race", "--output", str(output)])
    result = capture_scope._capture_main(args)
    assert len(staged) == 2
    assert index.read_bytes() == staged[-1]
    if repeated:
        assert result == 2
        error = json.loads(capsys.readouterr().err)
        assert error["rejection"]["recovery"]["kind"] == "recapture-source"
        assert not output.exists()
    else:
        assert result == 0
        monkeypatch.setattr(capture_scope, "_status", status)
        assert json.loads(output.read_bytes()) == _scope_data("git", repo, "baseline", None, ())


def test_staged_addition_during_membership_requires_recapture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    path = repo / "new.txt"
    path.write_text("first\n")
    select = capture_scope._scope_members

    def add_file(*args: Any, **kwargs: Any) -> tuple[list[str], list[str]]:
        _git(repo, "add", path.name)
        return select(*args, **kwargs)

    monkeypatch.setattr(capture_scope, "_scope_members", add_file)
    args = capture_scope._parser().parse_args(["--repo", str(repo), "--mode", "staged", "--retry-index-race"])
    assert capture_scope._capture_main(args) == 2
    assert json.loads(capsys.readouterr().err)["rejection"]["recovery"]["kind"] == "recapture-source"
    monkeypatch.setattr(capture_scope, "_scope_members", select)
    assert _scope_data("git", repo, "staged", None, ())["captured_path_line_bounds"] == {path.name: 1}


def test_staged_capture_rejects_index_change_after_deriving_line_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    path = repo / "source.txt"
    path.write_text("first\n")
    _git(repo, "add", path.name)
    status = capture_scope._status

    def restage(repository: Path, paths: Sequence[str]) -> list[str]:
        path.write_text("replacement\nwith more lines\n")
        _git(repository, "add", path.name)
        return status(repository, paths)

    monkeypatch.setattr(capture_scope, "_status", restage)
    git = shutil.which("git")
    assert git is not None
    with pytest.raises(RuntimeError, match="staged index changed during scope capture"):
        _scope_data(git, repo, "staged", None, ())


@pytest.mark.parametrize("mode", ["branch", "staged"])
@pytest.mark.parametrize(("change", "expected"), [("restage", "staged index changed"), ("edit", "captured source changed"), ("switch", "branch changed")])
def test_capture_detects_changes_after_final_membership_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, change: str, expected: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    source = repo / "source.txt"
    source.write_text("one\n")
    _git(repo, "add", source.name)
    select = capture_scope._scope_members
    calls = 0

    def change_selection(*args: Any, **kwargs: Any) -> tuple[list[str], list[str]]:
        nonlocal calls
        paths = select(*args, **kwargs)
        calls += 1
        if calls == 2 and change == "switch":
            _git(repo, "switch", "-c", "other")
        elif calls == 2:
            source.write_text("now two\nlines\n")
            if change == "restage":
                _git(repo, "add", source.name)
        return paths

    monkeypatch.setattr(capture_scope, "_scope_members", change_selection)
    with pytest.raises(RuntimeError, match=expected):
        _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, ())


def test_branch_capture_keeps_staged_and_committed_edits_hidden_by_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    staged = repo / "staged.py"
    committed = repo / "committed.py"
    staged.write_text("base\n")
    committed.write_text("base\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    committed.write_text("first\nsecond\nthird\n")
    _commit_all(repo)
    committed.write_text("base\n")
    staged.write_text("index\nonly\n")
    _git(repo, "add", "--", committed.name, staged.name)
    staged.write_text("base\n")
    assert _git(repo, "diff", base) == ""
    manifest = _capture(repo, "branch", "--base", base)
    assert manifest["captured_scope_paths"] == [committed.name, staged.name]
    assert manifest["captured_path_line_bounds"] == {committed.name: 3, staged.name: 2}


@pytest.mark.parametrize("mode", ["baseline", "branch", "staged", "worktree"])
def test_capture_rechecks_membership_after_the_last_content_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    (repo / "first.py").write_bytes(b"first = 1\n")
    git = shutil.which("git") or "git"
    base = "HEAD" if mode == "branch" else None
    fingerprint = capture_scope._worktree_fingerprint

    def create_during_confirmation(**kwargs: Any) -> str:
        result = fingerprint(**kwargs)
        if "path_fingerprints" not in kwargs:
            (repo / "second.py").write_bytes(b"second = 2\n")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(capture_scope, "_worktree_fingerprint", create_during_confirmation)
        with pytest.raises(RuntimeError, match="path membership changed"):
            _scope_data(git, repo, mode, base, ())
    stable = _scope_data(git, repo, mode, base, ())
    assert stable["repository_selection_paths"] == ["first.py", "second.py"]
    assert stable["captured_scope_paths"] == ([] if mode == "staged" else ["first.py", "second.py"])


@pytest.mark.parametrize("mode", ["branch", "staged"])
def test_capture_rejects_mixed_worktree_observations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    path = repo / "source.txt"
    path.write_text("staged\n")
    _git(repo, "add", path.name)
    path.write_text("worktree\n")
    status = capture_scope._status

    def replace_before_snapshot(repository: Path, paths: Sequence[str]) -> list[str]:
        path.write_text("replaced\nwith more lines\n")
        return status(repository, paths)

    monkeypatch.setattr(capture_scope, "_status", replace_before_snapshot)
    with pytest.raises(RuntimeError, match=r"captured (?:source|worktree) changed"):
        _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, ())


@pytest.mark.parametrize("mode", ["worktree", "branch", "baseline"])
def test_capture_rejects_new_untracked_member_during_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    (repo / "selected").mkdir()
    status = capture_scope._status

    def add_before_snapshot(repository: Path, paths: Sequence[str]) -> list[str]:
        (repository / "selected/new.txt").write_text("new member\n")
        return status(repository, paths)

    monkeypatch.setattr(capture_scope, "_status", add_before_snapshot)
    with pytest.raises(RuntimeError, match="worktree path membership changed"):
        _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, ("selected",))


@pytest.mark.parametrize("mode", ["branch", "worktree"])
def test_recheck_includes_tracked_files_changed_after_membership_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "source.py"
    tracked.write_text("base\n")
    _commit_all(repo)
    derive = capture_scope._captured_path_line_bounds

    def edit(**kwargs: Any) -> tuple[dict[str, int], list[str]]:
        tracked.write_text("updated\n")
        return derive(**kwargs)

    monkeypatch.setattr(capture_scope, "_captured_path_line_bounds", edit)
    with pytest.raises(RuntimeError, match="scope path membership changed"):
        _scope_data(shutil.which("git") or "git", repo, mode, "HEAD" if mode == "branch" else None, ())


@pytest.mark.parametrize("disappears", [False, True])
def test_transient_markdown_edits_cannot_change_line_bounds_or_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, disappears: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    guide = repo / "guide.md"
    guide.write_bytes(b"original\n")
    _commit_all(repo)
    derive = capture_scope._captured_path_line_bounds

    def edit_and_restore(**kwargs: Any) -> tuple[dict[str, int], list[str]]:
        original = guide.read_bytes()
        try:
            if disappears:
                guide.unlink()
            else:
                guide.write_bytes(b"multiple\nlines\n~~~python\npass\n~~~\n")
            return derive(**kwargs)
        finally:
            guide.write_bytes(original)

    monkeypatch.setattr(capture_scope, "_captured_path_line_bounds", edit_and_restore)
    with pytest.raises(RuntimeError, match="captured source changed while deriving"):
        _scope_data(shutil.which("git") or "git", repo, "baseline", None, ())


@pytest.mark.parametrize("committed_directory", [False, True])
def test_branch_capture_follows_file_directory_replacements(tmp_path: Path, *, committed_directory: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    parent = repo / "entry"
    nested = parent / "child.txt"
    previous, replacement = (nested, parent) if committed_directory else (parent, nested)
    previous.parent.mkdir(exist_ok=True)
    previous.write_text("committed\nsecond line\n")
    _commit_all(repo)
    previous_name = previous.relative_to(repo).as_posix()
    _git(repo, "rm", "--", previous_name)
    replacement.parent.mkdir(exist_ok=True)
    replacement.write_text("replacement\n")
    replacement_name = replacement.relative_to(repo).as_posix()

    manifest = _capture(repo, "branch", "--base", base)
    assert manifest["captured_path_line_bounds"] == {previous_name: 2, replacement_name: 1}
    identities = manifest["repository_path_fingerprints"]
    assert isinstance(identities, dict)
    assert identities[previous_name] == "absent"
    assert GitPathIdentity.parse(identities[replacement_name]).mode == "100644"


def test_capture_rejects_head_movement_even_when_the_trees_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "commit", "--allow-empty", "-m", "base")
    status = capture_scope._status

    def advance(repository: Path, paths: Sequence[str]) -> list[str]:
        _git(repository, "commit", "--allow-empty", "-m", "concurrent")
        return status(repository, paths)

    monkeypatch.setattr(capture_scope, "_status", advance)
    with pytest.raises(RuntimeError, match="HEAD changed during scope capture"):
        _scope_data(shutil.which("git") or "git", repo, "staged", None, ())


def test_staged_line_bounds_use_head_and_index_not_unstaged_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    deleted = repo / "deleted.txt"
    tracked.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    deleted.write_text("one\ntwo\nthree\n", encoding="utf-8")
    _commit_all(repo)

    tracked.write_text("staged\nlast", encoding="utf-8")
    added = repo / "added.txt"
    added.write_text("first\nsecond", encoding="utf-8")
    link = repo / "linked.txt"
    link.symlink_to("tracked.txt")
    deleted.unlink()
    _git(repo, "add", "tracked.txt", "added.txt", "linked.txt", "deleted.txt")
    tracked.write_text("unstaged\nhas\nmany\nmore\nlines\nthan-index\n", encoding="utf-8")
    added.write_text("unstaged\ncontent\nthat\nmust\nnot-count\n", encoding="utf-8")

    manifest = _capture(repo, "staged")

    assert manifest["captured_path_line_bounds"] == {"added.txt": 2, "deleted.txt": 3, "linked.txt": 0, "tracked.txt": 4}
    identities = manifest["repository_path_fingerprints"]
    assert isinstance(identities, dict)
    assert {"added.txt", "deleted.txt", "linked.txt", "tracked.txt"} <= identities.keys()
    assert manifest["repository_symlink_paths"] == ["linked.txt"]


def test_branch_line_bounds_use_numeric_maximum_of_base_and_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    _commit_all(repo)
    tracked.write_text("short\nlast", encoding="utf-8")
    _commit_all(repo)

    manifest = _capture(repo, "branch", "--base", "HEAD~1", "--path", "tracked.txt")

    assert manifest["captured_path_line_bounds"] == {"tracked.txt": 4}


def test_absolute_path_through_repository_symlink_is_accepted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracked = repo / "tracked.txt"
    tracked.write_text("one\n", encoding="utf-8")
    _commit_all(repo)
    tracked.write_text("two\n", encoding="utf-8")
    alias = tmp_path / "repo-alias"
    alias.symlink_to(repo, target_is_directory=True)

    manifest = _capture(alias, "worktree", "--path", str(alias / "tracked.txt"))

    assert manifest["requested_paths"] == ["tracked.txt"]
    assert manifest["captured_scope_paths"] == ["tracked.txt"]


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("absolute", [False, True])
def test_nested_repo_selection_replays_from_git_root(tmp_path: Path, *, alias: bool, absolute: bool) -> None:
    """A same-named root file must never replace the selected package member."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    package = repo / "pkg"
    package.mkdir()
    (repo / "module.py").write_bytes(b"root = True\n")
    (package / "module.py").write_bytes(b"nested = True\n")
    _commit_all(repo)
    if alias:
        package = tmp_path / "alias"
        package.symlink_to(repo / "pkg", target_is_directory=True)

    manifest = _capture(package, "baseline", "--path", str(package / "module.py") if absolute else "module.py")

    assert manifest["repository_root"] == str(repo)
    assert manifest["requested_paths"] == ["pkg/module.py"]
    assert manifest["captured_scope_paths"] == ["pkg/module.py"]
    assert recapture_request(repo, manifest) == source_snapshot(manifest)


def test_nested_selection_preserves_link_and_rejects_external_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    package = repo / "pkg"
    package.mkdir()
    external = tmp_path / "outside"
    external.write_bytes(b"external")
    (package / "link").symlink_to(external)
    _commit_all(repo)
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)

    manifest = _capture(package, "baseline", "--path", str(alias / "pkg/link"))
    assert manifest["captured_scope_paths"] == ["pkg/link"]
    assert manifest["repository_symlink_paths"] == ["pkg/link"]
    for outside in (str(external), "../../outside"):
        result = _capture_result(package, "baseline", "--path", outside)
        assert result.returncode == 2
        assert "outside the repository" in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX preserves exact target bytes in a Git symlink blob")
def test_link_spelling_matches_git_and_changes_source_identity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "target").write_bytes(b"file")
    link = repo / "link"
    link.symlink_to("./target")
    _commit_all(repo)
    clean = _capture(repo, "baseline")
    identity = GitPathIdentity.parse(dict(source_snapshot(clean).repository_path_fingerprints)["link"])
    assert identity.object_id == _git(repo, "rev-parse", "HEAD:link").strip()
    assert clean["repository_git_tree_id"] == f"git:{identity.algorithm}:tree:" + _git(repo, "rev-parse", "HEAD^{tree}").strip()

    link.unlink()
    link.symlink_to("target/")
    assert link.is_symlink()
    assert not link.exists()
    changed = _capture(repo, "baseline")
    for field in ("scope_fingerprint", "repository_state_fingerprint", "repository_git_tree_id"):
        assert changed[field] != clean[field]


def test_invalid_mode_and_base_combination_are_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)
    git = shutil.which("git")
    assert git is not None

    with pytest.raises(RuntimeError, match="unsupported capture mode"):
        _scope_data(git, repo, "typo", None, ())

    result = _capture_result(repo, "worktree", "--base", "HEAD")
    assert result.returncode == 2
    assert "--base is valid only with --mode branch" in result.stderr


def test_empty_path_is_rejected_without_widening_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)

    empty = _capture_result(repo, "baseline", "--path", "")
    explicit_root = _capture(repo, "baseline", "--path", ".")

    assert empty.returncode == 2
    assert "requested path must not be empty; use '.' for the repository root" in empty.stderr
    assert explicit_root["requested_paths"] == ["."]


def test_repository_root_preserves_trailing_space(tmp_path: Path) -> None:
    repo = tmp_path / "repo "
    _init_repo(repo)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _commit_all(repo)

    manifest = _capture(repo, "baseline")

    assert manifest["repository_root"] == str(repo)


@pytest.mark.parametrize("change", ["tracked", "untracked", "filtered", "commit", "index", "unchecked-out"])
def test_baseline_hashes_checked_out_submodule_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    # Clones do not inherit the source repository's local author configuration.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    nested = tmp_path / "nested"
    _init_repo(nested)
    nested_file = nested / "nested.txt"
    nested_file.write_text("one\n", encoding="utf-8")
    (nested / ".gitattributes").write_text("*.txt text eol=lf\n")
    _commit_all(nested)

    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(nested), "vendor/nested")
    _commit_all(repo)
    checkout_file = repo / "vendor" / "nested" / "nested.txt"

    clean = _capture(repo, "baseline")
    git = shutil.which("git")
    assert git is not None
    assert captured_head_changes(git, repo, clean) == ()
    if change == "unchecked-out":
        _git(repo, "submodule", "deinit", "--force", "--all")
        assert captured_head_changes(git, repo, _capture(repo, "baseline")) == ()
        checkout_file.write_text("unexpected source\n")
        with pytest.raises(RuntimeError, match="nonempty gitlink directory"):
            _scope_data(git, repo, "baseline", None, ())
        return
    if change == "untracked":
        (checkout_file.parent / "untracked.txt").write_text("new\n")
    elif change == "filtered":
        checkout_file.write_bytes(b"one\r\n")
        assert _git(checkout_file.parent, "diff", "--name-only", "HEAD") == ""
    else:
        checkout_file.write_text("two\n", encoding="utf-8")
        if change == "commit":
            _commit_all(checkout_file.parent)
        elif change == "index":
            _git(checkout_file.parent, "add", "nested.txt")
            checkout_file.write_text("one\n", encoding="utf-8")
    dirty = _capture(repo, "baseline")

    assert clean["scope_fingerprint"] != dirty["scope_fingerprint"]
    assert captured_head_changes(git, repo, dirty) == ("vendor/nested",)


def test_repository_state_fingerprint_covers_submodule_index(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    _init_repo(nested)
    nested_file = nested / "nested.txt"
    nested_file.write_text("one\n", encoding="utf-8")
    _commit_all(nested)

    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(nested), "vendor/nested")
    _commit_all(repo)
    checkout = repo / "vendor" / "nested"
    checkout_file = checkout / "nested.txt"
    checkout_file.write_text("two\n", encoding="utf-8")
    _git(checkout, "add", "nested.txt")

    staged = _capture(repo, "baseline")
    _git(checkout, "restore", "--staged", "nested.txt")
    unstaged = _capture(repo, "baseline")

    assert staged["repository_state_fingerprint"] != unstaged["repository_state_fingerprint"]


def test_capture_records_symlink_traversal_in_parent_directories(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    directory = repo / "config"
    directory.mkdir()
    (directory / "context.toml").write_text('version = "1"\n')
    _commit_all(repo)
    external = tmp_path / "external"
    directory.rename(external)
    directory.symlink_to(external, target_is_directory=True)

    capture = _capture(repo, "baseline")

    assert capture["repository_symlink_paths"] == ["config", "config/context.toml"]
    source_snapshot(capture)
    fingerprints = capture["repository_path_fingerprints"]
    assert isinstance(fingerprints, dict)
    assert fingerprints["config/context.toml"] == "absent"
    (external / "context.toml").write_text("outside\n" * 5)
    assert _capture(repo, "baseline") == capture
