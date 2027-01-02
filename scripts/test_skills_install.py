"""Verify whole-directory skill installation without changing user configuration."""

import json
import subprocess
from pathlib import Path

import pytest

import skills_install
from test_support_tools import link_snapshot


def test_installed_skills_exclude_regression_suites() -> None:
    """Whole-directory links expose every file under a skill to installed consumers."""
    for skill in skills_install.skill_sources(skills_install.SKILLS):
        valid, diagnostic = skills_install.validate_skill(skill)
        assert valid, f"{skill.name}: {diagnostic}"


def test_locked_versions_resolves_equivalent_names_and_rejects_conflicting_pins(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "example-project"\nversion = "1.0"\n')
    assert skills_install.locked_versions(tmp_path, "Example.Project", "example_project") == ("1.0", "1.0")
    with lock.open("a") as stream:
        stream.write('[[package]]\nname = "Example_Project"\nversion = "2.0"\n')
    with pytest.raises(ValueError, match="exactly one version"):
        skills_install.locked_versions(tmp_path, "example-project")


def sources(tmp_path: Path) -> Path:
    """Make two complete portable skills with sibling resources."""
    root = tmp_path / "alternate checkout/skills"
    for name in ("first", "second"):
        skill = root / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Exercise portable installation behavior.\n---\n")
        (skill / "resource.txt").write_text(name)
    return root


def test_repeat_install_preserves_unrelated_content_and_complete_resources(tmp_path: Path) -> None:
    root = sources(tmp_path)
    destination = tmp_path / "isolated discovery"
    unrelated = destination / "my-skill"
    unrelated.mkdir(parents=True)
    (unrelated / "SKILL.md").write_text("local skill")
    for _ in range(2):
        skills_install.link_skills(root, destination)
        skills_install.inspect_links(root, destination, installed=True)
    assert (destination / "first").is_symlink()
    assert (destination / "first").samefile(root / "first")
    assert not (destination / "first/SKILL.md").is_symlink()
    assert (destination / "first/resource.txt").read_text() == "first"
    assert (unrelated / "SKILL.md").read_text() == "local skill"


@pytest.mark.parametrize("collision", ["directory", "file", "broken-link", "other-link", "relative-link", "stale-link"])
def test_preflight_rejects_every_collision_before_adding_any_link(tmp_path: Path, collision: str) -> None:
    root = sources(tmp_path)
    destination = tmp_path / "destination"
    destination.mkdir()
    conflict = destination / ("obsolete" if collision == "stale-link" else "second")
    target = root / "removed" if collision == "stale-link" else tmp_path / "other"
    if collision == "directory":
        conflict.mkdir()
        (conflict / "keep").write_text("preserve")
    elif collision == "file":
        conflict.write_text("preserve")
    else:
        if collision in {"other-link", "relative-link"}:
            target.mkdir()
            (target / "keep").write_bytes(b"preserve")
        conflict.symlink_to(Path("../other") if collision == "relative-link" else target, target_is_directory=True)
    target_before = link_snapshot(conflict) if collision not in {"directory", "file"} else None
    with pytest.raises(ValueError, match=r"collision|Stale"):
        skills_install.link_skills(root, destination)
    assert not (destination / "first").exists()
    assert not (destination / "first").is_symlink()
    assert conflict.exists() or conflict.is_symlink()
    if collision == "directory":
        assert (conflict / "keep").read_text() == "preserve"
    if collision == "file":
        assert conflict.read_text() == "preserve"
    if target_before is not None:
        assert link_snapshot(conflict) == target_before
        if collision in {"other-link", "relative-link"}:
            assert conflict.samefile(target)
            assert (target / "keep").read_bytes() == b"preserve"
        else:
            assert not conflict.exists()
            assert not target.is_symlink()


def test_source_as_destination_is_rejected_without_self_links(tmp_path: Path) -> None:
    root = sources(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for destination in (root, alias, root / "nested"):
        with pytest.raises(ValueError, match="separate"):
            skills_install.link_skills(root, destination)
    assert not (root / "nested").exists()


def test_interrupt_after_symlink_creation_reports_pending_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = sources(tmp_path)
    destination = tmp_path / "skills"
    create = Path.symlink_to

    def interrupted(path: Path, target: Path, *, target_is_directory: bool) -> None:
        create(path, target, target_is_directory=target_is_directory)
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "symlink_to", interrupted)
    with pytest.raises(KeyboardInterrupt) as caught:
        skills_install.link_skills(root, destination)
    assert str(destination / "first") in str(caught.value.__notes__)
    assert not (destination / "second").is_symlink()


def test_interruption_attempts_all_link_rollbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = sources(tmp_path)
    (root / "third").mkdir()
    (root / "third/SKILL.md").write_text("third skill")
    destination = tmp_path / "discovery"
    symlink, unlink = Path.symlink_to, Path.unlink

    def create(path: Path, target: Path, *, target_is_directory: bool) -> None:
        if path.name == "third":
            raise KeyboardInterrupt
        symlink(path, target, target_is_directory=target_is_directory)

    def remove(path: Path) -> None:
        if path.name == "second":
            msg = "link busy"
            raise PermissionError(msg)
        unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "symlink_to", create)
        patch.setattr(Path, "unlink", remove)
        with pytest.raises(KeyboardInterrupt) as caught:
            skills_install.link_skills(root, destination)
    assert list(destination.iterdir()) == [destination / "second"]
    assert (destination / "second").samefile(root / "second")
    assert "link busy" in str(caught.value.__notes__)


def test_partial_link_failure_rolls_back_only_new_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = sources(tmp_path)
    third = root / "third"
    third.mkdir()
    (third / "SKILL.md").write_text("third skill")
    destination = tmp_path / "destination"
    destination.mkdir()
    existing = destination / "first"
    existing.symlink_to(root / "first", target_is_directory=True)
    existing_target = existing.readlink()
    marker = destination / "unrelated"
    marker.write_text("preserve")
    original = Path.symlink_to

    def fail_third(path: Path, target: Path, target_is_directory: bool = False) -> None:
        """Allow the earlier real symlinks to be created before refusing the third link."""
        if path.name == "third":
            msg = "fixture permission denial"
            raise PermissionError(msg)
        original(path, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_third)
    with pytest.raises(PermissionError, match="fixture"):
        skills_install.link_skills(root, destination)
    assert set(destination.iterdir()) == {marker, existing}
    assert existing.is_symlink()
    assert existing.readlink() == existing_target
    assert existing.samefile(root / "first")
    assert marker.read_text() == "preserve"


def test_link_collision_after_preflight_rolls_back_and_preserves_the_other_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = sources(tmp_path)
    destination = tmp_path / "discovery"
    nearby = tmp_path / "another installation"
    nearby.mkdir()
    collision = destination / "second"
    original = Path.symlink_to
    target_before = None

    def link_with_race(path: Path, target: Path, target_is_directory: bool = False) -> None:
        nonlocal target_before
        original(path, target, target_is_directory=target_is_directory)
        if path == destination / "first":
            original(collision, nearby, target_is_directory=True)
            target_before = link_snapshot(collision)

    monkeypatch.setattr(Path, "symlink_to", link_with_race)
    with pytest.raises(ValueError, match="Skill collision"):
        skills_install.link_skills(root, destination)
    assert set(destination.iterdir()) == {collision}
    assert collision.is_symlink()
    assert link_snapshot(collision) == target_before
    assert collision.samefile(nearby)


HELPER_REPORT = {
    "executable": "python",
    "prefix": "prefix",
    "package": "research_repo_tools",
    "distribution_root": "site-packages",
    "record_digest": "a" * 64,
    "version": "1.2.3",
    "helper_version": "1.2.3",
}


@pytest.mark.parametrize(
    ("report", "error", "message"),
    [
        ("invalid JSON", json.JSONDecodeError, "Expecting value"),
        ([], TypeError, "Invalid isolated helper origin report"),
        ({}, ValueError, "Incomplete isolated helper origin report"),
        ({**HELPER_REPORT, "version": "0.0.0"}, ValueError, "incompatible version"),
        ({**HELPER_REPORT, "helper_version": "0.0.0"}, ValueError, "incompatible version"),
        (HELPER_REPORT, None, ""),
    ],
)
def test_helper_origin_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: object, error: type[Exception] | None, message: str) -> None:
    helper = tmp_path / "helper"
    helper.touch()
    output = report if isinstance(report, str) else json.dumps(report)
    interpreters: list[str] = []

    def probe(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        interpreters.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(skills_install, "locked_helper_versions", lambda: ("1.2.3", "4.5.6"))
    monkeypatch.setattr(skills_install.subprocess, "run", probe)
    if error is None:
        assert skills_install.check_helper(helper) == report
    else:
        with pytest.raises(error, match=message):
            skills_install.check_helper(helper)
    assert interpreters == [str(helper)]


def test_relative_review_prefix_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOTFILES_REVIEW_PREFIX", "relative/helpers")
    with pytest.raises(ValueError, match="DOTFILES_REVIEW_PREFIX must be absolute"):
        skills_install.default_helper_directory()


def test_supplier_upgrade_selects_new_locked_helper_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skills_install, "ROOT", tmp_path)
    monkeypatch.setenv("DOTFILES_REVIEW_PREFIX", str(tmp_path / "helpers"))
    for supplier in ("0.3.1", "0.3.2"):
        (tmp_path / "uv.lock").write_text(
            f'[[package]]\nname = "research-repo-tools"\nversion = "{supplier}"\n[[package]]\nname = "markdown-it-py"\nversion = "4.3.0"\n', encoding="utf-8"
        )
        assert skills_install.default_helper_directory() == tmp_path / "helpers" / f"helper-{supplier}-markdown-it-4.3.0"


@pytest.mark.parametrize("packages", ["", '[[package]]\nname = "research-repo-tools"\nversion = "0.3.2"\n'])
def test_invalid_helper_lock_fails_before_creating_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], packages: str
) -> None:
    monkeypatch.setattr(skills_install, "ROOT", tmp_path)
    monkeypatch.setenv("DOTFILES_REVIEW_PREFIX", str(tmp_path / "helpers"))
    content = (
        ('[[package]]\nname = "research-repo-tools"\nversion = "0.3.1"\n[[package]]\nname = "markdown-it-py"\nversion = "4.0.0"\n' + packages)
        if packages
        else ""
    )
    (tmp_path / "uv.lock").write_text(content, encoding="utf-8")
    assert skills_install.main(["helper-setup"]) == 2
    assert "uv.lock" in capsys.readouterr().err
    assert not (tmp_path / "helpers").exists()


def test_link_skills_rejects_linked_manifest_before_creating_links(tmp_path: Path) -> None:
    root = sources(tmp_path)
    marker = root / "second/SKILL.md"
    marker.unlink()
    marker.symlink_to(root / "first/SKILL.md")
    destination = tmp_path / "discovery"
    with pytest.raises(ValueError, match=r"SKILL\.md"):
        skills_install.link_skills(root, destination)
    assert not destination.exists()


def test_missing_helper_does_not_create_skill_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = sources(tmp_path)
    monkeypatch.setattr(skills_install, "SKILLS", root)
    destination = tmp_path / "destination"
    assert skills_install.main(["install", "--destination", str(destination), "--helper", str(tmp_path / "missing")]) == 2
    assert not destination.exists()


@pytest.mark.parametrize("failure", ["sync", "verification", "interrupt"])
def test_failed_helper_creation_is_unpublished_and_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    destination = tmp_path / "helper"
    failed = False
    calls: list[list[str]] = []

    def run(argv: list[str], *, env: dict[str, str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        """Simulate the helper environment on disk and check that its final destination stays unpublished during sync."""
        nonlocal failed
        calls.append(argv)
        directory = Path(env["UV_PROJECT_ENVIRONMENT"])
        (directory / "bin").mkdir(parents=True, exist_ok=True)
        (directory / "bin/python").touch()
        if argv[1] == "sync":
            assert not destination.exists()
            if not failed and failure in {"sync", "interrupt"}:
                failed = True
                if failure == "interrupt":
                    raise KeyboardInterrupt
                raise subprocess.CalledProcessError(7, argv)
            (directory / "ready").write_text("verified helper")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def verify(python: Path) -> dict[str, object]:
        """Check the staged helper marker and inject the requested verification failure only once."""
        nonlocal failed
        assert (python.parent.parent / "ready").read_text() == "verified helper"
        if failure == "verification" and not failed:
            failed = True
            msg = "fixture verification failed"
            raise ValueError(msg)
        return {}

    monkeypatch.setattr(skills_install.shutil, "which", lambda _name: "/fixture/uv")
    monkeypatch.setattr(skills_install.subprocess, "run", run)
    monkeypatch.setattr(skills_install, "check_helper", verify)
    expected = {"sync": subprocess.CalledProcessError, "verification": ValueError, "interrupt": KeyboardInterrupt}[failure]
    with pytest.raises(expected):
        skills_install.prepare_helper(destination)
    assert list(tmp_path.iterdir()) == []
    skills_install.prepare_helper(destination)
    assert (destination / "ready").read_text() == "verified helper"
    count = len(calls)
    skills_install.prepare_helper(destination)
    assert len(calls) == count
    assert list(tmp_path.iterdir()) == [destination]


def test_invalid_existing_helper_is_preserved(tmp_path: Path) -> None:
    directory = tmp_path / "existing helper"
    directory.mkdir()
    marker = directory / "keep"
    marker.write_text("existing environment")
    with pytest.raises(ValueError, match="missing"):
        skills_install.prepare_helper(directory)
    assert marker.read_text() == "existing environment"
    assert list(directory.iterdir()) == [marker]
