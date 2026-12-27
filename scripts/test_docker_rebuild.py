"""Keep untracked private files out of disposable build contexts."""

import json
import os
import shutil
import subprocess
import venv
from typing import TYPE_CHECKING

import pytest

import docker_rebuild
import docker_rebuild_fixture as rebuild
from test_support_git import commit_fixture

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO


@pytest.mark.parametrize(
    "diagnostic", ["dprint GitHub release rate limit", "dprint installation failed", "formatter installation failed", "formatter installation timed out"]
)
def test_failed_provision_reports_only_safe_formatter_diagnostic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, diagnostic: str) -> None:
    calls: list[list[str]] = []
    summary = tmp_path / "summary.md"
    summary.write_text("Earlier step\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GH_TOKEN", "private-marker")
    monkeypatch.setattr(docker_rebuild, "ROOT", tmp_path)
    monkeypatch.setattr(docker_rebuild, "snapshot", lambda _source: {"commit": "fixture", "content_digest": "fixture"})
    monkeypatch.setattr(shutil, "which", lambda _tool: "/bin/docker")

    def build(argv: list[str], *, stdout: BinaryIO, **_options: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        stdout.write(f"#21 11.91 linux-review: {diagnostic}\n#21 private-marker\n".encode())
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(subprocess, "run", build)
    assert docker_rebuild.main() == 1
    assert [command[1] for command in calls] == ["build"]
    assert all("private-marker" not in arg for arg in calls[0])
    receipt = next(tmp_path.glob("target/rebuild/*/receipt.json")).read_text()
    report = json.loads(receipt)
    assert report["status"] == "failed"
    assert report["provision_exit_code"] == 1
    assert "offline_exit_code" not in report
    assert summary.read_text().startswith("Earlier step\n")
    for text in (receipt, summary.read_text()):
        assert diagnostic in text
        assert "private-marker" not in text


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


def test_snapshot_ignores_an_ambient_index_with_private_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "public").write_text("tracked")
    git = commit_fixture(checkout, "public", monkeypatch)
    monkeypatch.setattr(docker_rebuild, "ROOT", checkout)
    baseline = docker_rebuild.snapshot(tmp_path / "baseline")
    (checkout / ".env").write_text("private fixture")
    alternate = tmp_path / "alternate-index"
    shutil.copyfile(checkout / ".git/index", alternate)
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate))
    subprocess.run([git, "add", "-f", "--", ".env"], cwd=checkout, check=True, timeout=10)  # noqa: S603 - disposable alternate index only.
    original = alternate.read_bytes()
    context = tmp_path / "context"
    assert docker_rebuild.snapshot(context) == baseline
    assert {path.name for path in context.iterdir()} == {"public"}
    assert alternate.read_bytes() == original


def test_snapshot_preserves_literal_symlink_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "regular").write_text("contents")
    link = checkout / "link"
    link.symlink_to("regular")
    commit_fixture(checkout, ".", monkeypatch)
    monkeypatch.setattr(docker_rebuild, "ROOT", checkout)
    before = docker_rebuild.snapshot(tmp_path / "before")
    link.unlink()
    link.symlink_to("regular/")
    after = docker_rebuild.snapshot(tmp_path / "after")
    assert after["content_digest"] != before["content_digest"]
    assert os.readlink(tmp_path / "after/link") == "regular/"  # noqa: PTH115 - test the literal link value.


def test_snapshot_rejects_transient_content_copied_between_matching_source_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    selected = checkout / "tracked.txt"
    original = b"committed contents\r\n"
    edited = b"temporary editor contents\n"
    selected.write_bytes(original)
    commit_fixture(checkout, selected.name, monkeypatch)
    monkeypatch.setattr(docker_rebuild, "ROOT", checkout)
    copy = docker_rebuild.shutil.copy2

    def copy_during_edit(source: Path, target: Path) -> None:
        source.write_bytes(edited)
        try:
            copy(source, target)
        finally:
            source.write_bytes(original)

    monkeypatch.setattr(docker_rebuild.shutil, "copy2", copy_during_edit)
    context = tmp_path / "context"
    with pytest.raises(ValueError, match="changed while preparing"):
        docker_rebuild.snapshot(context)
    assert selected.read_bytes() == original
    assert (context / selected.name).read_bytes() == edited


def test_isolated_probe_reads_editable_source_and_installed_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the Docker probe locally with an editable path and no network."""
    fixture = tmp_path / "editable fixture"
    monkeypatch.setattr(rebuild, "FIXTURE", fixture)
    rebuild.install_probe_source()
    environment = fixture / ".venv"
    venv.EnvBuilder(symlinks=True).create(environment)
    (site,) = (environment / "lib").glob("python*/site-packages")
    (site / "editable.pth").write_text(str(fixture / "src") + "\n", encoding="utf-8")
    info = site / "cloud_editable_fixture-1.0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: cloud-editable-fixture\nVersion: 1.0.1\n")
    # Without -I this module shadows the installed package with identical contents.
    shutil.copyfile(rebuild.ROOT / "scripts/editable_fixture.py", tmp_path / "cloud_editable_fixture.py")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    assert rebuild.installed_version() == "1.0.1"
