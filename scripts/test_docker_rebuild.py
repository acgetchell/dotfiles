"""Keep untracked private files out of disposable build contexts."""

import subprocess
from typing import TYPE_CHECKING

import pytest

import docker_rebuild
from test_support_git import commit_fixture

if TYPE_CHECKING:
    from pathlib import Path


def test_snapshot_requires_staging_new_files_and_ignores_private_untracked_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "checkout"
    repository.mkdir()
    public = repository / "public.txt"
    public.write_text("committed public source")
    caller_index = tmp_path / "caller-index"
    caller_index.write_bytes(b"original caller index")
    monkeypatch.setenv("GIT_INDEX_FILE", str(caller_index))
    git = commit_fixture(repository, public.name, monkeypatch)
    public.write_text("current public source")
    private = repository / ".env"
    private.write_text("TOKEN=dummy-private-fixture")
    additional = repository / "new-source.txt"
    additional.write_text("explicitly selected public source")
    monkeypatch.setattr(docker_rebuild, "ROOT", repository)
    first = tmp_path / "first-context"
    before = docker_rebuild.snapshot(first)
    assert {path.name for path in first.iterdir()} == {"public.txt"}
    assert (first / "public.txt").read_text() == "current public source"
    private.write_text("TOKEN=changed-private-fixture")
    assert docker_rebuild.snapshot(tmp_path / "second-context") == before
    subprocess.run([git, "add", "new-source.txt"], cwd=repository, check=True, capture_output=True, timeout=10)  # noqa: S603 - explicit fixture opt-in.
    selected = tmp_path / "selected-context"
    assert caller_index.read_bytes() == b"original caller index"
    after = docker_rebuild.snapshot(selected)
    assert {path.name for path in selected.iterdir()} == {"public.txt", "new-source.txt"}
    assert (selected / "new-source.txt").read_text() == additional.read_text()
    assert after["commit"] == before["commit"]
    assert after["content_digest"] != before["content_digest"]


def test_snapshot_rejects_a_replaced_tracked_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    sources = checkout / "sources"
    sources.mkdir(parents=True)
    (sources / "tracked.txt").write_text("committed")
    commit_fixture(checkout, sources.name, monkeypatch)
    moved = tmp_path / "moved"
    sources.rename(moved)
    sources.symlink_to(moved, target_is_directory=True)
    monkeypatch.setattr(docker_rebuild, "ROOT", checkout)
    context = tmp_path / "context"
    with pytest.raises(ValueError, match="crosses a linked directory"):
        docker_rebuild.snapshot(context)
    assert not context.exists()
