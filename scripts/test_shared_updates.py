"""Consumer integration checks for shared updater configuration and recipes."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest
from research_repo_tools.process import run_command

from test_support_tools import executable, tool_bytes

REPOSITORY = Path(__file__).resolve().parents[1]


def test_python_environment_uses_repository_just_pin() -> None:
    just = Path(sys.executable).with_name("just.exe" if sys.platform == "win32" else "just")
    expected = subprocess.run(  # noqa: S603 - the environment's installed Just reads the repository pin.
        [str(just), "--evaluate", "just_version"], cwd=REPOSITORY, check=True, capture_output=True, text=True, timeout=10
    ).stdout.strip()
    assert version("rust-just") == expected
    actual = subprocess.run([str(just), "--version"], check=True, capture_output=True, text=True, timeout=10).stdout.strip()  # noqa: S603
    assert actual == f"just {expected}"


def run_shared(root: Path, action: str) -> subprocess.CompletedProcess[str]:
    """Exercise the installed distribution's supported CLI in a consumer fixture."""
    return run_command("research-repo-tools", ("--root", str(root), "deps", action), cwd=root, timeout=60)


def test_shared_updater_reconciles_dotfiles_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configuration = tomllib.loads((REPOSITORY / "pyproject.toml").read_text())
    mapping = configuration["tool"]["research-repo-tools"]["deps"]["tools"]
    assert configuration["dependency-groups"]["tooling"] == [
        f"markdown-it-py=={version('markdown-it-py')}",
        f"research-repo-tools[python-tools]=={version('research-repo-tools')}",
    ]
    assert mapping == {"cargo_update_version": "cargo-update"}
    sources = tomllib.loads((REPOSITORY / "dependency-sources.toml").read_text())
    assert sources["sources"]["tooling"]["version"] == version("research-repo-tools")
    assert {"include-group": "tooling"} in configuration["dependency-groups"]["dev"]
    # Use the real files so stale mappings or incompatible Just syntax fail here.
    shutil.copy2(REPOSITORY / "pyproject.toml", tmp_path)
    shutil.copy2(REPOSITORY / "justfile", tmp_path)
    inventory = "".join(f"{tool} v1.2.3:\n    {tool}\n" for tool in mapping.values() if tool != "uv")
    cargo = tmp_path / "cargo"
    executable(cargo, output=inventory)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    run_shared(tmp_path, "update-tools")

    just = shutil.which("just")
    assert just is not None
    pins = json.loads(subprocess.run([just, "--dump", "--dump-format", "json"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout)  # noqa: S603
    for pin, tool in mapping.items():
        expected = "1.2.3" if tool != "uv" else subprocess.run(["uv", "--version"], check=True, capture_output=True, text=True).stdout.split()[1]  # noqa: S607
        assert pins["assignments"][pin]["value"] == expected


def _update_stage(call: list[str]) -> str:
    """Identify the release projection separately from the toolchain sync."""
    if call == ["uv", "run", "--locked", "--only-group", "tooling", "--inexact", "python", "scripts/rrt_release.py", "sync"]:
        return "release-sync"
    if "deps" in call:
        return call[call.index("deps") + 1]
    if call[-3:] == ["security", "osv", "uv.lock"]:
        return "osv"
    if "research-repo-tools" in call:
        return call[-1]
    return "brew" if call[0] == "brew" else call[1]


@pytest.mark.parametrize(
    ("overrides", "failure"),
    [(False, None), (True, None), (True, "check-uv"), (True, "sync"), (True, "update-python"), (True, "release-sync"), (True, "osv"), (True, "install-update")],
)
def test_update_orders_managers_and_stops_after_failures(tmp_path: Path, *, overrides: bool, failure: str | None) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copy2(REPOSITORY / "justfile", checkout)
    shutil.copy2(REPOSITORY / "pyproject.toml", checkout)
    (checkout / "bin").mkdir()
    for script in ("setup-profile.sh", "platform-profile.sh"):
        shutil.copy2(REPOSITORY / "bin" / script, checkout / "bin" / script)
    manifest = checkout / "pyproject.toml"
    uv_version = tomllib.loads(manifest.read_text())["tool"]["uv"]["required-version"].removeprefix("==")
    if not overrides:
        # These manager-ordering scenarios need only the pin and no resolver overrides.
        manifest.write_text(f'[tool.uv]\nrequired-version = "=={uv_version}"\n')
    original_manifest = manifest.read_text()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    log = tmp_path / "calls.jsonl"
    major, minor, patch = uv_version.split(".")
    upgraded_uv = f"{major}.{minor}.{int(patch) + 1}"
    # Host managers are stand-ins; execute the real Just recipes, including nested calls.
    for name in ("brew", "uv", "cargo", "cargo-install-update", "uname"):
        executable(binaries / name, "shared_tool", mode="update", log=log, manifest=manifest, failure=failure, old=uv_version, new=upgraded_uv)
    just = shutil.which("just")
    assert just is not None
    environment = {**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}", "RUSTUP_TOOLCHAIN": "stable"}
    result = subprocess.run([just, "update"], cwd=checkout, env=environment, check=False, capture_output=True, text=True, timeout=30)  # noqa: S603
    assert log.is_file(), result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    stages = [_update_stage(call) for call in calls]
    expected = ["check-uv", "brew", "update-uv", "check-uv", "sync", "update-python", "release-sync", "osv", "install-update", "update-tools", "upgrade"]
    if failure is not None:
        expected = expected[: expected.index(failure) + 1]
    assert (result.returncode == 0) == (failure is None), result.stderr
    assert stages == expected
    expected_manifest = original_manifest
    if "update-uv" in stages:
        expected_manifest = expected_manifest.replace(f'required-version = "=={uv_version}"', f'required-version = "=={upgraded_uv}"')
    assert manifest.read_text() == expected_manifest
    if "sync" in stages:
        call = next(call for call in calls if call[-2:] == ["toolchain", "sync"])
        assert call[call.index("--only-group") + 1] == "tooling"
        assert {"--locked", "--inexact"} <= set(call)
    if "update-python" in stages:
        call = next(call for call in calls if "update-python" in call)
        assert call[call.index("deps") :] == ["deps", "update-python", "--all-projects", "--adopt-supplier", "tooling"]
        assert call[call.index("--only-group") + 1] == "tooling"
        assert {"--locked", "--isolated"} <= set(call)
        assert "--inexact" not in call
    if "install-update" in stages:
        assert ["cargo", "install-update", "-a", "--locked"] in calls


@pytest.mark.parametrize("state", ["missing", "broken", "repair-fails"])
def test_cargo_update_repairs_its_updater_before_upgrading_tools(tmp_path: Path, state: str) -> None:
    for name in ("justfile", "pyproject.toml"):
        shutil.copy2(REPOSITORY / name, tmp_path)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (tmp_path / "lib/pkgconfig").mkdir(parents=True)
    site_pkgconfig = tmp_path / "site-pkgconfig"
    log = tmp_path / "cargo-calls.jsonl"
    updater = binaries / "cargo-install-update"
    broken = tool_bytes(status=134)
    repaired = tool_bytes(output="cargo-install-update repaired")
    (binaries / "repaired").write_bytes(repaired)
    (binaries / "repaired").chmod(0o700)
    if state != "missing":
        updater.write_bytes(broken)
        updater.chmod(0o700)
    for name in ("brew", "uv", "cargo"):
        executable(binaries / name, "shared_tool", mode="repair", log=log, state=state)
    just = shutil.which("just")
    assert just is not None
    pin = subprocess.run(  # noqa: S603 - resolve the consumer's actual updater pin.
        [just, "--evaluate", "cargo_update_version"], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=10
    ).stdout.strip()
    (binaries / "just").symlink_to(just)
    result = subprocess.run(  # noqa: S603 - real update recipe with isolated manager stand-ins.
        [just, "update-cargo-tools"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{binaries}{os.pathsep}/usr/bin{os.pathsep}/bin", "PKG_CONFIG_PATH": str(site_pkgconfig)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert log.is_file(), result.stderr
    events = [json.loads(line) for line in log.read_text().splitlines()]
    calls = [event["argv"] for event in events]
    assert events[0]["pkg_config_path"] == str(site_pkgconfig)
    assert calls[0] == ["install", "--locked", "--force", "cargo-update", "--version", pin, "--features", "vendored-openssl"]
    if state == "repair-fails":
        assert result.returncode != 0
        assert len(calls) == 1
        assert updater.read_bytes() == broken
    else:
        assert result.returncode == 0, result.stderr
        assert calls == [calls[0], ["install-update", "-a", "--locked"]]
        assert events[1]["pkg_config_path"] == f"{site_pkgconfig}{os.pathsep}{tmp_path / 'lib/pkgconfig'}"
        assert updater.read_bytes() == repaired
