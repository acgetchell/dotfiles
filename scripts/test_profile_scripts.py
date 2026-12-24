"""Exercise profile repair and syntax checks through real shell entry points."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import profile_doctor
from test_support_tools import executable, rustup_release

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("private_on_path", [False, True])
@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize("state", ["missing", "broken-rustc", "broken-cargo", "old", "malformed", "minimum", "current"])
def test_shell_selects_only_a_usable_private_rust_toolchain(tmp_path: Path, shell: str, state: str, *, private_on_path: bool) -> None:
    prefix = tmp_path / "private prefix"
    private_bin = prefix / "cargo/bin"
    private_bin.mkdir(parents=True)
    site_cargo, site_rust = tmp_path / "site cargo", tmp_path / "site rust"
    (site_cargo / "bin").mkdir(parents=True)
    if state != "missing":
        identity = {"old": "rustc 1.84.1", "malformed": "unrecognized compiler", "minimum": "rustc 1.85.0"}.get(state, "rustc 1.100.0")
        for name, output in (("rustc", identity), ("cargo", "cargo 1.100.0")):
            executable(private_bin / name, probes=tmp_path / "probes", output=output, status=3 if state == "broken-" + name else 0)
    interpreter = shutil.which(shell)
    assert interpreter is not None
    original_path = f"{site_cargo / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin"
    inherited_path = f"{original_path}{os.pathsep}{private_bin}" if private_on_path else original_path
    result = subprocess.run(  # noqa: S603 - real shells with isolated home and Rust stand-ins.
        [interpreter, "-f", "-c", '. "$1"; printf "%s\\n" "$PATH" "$CARGO_HOME" "$RUSTUP_HOME" "$RUSTUP_AUTO_INSTALL"', shell, str(ROOT / "zsh/.dotfiles-env")],
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": inherited_path,
            "DOTFILES_REVIEW_PREFIX": str(prefix),
            "CARGO_HOME": str(site_cargo),
            "RUSTUP_HOME": str(site_rust),
            "RUSTUP_AUTO_INSTALL": "1",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    probes = tmp_path / "probes"
    if state == "missing":
        assert not probes.exists()
    else:
        commands = ["cargo"] if state == "broken-cargo" else ["cargo", "rustc"]
        assert [json.loads(line) for line in probes.read_text().splitlines()] == [
            [name, ["--version"], "0", str(prefix / "cargo"), str(prefix / "rustup")] for name in commands
        ]
    if state in {"minimum", "current"}:
        assert result.stdout.splitlines() == [f"{private_bin}{os.pathsep}{original_path}", str(prefix / "cargo"), str(prefix / "rustup"), "1"]
    else:
        assert result.stdout.splitlines() == [inherited_path, str(site_cargo), str(site_rust), "1"]


@pytest.fixture
def rustup_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_versions: tuple[str, str], failed_probe: str | None) -> None:
    """Use the same local downloads and host commands as the Linux installer tests."""
    tools = tmp_path / "tools"
    tools.mkdir()
    executable(tools / "uname", system="Linux")
    for name in ("rustup", "curl", "sha256sum"):
        executable(tools / name, "linux_tool")
    for name, version in zip(("rustc", "cargo"), site_versions, strict=True):
        executable(tools / name, probes=tmp_path / "probes", output=f"{name} {version} (fixture)", status=3 if failed_probe == name else 0)
    rustup_release(tools)
    monkeypatch.setenv("RELEASES", str(tools))
    monkeypatch.setenv("DOWNLOAD_LOG", str(tmp_path / "downloads"))
    monkeypatch.setenv("TOOL_LOG", str(tmp_path / "commands"))
    monkeypatch.delenv("BLOCK_NETWORK", raising=False)
    monkeypatch.setenv("PATH", str(tools), prepend=os.pathsep)


@pytest.mark.usefixtures("rustup_tools")
@pytest.mark.parametrize(
    ("pin", "site_versions", "failed_probe", "needs_install"),
    [
        ("1.85.0", ("1.85.0", "1.85.0"), None, False),
        ("1.85.0", ("1.85.0", "1.85.0"), "rustc", True),
        ("1.85.0", ("1.85.0", "1.85.0"), "cargo", True),
        ("1.85.1", ("1.85.0", "1.85.1"), None, True),
        ("1.85.1", ("1.85.1", "1.85.0"), None, False),
        ("1.85.1", ("1.85.1", "1.85.1"), None, True),
        ("1.85.0", ("1.85.0", "1.85.1"), None, True),
    ],
)
def test_managed_rust_reuses_or_installs_checkout_pin(
    tmp_path: Path, pin: str, site_versions: tuple[str, str], failed_probe: str | None, *, needs_install: bool
) -> None:
    checkout = tmp_path / "checkout with spaces"
    scripts, profiles = checkout / "bin", checkout / "profiles"
    for directory in (scripts, profiles, checkout / "scripts"):
        directory.mkdir(parents=True)
    shutil.copy2(ROOT / "bin/linux-rust.sh", scripts)
    shutil.copy2(ROOT / "profiles/linux-cloud.env", profiles)
    shutil.copy2(ROOT / "scripts/profile_rust.py", checkout / "scripts")
    (checkout / "rust-toolchain.toml").write_text(f"[toolchain]\nchannel = '{pin}' # test checkout\n", encoding="utf-8")
    marker = tmp_path / "repair"
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603 - real installer with all external tool effects isolated.
        [bash, str(scripts / "linux-rust.sh")],
        env={**os.environ, "DOTFILES_REVIEW_PREFIX": str(tmp_path / "prefix"), "REPAIR_MARKER": str(marker)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line)[:2] for line in (tmp_path / "commands").read_text().splitlines()]
    assert calls == [["rustup", ["run", pin, "cargo", "--version"]]]
    expected = ["rustc"] if failed_probe == "rustc" or site_versions[0] != pin else ["rustc", "cargo"]
    assert [json.loads(line)[:3] for line in (tmp_path / "probes").read_text().splitlines()] == [[name, ["--version"], "0"] for name in expected]
    assert marker.exists() is needs_install
    if needs_install:
        assert json.loads(marker.read_text()) == [
            ["-y", "--no-modify-path", "--profile", "minimal", "--default-toolchain", pin],
            str(tmp_path / "prefix/cargo"),
            str(tmp_path / "prefix/rustup"),
        ]


def test_doctor_checks_interactive_bash_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".bash_profile").write_text('case "$-" in *i*) PATH=/missing-interactive-tools ;; esac\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="Fresh bash"):
        profile_doctor.check_shell("bash", {"git": ""})


def test_doctor_requires_shell_startup_to_expose_managed_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = tmp_path / "managed review tools"
    binaries = prefix / "bin"
    binaries.mkdir(parents=True)
    tool = binaries / "dotfiles-fixture-tool"
    executable(tool, output="fixture-version")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOTFILES_REVIEW_PREFIX", str(prefix))
    monkeypatch.setenv("PATH", str(binaries), prepend=os.pathsep)
    profile = tmp_path / ".bash_profile"
    profile.write_text(":\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Fresh bash"):
        profile_doctor.check_shell("bash", {tool.name: "fixture-version"})

    shutil.copyfile(ROOT / "zsh/.dotfiles-env", tmp_path / ".dotfiles-env")
    profile.write_text('. "$HOME/.dotfiles-env"\n', encoding="utf-8")
    profile_doctor.check_shell("bash", {tool.name: "fixture-version"})


def test_shell_check_detects_syntax_error_after_first_file(tmp_path: Path) -> None:
    for name in ("justfile", "pyproject.toml"):
        shutil.copy2(ROOT / name, tmp_path)
    for directory in ("bin", "bash", "zsh"):
        (tmp_path / directory).mkdir()
    for name in ("bin/a.sh", "bash/.bashrc", "bash/.bash_profile", "zsh/.dotfiles-env"):
        (tmp_path / name).write_text(":\n")
    broken = tmp_path / "bin/z.sh"
    broken.write_text("if true; then\n")
    just = shutil.which("just")
    assert just is not None
    result = subprocess.run([just, "shell-check"], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode != 0
    assert "bin/z.sh" in result.stderr
    broken.write_text(":\n")
    result = subprocess.run([just, "shell-check"], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603
    assert result.returncode == 0, result.stderr
