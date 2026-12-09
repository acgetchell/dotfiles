"""The supplier policy drives versioned skill copies and the immutable workflow pin."""

import shutil
import subprocess
from pathlib import Path

import pytest
from research_repo_tools.dependency_sources import exact_version

import rrt_release as release
from test_support_git import isolated_git


@pytest.mark.parametrize("value", ["0.3garbage", "0.3.*", "0.3.6+local", "00.3", "0.3.6", "1!2.0rc1.post2.dev3"])
def test_bootstrap_version_matches_supplier_policy(value: str) -> None:
    try:
        expected = exact_version("python", value)
    except ValueError:
        with pytest.raises(ValueError, match="Invalid RRT release version"):
            release.release_version(value)
    else:
        assert release.release_version(value) == expected


def test_release_sync_upgrades_pins_and_preserves_historical_examples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notebook = release.SKILLS / "jupyter-notebook-review/references/shared-notebooks.md"
    benchmark = release.SKILLS / "pr-push-gate/references/benchmark-review.md"
    shared = Path("docs/shared-tooling.md")
    for path in (notebook, benchmark, shared, release.HELPER, release.WORKFLOW, release.SUPPLIER):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(release.ROOT / path, tmp_path / path)
    target = "9.8.7"
    oid = "1" * 40
    policy = (tmp_path / release.SUPPLIER).read_text(encoding="utf-8")
    (tmp_path / "uv.lock").write_text(f'[[package]]\nname = "research-repo-tools"\nversion = "{target}"\n', encoding="utf-8")
    original_doc = (tmp_path / shared).read_text(encoding="utf-8")
    historical = next(line for line in original_doc.splitlines() if "/blob/v0.3.1/" in line)
    monkeypatch.setattr(release, "tag_commit", lambda version: oid if version == target else pytest.fail(version))
    release.sync(tmp_path, version=target)
    assert (tmp_path / release.SUPPLIER).read_text(encoding="utf-8") == release.update_policy(policy, target)
    assert historical in (tmp_path / shared).read_text(encoding="utf-8")
    assert f"{oid} # v{target}" in (tmp_path / release.WORKFLOW).read_text(encoding="utf-8")
    assert f"research-repo-tools[notebooks,python-tools]=={target}" in (tmp_path / notebook).read_text(encoding="utf-8")
    assert f'STANDALONE_HELPER_VERSION = "{target}"' in (tmp_path / release.HELPER).read_text(encoding="utf-8")
    monkeypatch.setattr(release, "tag_commit", lambda _: pytest.fail("a synchronized release requires no network"))
    release.sync(tmp_path, check=True)
    release.sync(tmp_path)
    edited = (tmp_path / benchmark).read_bytes().replace(f"/blob/v{target}/".encode(), b"/blob/v1.2.3/")
    (tmp_path / benchmark).write_bytes(edited)
    with pytest.raises(ValueError, match=r"benchmark-review\.md"):
        release.sync(tmp_path, check=True)
    assert (tmp_path / benchmark).read_bytes() == edited


def test_workflow_uses_the_commit_for_lightweight_and_annotated_tags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = isolated_git(monkeypatch)

    def invoke(*args: str) -> str:
        return subprocess.check_output(  # noqa: S603 - isolated repository with fixed test commands.
            [git, "-c", "user.name=Example", "-c", "user.email=example@example.org", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            cwd=tmp_path,
            text=True,
        ).strip()

    invoke("init", "-q")
    invoke("commit", "--allow-empty", "-qm", "Release")
    invoke("tag", "v1.0.0")
    invoke("tag", "-a", "v1.0.1", "-m", "Annotated")
    head = invoke("rev-parse", "HEAD")
    monkeypatch.setattr(release, "UPSTREAM", str(tmp_path))
    assert release.tag_commit("1.0.0") == head
    assert release.tag_commit("1.0.1") == head
    with pytest.raises(subprocess.CalledProcessError):
        release.tag_commit("1.0.2")
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError, match="Git is required"):
        release.tag_commit("1.0.0")
