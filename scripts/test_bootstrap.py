"""Exercise bootstrap installation with isolated host-tool stand-ins."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from research_repo_tools.tool_pins import update_text

from test_support_tools import executable


def prepare_legacy_skill(tmp_path: Path, skill: Path) -> None:
    """Populate a legacy skill directory with cached bytecode for the bootstrap migration."""
    legacy = tmp_path / ".agents" / "skills" / "bootstrap-test"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").symlink_to(os.path.relpath(skill / "SKILL.md", legacy))
    (legacy / "__pycache__").mkdir()
    (legacy / "__pycache__" / "old.pyc").write_bytes(b"bytecode")


def prepare_omz(tmp_path: Path, omz_state: str) -> Path:
    """Construct the requested Oh My Zsh installation state below the fixture home."""
    omz = tmp_path / ".oh-my-zsh"
    if omz_state != "missing":
        omz.mkdir()
        (omz / "custom.txt").write_text("preserve", encoding="utf-8")
    if omz_state == "installed":
        (omz / "oh-my-zsh.sh").write_text("existing", encoding="utf-8")

    return omz


def write_bootstrap_justfile(repository: Path, checkout: Path, just: str) -> None:
    """Copy the repository recipes with tool versions pinned to the fixture environment."""
    version = subprocess.run([just, "--version"], check=True, capture_output=True, text=True, timeout=10).stdout  # noqa: S603 - resolved fixture executable.
    tools = {"cargo-update": "22.1.1", "just": version.strip().removeprefix("just ")}
    source = (repository / "justfile").read_text(encoding="utf-8")
    pinned, _changes = update_text(source, tools, {"cargo_update_version": "cargo-update", "just_version": "just"})
    (checkout / "justfile").write_text(pinned, encoding="utf-8")


@pytest.mark.parametrize("system", ["Linux", "FreeBSD", "Darwin"])
def test_bootstrap_rejects_other_hosts_before_setup(tmp_path: Path, system: str) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    executable(binaries / "uname", system=system, machine="x86_64")
    repository = Path(__file__).resolve().parents[1]
    environment = {"PATH": f"{binaries}:/usr/bin:/bin", "HOME": str(tmp_path), "DOTFILES_DIR": str(tmp_path / "absent checkout")}
    # Rosetta can create its own HOME/.cache before Bash executes any script.
    subprocess.run(["/bin/bash", "-c", ":"], env=environment, check=True, capture_output=True, timeout=10)
    before = set(tmp_path.rglob("*"))
    result = subprocess.run(  # noqa: S603 - isolated platform rejection before any installer effects.
        ["/bin/bash", str(repository / "bin/bootstrap.sh")], env=environment, check=False, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "macOS bootstrap requires Darwin" in result.stderr
    assert set(tmp_path.rglob("*")) == before


def test_macos_profile_rejects_unsupported_architecture_before_setup(tmp_path: Path) -> None:
    executable(tmp_path / "uname", system="Darwin", machine="x86_64")
    script = Path(__file__).resolve().parents[1] / "bin/setup-profile.sh"
    result = subprocess.run(  # noqa: S603 - run the actual read-only profile selector.
        ["/bin/bash", str(script), "macos", "invalid-mode"],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "Darwin/x86_64" in result.stderr
    assert "Unknown operation" not in result.stderr


def _macos_tools(binaries: Path, installed_version: str | None) -> None:
    """Model macOS host tools and capture their calls for the parent test."""
    executable(binaries / "uname", system="Darwin", machine="arm64")
    executable(binaries / "updated", output="cargo-install-update 22.1.1")
    for name in ("git", "brew", "cargo"):
        executable(binaries / name, "bootstrap_tool")
    if installed_version is not None:
        executable(binaries / "cargo-install-update", output=f"cargo-install-update {installed_version}")


@pytest.mark.parametrize(
    ("installed_version", "omz_state"),
    [
        (None, "missing"),
        (None, "installed"),
        ("1.0.0", "missing"),
        ("1.0.0", "installed"),
        ("1.0.0", "incomplete"),
        ("22.1.1", "missing"),
        ("22.1.1", "installed"),
    ],
)
def test_bootstrap_installs_updater_by_package_and_checks_its_executable(tmp_path: Path, installed_version: str | None, omz_state: str) -> None:
    """Simulate the package and installation states in a temporary home and verify that bootstrap preserves existing customizations."""
    repository = Path(__file__).resolve().parents[1]
    checkout = tmp_path / "dotfiles"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (checkout / "bin").mkdir(parents=True)
    for name in ("bin/resolve-just-version.sh", "bin/restow-agents.sh", "pyproject.toml", "rust-toolchain.toml"):
        shutil.copy2(repository / name, checkout / name)
    just = shutil.which("just")
    assert just is not None
    write_bootstrap_justfile(repository, checkout, just)
    (binaries / "just").symlink_to(just)
    stow = shutil.which("stow")
    assert stow is not None
    (binaries / "stow").symlink_to(stow)
    skill = checkout / "agents" / ".agents" / "skills" / "bootstrap-test"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: bootstrap-test\ndescription: Test fresh-machine skill provisioning.\n---\n", encoding="utf-8")
    prepare_legacy_skill(tmp_path, skill)
    install_log = tmp_path / "installs"
    omz = prepare_omz(tmp_path, omz_state)

    _macos_tools(binaries, installed_version)
    environment = {
        **os.environ,
        "PATH": f"{binaries}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DOTFILES_DIR": str(checkout),
        "FAKE_PREFIX": str(tmp_path),
        "INSTALL_LOG": str(install_log),
        "RUSTUP_TOOLCHAIN": "stable",
    }

    if omz_state == "incomplete":
        result = subprocess.run(  # noqa: S603 - isolated bootstrap fixture.
            ["/bin/bash", str(repository / "bin" / "bootstrap.sh")], check=False, capture_output=True, text=True, env=environment, timeout=30
        )
        assert result.returncode != 0
        assert "Incomplete Oh My Zsh" in result.stderr
        assert (omz / "custom.txt").read_text(encoding="utf-8") == "preserve"
        assert not install_log.exists()
        return

    for _ in range(2):
        subprocess.run(  # noqa: S603 - repository bootstrap with isolated fake host tools.
            ["/bin/bash", str(repository / "bin" / "bootstrap.sh")], check=True, capture_output=True, text=True, env=environment, timeout=30
        )

    expected = [["--version"]]
    if installed_version != "22.1.1":
        expected.append(["install", "--locked", "--force", "cargo-update", "--version", "22.1.1", "--features", "vendored-openssl"])
    expected.append(["--version"])
    assert [json.loads(line) for line in install_log.read_text().splitlines()] == [[args, None, str(checkout.resolve())] for args in expected]
    clone = tmp_path / "clone.json"
    if omz_state == "missing":
        assert json.loads(clone.read_text()) == ["clone", "--depth=1", "https://github.com/ohmyzsh/ohmyzsh.git", str(omz)]
    else:
        assert not clone.exists()
    manifest = tmp_path / ".agents" / "skills" / "bootstrap-test" / "SKILL.md"
    assert manifest.is_file()
    assert not manifest.is_symlink()
    assert manifest.resolve() == skill / "SKILL.md"

    assert (omz / "oh-my-zsh.sh").read_text(encoding="utf-8") == ("existing" if omz_state == "installed" else "installed")
    if omz_state == "installed":
        assert (omz / "custom.txt").read_text(encoding="utf-8") == "preserve"
