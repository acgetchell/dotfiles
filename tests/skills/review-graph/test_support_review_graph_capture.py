"""Temporary Git repositories and capture CLI invocations for scope tests."""

import sys
from typing import cast
lazy import subprocess
lazy from pathlib import Path

from graph_paths import SCRIPTS
from research_repo_tools.process import run_command
from review_graph_results import parse_json_object

_TIMEOUT_SECONDS = 30


def _git(repo: Path, *arguments: str) -> str:
    """Return Git stdout with automatic maintenance disabled for the fixture repository."""
    # Keep the complete object/index mutation oracle independent of asynchronous
    # maintenance started by fixture commits, including inherited Git settings.
    return run_command("git", ("-c", "maintenance.auto=false", "-c", "gc.auto=0", *arguments), cwd=repo, timeout=_TIMEOUT_SECONDS).stdout


def _init_repo(repo: Path) -> None:
    """Initialize the temporary repository with a local commit identity."""
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Review Graph Test")
    _git(repo, "config", "user.email", "review-graph@example.invalid")


def _commit_all(repo: Path) -> None:
    """Commit the fixture tree to give the capture a comparison point."""
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Review Graph Test", "-c", "user.email=review-graph@example.invalid", "commit", "--quiet", "-m", "fixture")


def _capture(repo: Path, mode: str, *arguments: str) -> dict[str, object]:
    """Run the scope CLI and decode its successful JSON response."""
    result = _capture_result(repo, mode, *arguments)
    assert result.returncode == 0, result.stderr
    return cast("dict[str, object]", parse_json_object(result.stdout))


def _capture_result(repo: Path, mode: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Preserve exit status and both output streams for CLI failure assertions."""
    script = SCRIPTS / "capture_scope.py"
    return run_command(sys.executable, (str(script), "--repo", str(repo), "--mode", mode, *arguments), cwd=repo, check=False, timeout=_TIMEOUT_SECONDS)
