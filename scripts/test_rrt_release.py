"""The supplier policy drives versioned skill copies and the immutable workflow pin."""

import shutil
import tomllib
from pathlib import Path

import pytest
from research_repo_tools.dependency_sources import exact_version

import rrt_release as release


@pytest.mark.parametrize("value", ["0.3garbage", "0.3.*", "0.3.6+local", "00.3", "0.3.6", "1!2.0rc1.post2.dev3"])
def test_bootstrap_version_matches_supplier_policy(value: str) -> None:
    try:
        expected = exact_version("python", value)
    except ValueError:
        with pytest.raises(ValueError, match="Invalid RRT release version"):
            release.release_version(value)
    else:
        assert release.release_version(value) == expected


def test_release_sync_upgrades_pins_and_preserves_historical_examples(tmp_path: Path) -> None:
    notebook = release.SKILLS / "jupyter-notebook-review/references/shared-notebooks.md"
    benchmark = release.SKILLS / "local-validation/references/benchmark-review.md"
    environment = release.SKILLS / "review-graph/references/python-environment.md"
    shared = Path("docs/shared-tooling.md")
    for path in (notebook, benchmark, environment, shared, release.HELPER, release.WORKFLOW, release.SUPPLIER, Path("justfile")):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(release.ROOT / path, tmp_path / path)
    target = "9.8.7"
    (tmp_path / "uv.lock").write_text(
        f'[[package]]\nname = "research-repo-tools"\nversion = "{target}"\n[[package]]\nname = "rust-just"\nversion = "2.3.4"\n'
        '[[package]]\nname = "markdown-it-py"\nversion = "5.0.1"\n'
    )
    current = release.supplier_version((tmp_path / release.SUPPLIER).read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match=r"uv\.lock") as mismatch:
        release.sync(tmp_path, check=True)
    assert f"just shared-python-plan {current}" in str(mismatch.value)
    assert f"just shared-python-update {current} PLAN_ID" in str(mismatch.value)

    # Local synchronization must never repair an unreviewed privileged workflow.
    workflow = tmp_path / release.WORKFLOW
    original = workflow.read_bytes()
    with pytest.raises(ValueError, match="shared-python-plan"):
        release.sync(tmp_path, version=target)
    assert workflow.read_bytes() == original
    call = next(line for line in original.splitlines(keepends=True) if b"uses:" in line)
    for malformed in (original.replace(call, b""), original + b"  another-job:\n" + call):
        workflow.write_bytes(malformed)
        with pytest.raises(ValueError, match=r"dependabot-auto-merge\.yml.*shared-python-plan"):
            release.sync(tmp_path, version=target)
        assert workflow.read_bytes() == malformed
    reviewed = original.replace(f"# v{current}".encode(), f"# v{target}".encode())
    workflow.write_bytes(reviewed)
    original_doc = (tmp_path / shared).read_text(encoding="utf-8")
    historical = next(line for line in original_doc.splitlines() if "/blob/v0.3.1/" in line)
    release.sync(tmp_path, version=target)
    assert tomllib.loads((tmp_path / release.SUPPLIER).read_text())["sources"]["tooling"]["version"] == target
    assert historical in (tmp_path / shared).read_text(encoding="utf-8")
    assert workflow.read_bytes() == reviewed
    assert 'just_version := "2.3.4"' in (tmp_path / "justfile").read_text()
    assert (tmp_path / environment).read_text(encoding="utf-8").count("markdown-it-py==5.0.1") == 3
    assert f"research-repo-tools[notebooks,python-tools]=={target}" in (tmp_path / notebook).read_text(encoding="utf-8")
    assert f'STANDALONE_HELPER_VERSION = "{target}"' in (tmp_path / release.HELPER).read_text(encoding="utf-8")
    release.sync(tmp_path, check=True)
    release.sync(tmp_path)
    _check_parser_constraints(tmp_path, tmp_path / environment)
    _check_local_parser_pin(tmp_path, tmp_path / environment)
    edited = (tmp_path / benchmark).read_bytes().replace(f"/blob/v{target}/".encode(), b"/blob/v1.2.3/")
    (tmp_path / benchmark).write_bytes(edited)
    with pytest.raises(ValueError, match=r"benchmark-review\.md"):
        release.sync(tmp_path, check=True)
    assert (tmp_path / benchmark).read_bytes() == edited


def _check_local_parser_pin(tmp_path: Path, guide: Path) -> None:
    """A local parser build must survive both drift detection and a second sync."""
    lock = tmp_path / "uv.lock"
    lock.write_bytes(lock.read_bytes().replace(b'"5.0.1"', b'"4.4.0+site.1"'))
    release.sync(tmp_path)
    synced = guide.read_bytes()
    assert synced.count(b"markdown-it-py==4.4.0+site.1") == 3
    release.sync(tmp_path, check=True)
    release.sync(tmp_path)
    assert guide.read_bytes() == synced


def _check_parser_constraints(tmp_path: Path, guide: Path) -> None:
    """Check single-example drift with the other two pins still correct."""
    pinned = guide.read_text(encoding="utf-8")
    stale = pinned.replace("markdown-it-py==5.0.1", "markdown-it-py == 4.3.0", 1)
    guide.write_text(stale, encoding="utf-8")
    with pytest.raises(ValueError, match=r"python-environment\.md"):
        release.sync(tmp_path, check=True)
    assert guide.read_text(encoding="utf-8") == stale
    release.sync(tmp_path)
    assert "markdown-it-py == 5.0.1" in guide.read_text(encoding="utf-8")
    for bad in ("markdown-it-py==4.*", "markdown-it-py>=4", "other-package==5.0.1", "markdown-it-py==4.4.0+site..1", "markdown-it-py==4.4.0+site.01"):
        edited_guide = pinned.replace("markdown-it-py==5.0.1", bad, 1)
        guide.write_text(edited_guide, encoding="utf-8")
        with pytest.raises(ValueError, match=r"python-environment\.md"):
            release.sync(tmp_path)
        assert guide.read_text(encoding="utf-8") == edited_guide
    guide.write_text(pinned, encoding="utf-8")
