"""Test bootstrap and workflow consumers of repository tool-version pins."""

import shutil
import subprocess
from pathlib import Path
from shutil import which

import pytest
import yaml
from research_repo_tools import config, toolchain_config
from research_repo_tools.just_inspect import dry_run

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RESOLVER = REPOSITORY_ROOT / "bin" / "resolve-just-version.sh"
BASH = "/bin/bash"
JUST = which("just")


def resolve(path: Path) -> subprocess.CompletedProcess[str]:
    """Run the resolver against one candidate justfile."""
    return subprocess.run([BASH, str(RESOLVER), str(path)], check=False, capture_output=True, text=True)  # noqa: S603


def test_repository_pin_matches_just_evaluation() -> None:
    assert JUST is not None
    expected = subprocess.run(  # noqa: S603
        [JUST, "--justfile", str(REPOSITORY_ROOT / "justfile"), "--evaluate", "just_version"], check=True, capture_output=True, text=True
    ).stdout.strip()

    result = resolve(REPOSITORY_ROOT / "justfile")

    assert result.returncode == 0
    assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ('just_version := "1.58.0"', "1.58.0"),
        ("  just_version  :=  '2.3.4'  # bootstrap pin", "2.3.4"),
        ("just_version := 5.6.7", "5.6.7"),
        ('just_version := "2.0.0-rc.1+build.2"', "2.0.0-rc.1+build.2"),
    ],
)
def test_supported_declaration_forms(tmp_path: Path, declaration: str, expected: str) -> None:
    candidate = tmp_path / "justfile"
    candidate.write_text(f'other := "ignored"\n{declaration}\n', encoding="utf-8")

    result = resolve(candidate)

    assert result.returncode == 0
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("declaration", ["", 'just_version := ""', 'just_version := "latest"'])
def test_missing_or_invalid_pin_fails(tmp_path: Path, declaration: str) -> None:
    candidate = tmp_path / "justfile"
    candidate.write_text(f"{declaration}\n", encoding="utf-8")

    result = resolve(candidate)

    assert result.returncode == 1
    assert "Invalid or missing just_version" in result.stderr


@pytest.mark.parametrize("version", ["1.2.3", "2.0.0-rc.1+build.2", "latest"])
def test_managed_formatter_pins_require_stable_releases(tmp_path: Path, version: str) -> None:
    """RRT release assets require stable X.Y.Z, while Cargo bootstrap accepts SemVer."""
    for name in ("pyproject.toml", ".python-version"):
        shutil.copy2(REPOSITORY_ROOT / name, tmp_path)
    manifest = tmp_path / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    for tool in ("dprint", "rumdl"):
        pin = config.load(root=tmp_path).toolchain.binaries[tool]
        text = text.replace(f'{tool} = "{pin}"', f'{tool} = "{version}"')
    manifest.write_text(text, encoding="utf-8")
    if version == "1.2.3":
        plan = toolchain_config.load(config.load(root=tmp_path))
        assert {tool.name: tool.version for tool in plan.binaries if tool.name in {"dprint", "rumdl"}} == {"dprint": version, "rumdl": version}
    else:
        with pytest.raises(ValueError, match="stable"):
            toolchain_config.load(config.load(root=tmp_path))


def test_ci_uses_locked_just_and_isolates_authenticated_binary_setup() -> None:
    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/ci.yml").read_text())
    for name in ("verify", "validation-timing"):
        steps = workflow["jobs"][name]["steps"]
        (setup,) = [step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")]
        assert setup["with"]["version-file"] == "pyproject.toml"
        assert not any("cache-cargo-install-action" in step.get("uses", "") for step in steps)
    verify = workflow["jobs"]["verify"]
    assert "GITHUB_TOKEN" not in workflow.get("env", {})
    assert "GITHUB_TOKEN" not in verify.get("env", {})
    steps = verify["steps"]
    commands = [step["run"] for step in steps if "run" in step]
    binary_setup = ".venv/bin/just tools-sync-binaries"
    (authenticated,) = [step for step in steps if "GITHUB_TOKEN" in step.get("env", {})]
    assert authenticated["run"] == binary_setup
    assert authenticated["env"].get("GITHUB_TOKEN") == "${{ github.token }}"
    assert commands.index("uv sync --locked --group dev") < commands.index(binary_setup) < commands.index(".venv/bin/just security")
    assert ".venv/bin/just tools-sync --tool cargo\n.venv/bin/just tools-export --tool cargo\n" in commands
    launch = dry_run(REPOSITORY_ROOT, "tools-sync-binaries").stderr
    assert "uv run --locked --no-sync --no-python-downloads python -I -X utf8 -m research_repo_tools toolchain sync-binaries" in launch
    timing = workflow["jobs"]["validation-timing"]["steps"]
    assert any(step.get("run") == "uv run --locked --isolated --only-group tooling just test-validation-timing" for step in timing)
