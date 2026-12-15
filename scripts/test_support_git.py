"""Shared Git setup for disposable test repositories."""

import os
import shutil
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_GIT_LOCATIONS = frozenset(
    {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
    }
)


def clear_git_locations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent inherited Git paths from redirecting a fixture's repository or index."""
    for name in tuple(os.environ):
        if name.upper() in _GIT_LOCATIONS:
            monkeypatch.delenv(name)


def isolated_git(monkeypatch: pytest.MonkeyPatch) -> str:
    """Keep Git and its descendants in the test repository for the fixture's lifetime."""
    clear_git_locations(monkeypatch)
    git = shutil.which("git")
    assert git is not None
    return git


def commit_fixture(repository: Path, pathspec: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Initialize a repository, commit the selected files, and return the Git executable."""
    git = isolated_git(monkeypatch)
    for arguments in (
        ["init", "-q"],
        ["add", "--", pathspec],
        ["-c", "commit.gpgSign=false", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"],
    ):
        subprocess.run([git, *arguments], cwd=repository, check=True, capture_output=True, timeout=10)  # noqa: S603 - disposable fixture only.
    return git
