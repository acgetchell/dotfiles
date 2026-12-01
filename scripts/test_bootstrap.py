"""Exercise bootstrap installation with isolated host-tool stand-ins."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


def write_executable(binaries: Path, name: str, body: str) -> None:
    """Install an executable Bash stub in the fixture's command directory."""
    target = binaries / name
    target.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    target.chmod(0o755)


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
    just_version = (
        subprocess.run(  # noqa: S603 - resolved Just executable and fixed version query.
            [just, "--version"], check=True, capture_output=True, text=True
        )
        .stdout.strip()
        .removeprefix("just ")
    )
    fixture_pins = {"cargo_update_version": "22.1.1", "just_version": just_version}
    source = (repository / "justfile").read_text(encoding="utf-8")
    fixture_lines = []
    for line in source.splitlines():
        name = line.partition(" :=")[0]
        fixture_lines.append(f'{name} := "{fixture_pins[name]}"' if name in fixture_pins else line)
    (checkout / "justfile").write_text("\n".join(fixture_lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("system", ["Linux", "FreeBSD"])
def test_bootstrap_rejects_other_hosts_before_setup(tmp_path: Path, system: str) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    write_executable(binaries, "uname", f'[[ "$1" == -s ]]\nprintf "%s\\n" "{system}"')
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

    # This fixture models macOS host tools, including the bootstrap precondition.
    write_executable(binaries, "uname", '[[ "$1" == -s ]]\nprintf "Darwin\\n"')
    write_executable(
        binaries,
        "git",
        '[[ "$1" == clone && "$2" == --depth=1 && "$3" == https://github.com/ohmyzsh/ohmyzsh.git ]]\nmkdir "$4"\nprintf "installed" > "$4/oh-my-zsh.sh"',
    )
    write_executable(binaries, "brew", 'if [[ "${1:-}" == --prefix ]]; then printf "%s\\n" "$FAKE_PREFIX"; fi')
    write_executable(
        binaries,
        "cargo",
        '[[ -z "${RUSTUP_TOOLCHAIN+x}" && "$PWD/rust-toolchain.toml" -ef "$DOTFILES_DIR/rust-toolchain.toml" ]]\n'
        'if [[ "$*" == --version ]]; then touch "$HOME/cargo-probed"; exit 0; fi\n'
        'printf "%s\\n" "$*" >> "$INSTALL_LOG"\n'
        '[[ "$*" == "install --locked --force cargo-update --version 22.1.1 --features vendored-openssl" ]]\n'
        "printf '#!/bin/bash\\necho cargo-install-update 22.1.1\\n' > \"$FAKE_PREFIX/bin/cargo-install-update\"\n"
        'chmod +x "$FAKE_PREFIX/bin/cargo-install-update"',
    )
    for tool in ("dprint", "rumdl"):
        version = subprocess.run(  # noqa: S603 - resolved Just executable and fixed pin queries.
            [just, "--justfile", str(checkout / "justfile"), "--evaluate", f"{tool}_version"], check=True, capture_output=True, text=True
        ).stdout.strip()
        write_executable(binaries, tool, f"echo {tool} {version}")
    if installed_version is not None:
        write_executable(binaries, "cargo-install-update", f"echo cargo-install-update {installed_version}")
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
            ["/bin/bash", str(repository / "bin" / "bootstrap.sh")], check=False, capture_output=True, text=True, env=environment
        )
        assert result.returncode != 0
        assert "Incomplete Oh My Zsh" in result.stderr
        assert (omz / "custom.txt").read_text(encoding="utf-8") == "preserve"
        assert not install_log.exists()
        return

    for _ in range(2):
        subprocess.run(  # noqa: S603 - repository bootstrap with isolated fake host tools.
            ["/bin/bash", str(repository / "bin" / "bootstrap.sh")], check=True, capture_output=True, text=True, env=environment
        )

    assert (tmp_path / "cargo-probed").is_file()
    if installed_version == "22.1.1":
        assert not install_log.exists()
    else:
        assert install_log.read_text(encoding="utf-8").splitlines() == ["install --locked --force cargo-update --version 22.1.1 --features vendored-openssl"]
    manifest = tmp_path / ".agents" / "skills" / "bootstrap-test" / "SKILL.md"
    assert manifest.is_file()
    assert not manifest.is_symlink()
    assert manifest.resolve() == skill / "SKILL.md"

    assert (omz / "oh-my-zsh.sh").read_text(encoding="utf-8") == ("existing" if omz_state == "installed" else "installed")
    if omz_state == "installed":
        assert (omz / "custom.txt").read_text(encoding="utf-8") == "preserve"
