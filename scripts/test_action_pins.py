"""Exercise the published pin checker through dotfiles' actual offline recipe."""

import os
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from research_repo_tools.just_inspect import inspect_justfile
from research_repo_tools.process import run_command

if TYPE_CHECKING:
    from subprocess import CompletedProcess

REPOSITORY = Path(__file__).resolve().parents[1]


def _consumer(tmp_path: Path) -> Path:
    """Copy the workflows and tooling into a consumer checkout with spaces and Unicode in its path."""
    root = tmp_path / "workflow consumer ü"
    shutil.copytree(REPOSITORY / ".github/workflows", root / ".github/workflows")
    shutil.copy2(REPOSITORY / ".github/action-updates.toml", root / ".github/action-updates.toml")
    for name in ("justfile", "pyproject.toml", "uv.lock"):
        shutil.copy2(REPOSITORY / name, root / name)
    return root


def _check(root: Path) -> CompletedProcess[str]:
    """Run the consumer's recipe offline with the current Python environment and a checkout-local uv cache."""
    return run_command(
        "just",
        ["actions-check"],
        cwd=root,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": sys.prefix, "UV_CACHE_DIR": str(root / ".uv-cache"), "UV_OFFLINE": "1"},
        check=False,
        timeout=30,
    )


def test_published_checker_accepts_current_workflows_without_changing_inputs(tmp_path: Path) -> None:
    root = _consumer(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    result = _check(root)

    assert result.returncode == 0, result.stderr
    assert "Actions pin consistency passed" in result.stdout
    assert "offline, no files changed" in result.stdout
    assert before == {path: path.read_bytes() for path in before}


@pytest.mark.parametrize("workflow", ["ci.yml", "zizmor.yml"])
@pytest.mark.parametrize("field", ["sha", "version"])
def test_partial_workflow_bump_fails_with_locations(tmp_path: Path, workflow: str, field: str) -> None:
    root = _consumer(tmp_path)
    path = root / ".github/workflows" / workflow
    original = path.read_text()
    line = next(line for line in original.splitlines() if "uses: astral-sh/setup-uv@" in line)
    previous = line.split("@", 1)[1].split()[0] if field == "sha" else line.split("#", 1)[1].strip()
    replacement = "1" * 40 if field == "sha" else "v99.0.0"
    changed = original.replace(previous, replacement)
    assert changed != original
    path.write_text(changed)
    before = {item: item.read_bytes() for item in (root / ".github").rglob("*") if item.is_file()}

    result = _check(root)

    assert result.returncode != 0
    assert "inconsistent astral-sh/setup-uv@" in result.stderr
    for name in ("ci.yml", "zizmor.yml"):
        source = root / ".github/workflows" / name
        number = next(number for number, text in enumerate(source.read_text().splitlines(), 1) if "uses: astral-sh/setup-uv@" in text)
        assert f"{source}:{number}:" in result.stderr
    assert "passed" not in result.stdout
    assert before == {item: item.read_bytes() for item in before}


def test_pin_gate_reaches_ci_and_matches_dependabot_scope() -> None:
    recipes = inspect_justfile(REPOSITORY).recipes
    for parent, child in (("ci", "check"), ("check", "_check-policy"), ("_check-policy", "github-actions-check"), ("github-actions-check", "actions-check")):
        assert any(dependency["recipe"] == child for dependency in recipes[parent]["dependencies"])
    scope = run_command("just", ["--evaluate", "actions_inputs"], cwd=REPOSITORY, timeout=30).stdout.strip()
    assert scope == "'.github/workflows'"
    assert not list((REPOSITORY / ".github/actions").rglob("action.y*ml"))
    policy = tomllib.loads((REPOSITORY / ".github/action-updates.toml").read_text())
    assert policy["actions"] == {}
    assert {"actions/checkout", "actions/setup-python", "astral-sh/setup-uv"} <= set(policy["consistency"]["actions"])
    dependabot = yaml.safe_load((REPOSITORY / ".github/dependabot.yml").read_text())
    updates = [update for update in dependabot["updates"] if update["package-ecosystem"] == "github-actions"]
    assert len(updates) == 1
    assert updates[0]["directory"] == "/"
    assert "ignore" not in updates[0]
    ci = yaml.safe_load((REPOSITORY / ".github/workflows/ci.yml").read_text())
    assert any(step.get("run") == ".venv/bin/just ci" for step in ci["jobs"]["verify"]["steps"])
