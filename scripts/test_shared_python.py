"""Consumer contracts for shared Python inheritance and migration entry points."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import metadata
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[1]


def test_published_supplier_detects_rust_drift_against_the_dotfiles_pin(tmp_path: Path) -> None:
    """The release itself reports the authoritative channel without downloading or repairing tools."""
    for name in ("pyproject.toml", ".python-version", "rust-toolchain.toml"):
        shutil.copy2(REPOSITORY / name, tmp_path)
    pin = tmp_path / "rust-toolchain.toml"
    expected = tomllib.loads(pin.read_text(encoding="utf-8"))["toolchain"]["channel"]
    pin.write_text('[toolchain]\nchannel = "1.0.0"\n', encoding="utf-8")
    command = shutil.which("research-repo-tools")
    assert command is not None
    result = subprocess.run(  # noqa: S603 - installed release and isolated consumer files.
        [command, "--root", str(tmp_path), "toolchain", "check", "--tool", "cargo", "--json"],
        env={**os.environ, "RESEARCH_REPO_TOOLS_HOME": str(tmp_path / "cache")},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 1, result.stderr
    (drift,) = [row for row in json.loads(result.stdout) if row["name"] == "rust-toolchain.toml"]
    assert (drift["actual"], drift["required"], drift["ok"]) == ("1.0.0", expected, False)


@pytest.mark.parametrize("drift", [None, "selector", "requirement"])
def test_shared_baseline_checks_dotfiles_mirrors_without_repair(tmp_path: Path, drift: str | None) -> None:
    for name in ("pyproject.toml", ".python-version"):
        shutil.copy2(REPOSITORY / name, tmp_path)
    if drift == "selector":
        (tmp_path / ".python-version").write_text("3.13\n", encoding="utf-8")
    if drift == "requirement":
        manifest = tmp_path / "pyproject.toml"
        manifest.write_text(
            manifest.read_text().replace(f'requires-python = "{metadata("research-repo-tools")["Requires-Python"]}"', 'requires-python = ">=3.13"')
        )
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    executable = shutil.which("research-repo-tools")
    assert executable is not None
    result = subprocess.run(  # noqa: S603 - public installed CLI and an isolated consumer copy.
        [executable, "--root", str(tmp_path), "toolchain", "python-check"], capture_output=True, text=True, check=False, timeout=30
    )
    assert (result.returncode == 0) == (drift is None), result.stderr
    if drift is not None:
        assert "shared Python drift" in result.stderr
    assert before == {path.name: path.read_bytes() for path in tmp_path.iterdir()}


@pytest.mark.parametrize(("recipe", "mode"), [("shared-python-plan", "--dry-run"), ("shared-python-update", "--apply")])
@pytest.mark.parametrize(("target", "adopt_exit"), [(None, 0), ("0.1.7", 0), (None, 23), ("0.1.7", 23), ("0.3.*", 0)])
def test_migration_bootstraps_target_release_outside_old_environment(tmp_path: Path, recipe: str, mode: str, target: str | None, adopt_exit: int) -> None:
    checkout = tmp_path / "consumer"
    checkout.mkdir()
    shutil.copy2(REPOSITORY / "justfile", checkout)
    shutil.copy2(REPOSITORY / "pyproject.toml", checkout)
    shutil.copy2(REPOSITORY / "dependency-sources.toml", checkout)
    (checkout / "scripts").mkdir()
    shutil.copy2(REPOSITORY / "scripts" / "rrt_release.py", checkout / "scripts")
    canonical = tomllib.loads((checkout / "dependency-sources.toml").read_text(encoding="utf-8"))["sources"]["tooling"]["version"]
    # A future migration must start even with an obsolete selector and no lock/venv.
    (checkout / ".python-version").write_text("3.13\n", encoding="utf-8")
    log = tmp_path / "calls.jsonl"
    body = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with Path({str(log)!r}).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps([name, *args]) + "\\n")
if name == "uvx":
    sys.exit({adopt_exit})
if args[:5] == ["run", "--no-project", "python", "scripts/rrt_release.py", "version"]:
    os.execv(sys.executable, [sys.executable, *args[3:]])
"""
    for name in ("uv", "uvx"):
        launcher = tmp_path / name
        launcher.write_text(body, encoding="utf-8")
        launcher.chmod(0o755)
    just = shutil.which("just")
    assert just is not None
    result = subprocess.run(  # noqa: S603 - real recipe with an isolated noninstalling bootstrap stand-in.
        [just, recipe, *([target] if target is not None else [])],
        cwd=checkout,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    lookup = ["uv", "run", "--no-project", "python", "scripts/rrt_release.py", "version", target or ""]
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    if target == "0.3.*":
        assert result.returncode != 0
        assert "Invalid RRT release version" in result.stderr
        assert calls == [lookup]
        return
    assert (result.returncode == 0) == (adopt_exit == 0), result.stderr
    if adopt_exit:
        assert "exit code 23" in result.stderr
    adoption = [
        "uvx",
        "--no-config",
        "--isolated",
        "--managed-python",
        "--from",
        f"research-repo-tools=={target or canonical}",
        "research-repo-tools",
        "toolchain",
        "adopt",
        mode,
    ]
    expected = [lookup, adoption]
    if mode == "--apply" and adopt_exit == 0:
        sync = ["uv", "run", "--locked", "--only-group", "tooling", "--inexact", "python", "scripts/rrt_release.py", "sync"]
        expected.append([*sync, *(["--version", target] if target is not None else [])])
    assert calls == expected
    assert not (checkout / ".venv").exists()
