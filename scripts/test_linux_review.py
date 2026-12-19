"""Exercise user-space provisioning boundaries without claiming native Linux evidence."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import NamedTuple

import pytest
from research_repo_tools.tool_pins import pin_assignment

import linux_review
from skills_install import uv_pin
from test_support_tools import executable, rustup_installer, tool_bytes

REPOSITORY = Path(__file__).resolve().parents[1]
RUST_PIN = tomllib.loads((REPOSITORY / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]


def test_timing_launcher_binds_exact_bytes_and_preserves_exit(tmp_path: Path) -> None:
    argv = [sys.executable, "-c", "raise SystemExit(17)", "a path with spaces", "λ"]
    assert linux_review.run_timed(argv, tmp_path) == 17
    launch = tmp_path / "launch.json"
    before = launch.read_bytes()
    assert json.loads(before)["argv"] == argv
    started, finished = map(json.loads, (tmp_path / "timing.jsonl").read_bytes().splitlines())
    assert started["argv"] == argv
    assert finished["exit_code"] == 17
    with pytest.raises(FileExistsError):
        linux_review.run_timed(argv, tmp_path)
    assert launch.read_bytes() == before


def release_fixture(directory: Path, asset: str, member: str, body: str, sums: str) -> None:
    """Create real tar/zip bytes and their published checksum stand-ins."""
    content = tool_bytes(body)
    path = directory / asset
    if asset.endswith(".zip"):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(member, content)
    else:
        with tarfile.open(path, "w:gz") as archive:
            info = tarfile.TarInfo(member)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    (directory / sums).write_text(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {asset}\n")


@pytest.fixture
def linux_boundary(tmp_path: Path) -> dict[str, str]:
    return _linux_boundary(tmp_path)


def _observe_tool(name: str) -> str:
    """Capture real probe arguments and directory choices before the process exits."""
    return f"""import json
temp = os.environ.get("JUST_TEMPDIR", "")
with open(os.environ["TOOL_LOG"], "a") as log:
    print(json.dumps([{name!r}, args, os.getenv("UV_PROJECT_ENVIRONMENT"), temp, bool(temp) and Path(temp).is_dir(), os.getenv("UV_PYTHON")]), file=log)
"""


def _linux_boundary(tmp_path: Path) -> dict[str, str]:
    """Provide fake host identity and transport with real archive bytes and computed checksums."""
    binaries = tmp_path / "base"
    releases = tmp_path / "releases"
    binaries.mkdir()
    releases.mkdir()
    # GNU tar invokes gzip through PATH when reading compressed release archives.
    for name in ("git", "bash", "env", "tar", "gzip", "unzip", "sed", "head", "awk", "mkdir", "mktemp", "chmod", "cp", "mv", "rm", "dirname"):
        tool = shutil.which(name)
        assert tool is not None
        (binaries / name).symlink_to(tool)
    # macOS need not install GNU coreutils to exercise the Linux boundary fixture.
    executable(binaries / "sha256sum", "import hashlib\nprint(hashlib.sha256(Path(args[0]).read_bytes()).hexdigest(), args[0])")
    executable(binaries / "uname", 'print({"-s": "Linux", "-m": "x86_64"}[args[0]])')
    executable(binaries / "getconf", 'print(os.environ.get("FAKE_LIBC", "glibc 2.39"))')
    (binaries / "python3").symlink_to(sys.executable)
    for name in ("zsh", "stow", "jq"):
        executable(binaries / name, f"print('{name} fixture')")
    executable(binaries / "rustup", _observe_tool("rustup") + 'print("cargo 1.85.0 (fixture)")')
    executable(binaries / "cargo", 'print("cargo 1.85.0 (fixture)")')
    executable(binaries / "rustc", f'print("rustc {RUST_PIN} (fixture)")')
    installer = releases / "rustup-init"
    installer.write_bytes(rustup_installer())
    (releases / "rustup-init.sha256").write_text(hashlib.sha256(installer.read_bytes()).hexdigest(), encoding="ascii")
    scanner_bin = tmp_path / "install/venv/bin"
    scanner_bin.mkdir(parents=True)
    packages = tomllib.loads((REPOSITORY / "uv.lock").read_text())["package"]
    scanner_version = next(package["version"] for package in packages if package["name"] == "semgrep")
    scanner_observation = {"python_executable": str(scanner_bin / "python"), "python_version": "3.15.9", "semgrep_version": scanner_version}
    executable(scanner_bin / "python", f"print({json.dumps(scanner_observation)!r})")
    executable(scanner_bin / "semgrep", f"print('semgrep {scanner_version}')")
    executable(
        binaries / "curl",
        """import shutil
if os.environ.get("BLOCK_NETWORK") == "1":
    sys.exit(7)
asset = Path(args[-3]).name
with open(os.environ["DOWNLOAD_LOG"], "a") as log:
    print(asset, file=log)
shutil.copyfile(Path(os.environ["RELEASES"], asset), args[-1])""",
    )
    justfile = (REPOSITORY / "justfile").read_text(encoding="utf-8")
    pins = {name: pin_assignment(justfile, f"{name}_version")["version"] for name in ("just", "dprint", "rumdl")}
    pins["uv"] = uv_pin(REPOSITORY, "Linux fixture")
    uv_asset = "uv-x86_64-unknown-linux-gnu.tar.gz"
    uv_body = f"""if args == ["--version"]:
    print("uv {pins["uv"]}")
    sys.exit()
{_observe_tool("uv")}
if args[0] == "run":
    os.environ["PATH"] = os.environ["UV_PROJECT_ENVIRONMENT"] + "/bin:" + os.environ["PATH"]
    python = {sys.executable!r}
    script = "scripts/linux_review.py"
    os.execv(python, [python, script, *args[args.index(script) + 1:]])"""
    release_fixture(releases, uv_asset, "uv-x86_64-unknown-linux-gnu/uv", uv_body, uv_asset + ".sha256")
    just_body = f"""pins = {pins!r}
if args == ["--version"]:
    print("just", pins["just"])
    sys.exit()
if args[0] == "--evaluate":
    print(pins[args[1].removesuffix("_version")])
    sys.exit()
{_observe_tool("just")}
if args == ["yaml-fmt-check"]:
    sys.exit(int(os.environ.get("PLUGIN_CHECK_EXIT_CODE", 0)))"""
    release_fixture(releases, f"just-{pins['just']}-x86_64-unknown-linux-musl.tar.gz", "just", just_body, "SHA256SUMS")
    release_fixture(releases, "dprint-x86_64-unknown-linux-gnu.zip", "dprint", f'print("dprint {pins["dprint"]}")', "SHASUMS256.txt")
    rumdl_asset = f"rumdl-v{pins['rumdl']}-x86_64-unknown-linux-gnu.tar.gz"
    release_fixture(releases, rumdl_asset, "rumdl", f'print("rumdl {pins["rumdl"]}")', rumdl_asset + ".sha256")
    return {
        **os.environ,
        "PATH": str(binaries),
        "DOTFILES_REVIEW_PREFIX": str(tmp_path / "install"),
        "DOTFILES_REVIEW_CACHE": str(tmp_path / "cache"),
        "DOTFILES_REVIEW_TMP": str(tmp_path / "tmp"),
        "DOTFILES_REVIEW_ARTIFACTS": str(tmp_path / "artifacts"),
        "DOTFILES_REVIEW_SKILLS_DIR": str(tmp_path / "skills"),
        "RELEASES": str(releases),
        "DOWNLOAD_LOG": str(tmp_path / "downloads"),
        "TOOL_LOG": str(tmp_path / "observations"),
    }


def run_installer(environment: dict[str, str], mode: str = "setup") -> subprocess.CompletedProcess[str]:
    """Run the real installer against the isolated host boundary."""
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", str(REPOSITORY / "bin/linux-review.sh"), mode], env=environment, capture_output=True, text=True, check=False, timeout=30
    )

    _check_tool_calls(environment)
    return result


class ToolCall(NamedTuple):
    name: str
    args: list[str]
    venv: str | None
    temp: str
    temp_exists: bool
    selector: str | None


def _tool_calls(environment: dict[str, str]) -> list[ToolCall]:
    log = Path(environment["TOOL_LOG"])
    return [ToolCall(*json.loads(line)) for line in log.read_text().splitlines()] if log.exists() else []


def _check_tool_calls(environment: dict[str, str]) -> None:
    """Check child observations even on expected failure paths."""
    prefix = Path(environment["DOTFILES_REVIEW_PREFIX"])
    for call in _tool_calls(environment):
        if call.name == "rustup":
            assert call.args == ["run", RUST_PIN, "cargo", "--version"]
        elif call.name == "just":
            assert Path(call.temp).is_relative_to(prefix)
            assert call.temp_exists
        else:
            assert call.name == "uv"
            assert call.venv == str(prefix / "venv")
            if call.args[0] == "run":
                start = call.args.index("python")
                assert all(arg.startswith("--") for arg in call.args[1:start])
                assert call.args[start + 1] == "scripts/linux_review.py"


def test_fresh_setup_and_rerun_use_pins_custom_storage_and_no_shell_changes(linux_boundary: dict[str, str]) -> None:
    for _ in range(2):
        result = run_installer(linux_boundary)
        assert result.returncode == 0, result.stderr
    assert len(Path(linux_boundary["DOWNLOAD_LOG"]).read_text().splitlines()) == 8
    assert {path.name for path in (Path(linux_boundary["DOTFILES_REVIEW_PREFIX"]) / "bin").iterdir()} == {"uv", "just", "dprint", "rumdl"}
    calls = [" ".join(call.args) for call in _tool_calls(linux_boundary)]
    assert calls.count("python-sync") == 2
    assert all("--project tooling/semgrep" not in command for command in calls)
    assert "run --locked --no-sync python scripts/linux_review.py setup" in calls
    assert "yaml-fmt-check" in calls
    reports = list(Path(linux_boundary["DOTFILES_REVIEW_ARTIFACTS"]).glob("setup-*/environment.json"))
    assert len(reports) == 2
    assert all(json.loads(path.read_text())["status"] == "passed" for path in reports)


def test_uv_environment_does_not_shadow_provisioned_tools(linux_boundary: dict[str, str]) -> None:
    prefix = Path(linux_boundary["DOTFILES_REVIEW_PREFIX"])
    venv_bin = prefix / "venv/bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    executable(venv_bin / "just", "print('just 0.0.0')")
    for mode in ("setup", "check"):
        result = run_installer(linux_boundary, mode)
        assert result.returncode == 0, result.stderr
        report_path = next(Path(linux_boundary["DOTFILES_REVIEW_ARTIFACTS"]).glob(f"{mode}-*/environment.json"))
        report = json.loads(report_path.read_text())
        assert report["status"] == "passed"
        assert report["tools"]["just"]["executable"] == str(prefix / "bin/just")
    assert any(call.name == "just" and call.args == ["ci"] for call in _tool_calls(linux_boundary))


def test_root_python_selector_is_shared_by_tooling_and_scanner(linux_boundary: dict[str, str]) -> None:
    """Site Python selection reaches the single locked tooling environment."""
    root_python = "/site modules/python 3.15/bin/python"
    linux_boundary["UV_PYTHON"] = root_python
    for mode in ("setup", "check"):
        result = run_installer(linux_boundary, mode)
        assert result.returncode == 0, result.stderr
    observations = [call for call in _tool_calls(linux_boundary) if call.name == "uv"]
    assert any("--check" in call.args for call in observations)
    assert all("--project tooling/semgrep" not in " ".join(call.args) for call in observations)
    assert all(call.selector == root_python for call in observations)


def test_pinned_site_module_without_rustup(linux_boundary: dict[str, str], tmp_path: Path) -> None:
    """A site compiler and its bundled Cargo work for setup and offline inventory."""
    tools = Path(linux_boundary["PATH"])
    (tools / "rustup").unlink()
    sysroot = tmp_path / "site module"
    (sysroot / "bin").mkdir(parents=True)
    shutil.copy2(tools / "cargo", sysroot / "bin/cargo")
    executable(tools / "rustc", f'print({str(sysroot)!r} if args == ["--print", "sysroot"] else "rustc {RUST_PIN} (site)")')
    setup = run_installer(linux_boundary)
    assert setup.returncode == 0, setup.stderr
    assert "rustup-init" not in Path(linux_boundary["DOWNLOAD_LOG"]).read_text().splitlines()
    linux_boundary["BLOCK_NETWORK"] = "1"
    check = run_installer(linux_boundary, "check")
    assert check.returncode == 0, check.stderr
    report = next(Path(linux_boundary["DOTFILES_REVIEW_ARTIFACTS"]).glob("check-*/environment.json"))
    assert json.loads(report.read_text())["tools"]["cargo"]["pin_matches"]
    executable(tools / "cargo", 'print("cargo 1.60.0 (unrelated)")')
    assert run_installer(linux_boundary, "check").returncode == 2


@pytest.fixture(scope="module")
def installed_linux_tools(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Run setup once per worker for offline checks of the provisioned tools."""
    root = tmp_path_factory.mktemp("installed-linux-tools")
    result = run_installer(_linux_boundary(root))
    assert result.returncode == 0, result.stderr
    return root


@pytest.fixture
def offline_boundary(linux_boundary: dict[str, str], installed_linux_tools: Path) -> dict[str, str]:
    """Give each offline probe its own tools, skill links, logs and report directory."""
    prefix = Path(linux_boundary["DOTFILES_REVIEW_PREFIX"])
    shutil.copytree(installed_linux_tools / "install/bin", prefix / "bin")
    shutil.copytree(installed_linux_tools / "skills", linux_boundary["DOTFILES_REVIEW_SKILLS_DIR"], symlinks=True)
    (prefix / "recipe-tmp").mkdir()
    linux_boundary.update(JUST_TEMPDIR=str(prefix / "recipe-tmp"), UV_PROJECT_ENVIRONMENT=str(prefix / "venv"))
    return linux_boundary


@pytest.mark.parametrize("tool", ["rustc", "cargo"])
def test_setup_installs_missing_rust_tool(linux_boundary: dict[str, str], tool: str) -> None:
    (Path(linux_boundary["PATH"]) / tool).unlink()
    result = run_installer(linux_boundary)
    assert result.returncode == 0, result.stderr
    assert (Path(linux_boundary["DOTFILES_REVIEW_PREFIX"]) / "cargo/bin" / tool).is_file()
    assert "rustup-init" in Path(linux_boundary["DOWNLOAD_LOG"]).read_text().splitlines()
    assert run_installer(linux_boundary, "check").returncode == 0


RUST_PROBES = [
    ("rustc 1.84.1 (old fixture)", 0, False),
    (f"rustc {RUST_PIN} (fixture)", 0, True),
    (f"rustc {RUST_PIN}-beta.1 (fixture)", 0, False),
    (f"rustc {RUST_PIN}-nightly (fixture)", 0, False),
    ("rustc 1.85.0 (fixture)", 0, False),
    ("rustc 1.84.0-nightly (old fixture)", 0, False),
    ("rustc 2.0.0 (fixture)", 0, False),
    ("rustc unknown", 0, False),
    ("rustc 1.85.0oops", 0, False),
    pytest.param(f"rustc {RUST_PIN} (fixture)", 7, False, id="failed_probe"),
]


@pytest.mark.parametrize(("identity", "compiler_exit", "supported"), RUST_PROBES)
def test_setup_repairs_unsupported_compiler(linux_boundary: dict[str, str], identity: str, compiler_exit: int, *, supported: bool) -> None:
    executable(Path(linux_boundary["PATH"]) / "rustc", f"print({identity!r})\nsys.exit({compiler_exit})")
    result = run_installer(linux_boundary)
    assert result.returncode == 0, result.stderr
    downloads = Path(linux_boundary["DOWNLOAD_LOG"]).read_text().splitlines()
    assert ("rustup-init" in downloads) is not supported


@pytest.mark.parametrize("mode", ["check", "direct-check"])
@pytest.mark.parametrize(
    ("identity", "compiler_exit", "supported"),
    [*RUST_PROBES, pytest.param("rustc", None, False, id="missing-rustc"), pytest.param("cargo", None, False, id="missing-cargo")],
)
def test_rust_pin_is_checked_before_work(offline_boundary: dict[str, str], mode: str, identity: str, compiler_exit: int | None, *, supported: bool) -> None:
    tools = Path(offline_boundary["PATH"])
    if compiler_exit is None:
        (tools / identity).unlink()
    else:
        executable(tools / "rustc", f"print({identity!r})\nsys.exit({compiler_exit})")
    if mode == "check":
        result = run_installer(offline_boundary, "check")
    else:
        result = subprocess.run(  # noqa: S603 - real launcher with isolated host tools and artifact storage.
            [sys.executable, str(REPOSITORY / "scripts/linux_review.py"), "check"],
            env=offline_boundary,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        _check_tool_calls(offline_boundary)
    assert not Path(offline_boundary["DOWNLOAD_LOG"]).exists()
    if supported:
        assert result.returncode == 0, result.stderr
        assert any(call.name == "just" and call.args == ["ci"] for call in _tool_calls(offline_boundary))
        return
    assert result.returncode == 2, result.stderr
    assert all(call.name == "rustup" for call in _tool_calls(offline_boundary))
    if mode == "check":
        assert f"Expected rustc {RUST_PIN} and cargo 1.85.0 (fixture)" in result.stderr
        assert "setup complete" not in result.stdout
    else:
        tool = identity if compiler_exit is None else "rustc"
        assert tool in result.stderr
        (report_path,) = Path(offline_boundary["DOTFILES_REVIEW_ARTIFACTS"]).glob("check-*/environment.json")
        report = json.loads(report_path.read_text())
        assert report["status"] == "unavailable"
        assert tool in report["diagnostic"]
        assert not report["tools"][tool]["pin_matches"]
        assert report["tools"][tool]["available"] is (compiler_exit == 0)
        assert not (report_path.parent / "launch.json").exists()


def test_artifact_root_collision_preserves_file_and_reports_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI should diagnose an unusable artifact path without leaking its contents or location."""
    root = tmp_path / "private-marker"
    root.write_bytes(b"preserve")
    monkeypatch.setenv("DOTFILES_REVIEW_ARTIFACTS", str(root))

    assert linux_review.main(["check"]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "DOTFILES_REVIEW_ARTIFACTS" in captured.err
    assert "private-marker" not in captured.err
    assert root.read_bytes() == b"preserve"


@pytest.mark.parametrize("collision", ["directory", "symlink"])
def test_report_write_failure_does_not_announce_a_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], collision: str
) -> None:
    """Report the publication failure even when the tool check has already failed."""
    monkeypatch.setenv("DOTFILES_REVIEW_ARTIFACTS", str(tmp_path))

    existing = tmp_path / "existing"
    existing.write_bytes(b"preserve")

    def unavailable_inventory() -> None:
        receipt = next(tmp_path.glob("check-*")) / "environment.json"
        if collision == "directory":
            receipt.mkdir()
        else:
            receipt.symlink_to(existing)
        msg = "missing required tool"
        raise ValueError(msg)

    monkeypatch.setattr(linux_review, "inventory", unavailable_inventory)
    assert linux_review.main(["check"]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "missing required tool" in captured.err
    assert "environment.json" in captured.err
    assert str(tmp_path) not in captured.err
    assert existing.read_bytes() == b"preserve"


@pytest.mark.parametrize("existing_path", [None, ""])
def test_missing_path_does_not_add_current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_path: str | None) -> None:
    monkeypatch.chdir(tmp_path)
    executable(tmp_path / "untrusted-tool", "sys.exit(0)")
    prefix = tmp_path / "install"
    monkeypatch.setenv("DOTFILES_REVIEW_PREFIX", str(prefix))
    monkeypatch.setenv("DOTFILES_REVIEW_ARTIFACTS", str(tmp_path / "artifacts"))
    if existing_path is None:
        monkeypatch.delenv("PATH", raising=False)
    else:
        monkeypatch.setenv("PATH", existing_path)
    assert linux_review.main(["check"]) == 2
    assert os.environ["PATH"] == str(prefix / "bin")
    assert shutil.which("untrusted-tool") is None
    assert linux_review.main(["check"]) == 2
    assert os.environ["PATH"] == str(prefix / "bin")


@pytest.mark.parametrize("caller_limit_kib", [None, 32768])
@pytest.mark.parametrize("environment_spelling", ["default", "alias", "canonical-alias"])
def test_executor_keeps_scanner_stack_finite_and_respects_caller_limit(
    linux_boundary: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller_limit_kib: int | None, environment_spelling: str
) -> None:
    """Exercise the real pinned scanner's preexec policy inside the installer boundary."""
    # Read the actual parent environment before the simulated installer replaces
    # its prefix. Its fake uv deliberately does not provision a second scanner.
    expected_environment = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", REPOSITORY / ".venv"))
    scanner_target = expected_environment
    alias_target = None
    if environment_spelling != "default":
        alias = tmp_path / "scanner environment"
        alias.symlink_to(expected_environment, target_is_directory=True)
        alias_target = alias.readlink()
        expected_environment = alias
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(alias))
    setup = run_installer(linux_boundary)
    assert setup.returncode == 0, setup.stderr
    executable_observation = "sys.executable"
    if environment_spelling == "canonical-alias":
        # Model macOS spelling on any POSIX host without resolving the venv's
        # interpreter symlink out of the scanner environment itself.
        executable_observation = "str(Path(sys.executable).parent.parent.resolve() / 'bin' / Path(sys.executable).name)"
    probe = (
        "import json, resource, sys; from pathlib import Path; from semgrep.core_runner import setrlimits_preexec_fn; "
        "before = resource.getrlimit(resource.RLIMIT_STACK); setrlimits_preexec_fn(); "
        "print(json.dumps({'before': before, 'after': resource.getrlimit(resource.RLIMIT_STACK), "
        f"'infinity': resource.RLIM_INFINITY, 'executable': {executable_observation}}}))"
    )
    scanner_python = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", REPOSITORY / ".venv")) / "bin/python"
    argv = ["/bin/bash", str(REPOSITORY / "bin/linux-review.sh"), "exec", str(scanner_python), "-c", probe]
    if caller_limit_kib is not None:
        argv = ["/bin/bash", "-c", 'ulimit -HS -s "$1"; shift; exec "$@"', "scanner-stack-boundary", str(caller_limit_kib), *argv]
    result = subprocess.run(argv, env=linux_boundary, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603 - fixed isolated boundary probe.
    assert result.returncode == 0, result.stderr
    limits = json.loads(result.stdout)
    assert Path(limits["executable"]).parent.parent.samefile(expected_environment)
    if environment_spelling != "default":
        assert expected_environment.is_symlink()
        assert expected_environment.readlink() == alias_target
        assert expected_environment.samefile(scanner_target)
    assert limits["before"][1] != limits["infinity"]
    assert 0 < limits["after"][0] <= limits["after"][1] <= 64 * 1024 * 1024
    if caller_limit_kib is not None:
        assert limits["before"][1] == limits["after"][1] == caller_limit_kib * 1024


@pytest.mark.parametrize(("version", "supported"), [("2.28", False), ("2.33", False), ("2.34", True)])
def test_installer_requires_the_locked_scanner_wheel_glibc(linux_boundary: dict[str, str], version: str, *, supported: bool) -> None:
    linux_boundary["FAKE_LIBC"] = f"glibc {version}"
    result = run_installer(linux_boundary)
    assert (result.returncode == 0) is supported, result.stderr
    if not supported:
        assert "locked Semgrep wheel requires >= 2.34" in result.stderr
        assert not Path(linux_boundary["DOWNLOAD_LOG"]).exists()


def test_plugin_failure_is_retained_as_failed_setup(linux_boundary: dict[str, str]) -> None:
    linux_boundary["PLUGIN_CHECK_EXIT_CODE"] = "17"
    result = run_installer(linux_boundary)
    assert result.returncode == 17
    assert "setup complete" not in result.stdout
    report_path = next(Path(linux_boundary["DOTFILES_REVIEW_ARTIFACTS"]).glob("setup-*/environment.json"))
    report = json.loads(report_path.read_text())
    assert report["status"] == "failed"
    assert report["exit_code"] == 17
    finished = json.loads((report_path.parent / "timing.jsonl").read_text().splitlines()[-1])
    assert finished["exit_code"] == 17


def test_setup_does_not_execute_from_temporary_storage(linux_boundary: dict[str, str]) -> None:
    """Model noexec temporary storage by denying execution bits on staged files."""
    chmod = Path(linux_boundary["PATH"]) / "chmod"
    real_chmod = chmod.resolve()
    chmod.unlink()
    executable(
        chmod,
        f"""import subprocess
subprocess.run([{str(real_chmod)!r}, *args], check=True, timeout=10)
if args[0] == "700" and Path(args[1]).match(os.environ["DOTFILES_REVIEW_TMP"] + "/install.*/executable"):
    Path(args[1]).chmod(0o600)""",
    )
    result = run_installer(linux_boundary)
    assert result.returncode == 0, result.stderr
    assert "setup complete" in result.stdout
    assert not list(Path(linux_boundary["DOTFILES_REVIEW_TMP"]).glob("install.*"))
    assert not list((Path(linux_boundary["DOTFILES_REVIEW_PREFIX"]) / "bin").glob(".*"))


@pytest.mark.parametrize("setting", ["missing-tool", "missing-jq", "network", "checksum", "libc", "relative-directory"])
def test_failure_boundaries_never_claim_success(linux_boundary: dict[str, str], setting: str) -> None:
    if setting == "missing-tool":
        (Path(linux_boundary["PATH"]) / "stow").unlink()
    elif setting == "missing-jq":
        (Path(linux_boundary["PATH"]) / "jq").unlink()
    elif setting == "network":
        linux_boundary["BLOCK_NETWORK"] = "1"
    elif setting == "checksum":
        (Path(linux_boundary["RELEASES"]) / "uv-x86_64-unknown-linux-gnu.tar.gz.sha256").write_text("0" * 64 + "\n")
    elif setting == "libc":
        linux_boundary["FAKE_LIBC"] = "musl"
    else:
        linux_boundary["DOTFILES_REVIEW_CACHE"] = "relative-cache"
    result = run_installer(linux_boundary)
    assert result.returncode != 0
    assert "setup complete" not in result.stdout
    if setting == "missing-jq":
        assert "Required tool 'jq' unavailable" in result.stderr
    assert "linux-review:" in result.stderr
    assert not (Path(linux_boundary["DOTFILES_REVIEW_PREFIX"]) / "bin/uv").exists()


def test_check_cannot_download_missing_tools(linux_boundary: dict[str, str]) -> None:
    result = run_installer(linux_boundary, "check")
    assert result.returncode != 0
    assert "connected provisioning host" in result.stderr
    assert not Path(linux_boundary["DOWNLOAD_LOG"]).exists()


def test_source_skills_need_no_installation_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "checkout skills"
    skill = source / "example"
    skill.mkdir(parents=True)
    marker = skill / "SKILL.md"
    marker.write_text("original source")
    alias = tmp_path / "source alias"
    alias.symlink_to(source, target_is_directory=True)
    monkeypatch.setattr(linux_review, "SKILLS", source)
    for destination in (source, alias):
        linux_review.install_skills(destination)
    assert not skill.is_symlink()
    assert marker.read_text() == "original source"
    assert list(source.iterdir()) == [skill]


def test_skill_links_are_idempotent_and_collisions_preserve_existing_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "checkout-skills"
    source.mkdir()
    skill = source / "example"
    skill.mkdir()
    (skill / "SKILL.md").write_text("fixture")
    monkeypatch.setattr(linux_review, "SKILLS", source)
    target = tmp_path / "installed"
    linux_review.install_skills(target)
    linux_review.install_skills(target)
    linux_review.verify_skills(target)
    (target / "example").unlink()
    (target / "example").mkdir()
    marker = target / "example/private.txt"
    marker.write_text("preserve")
    with pytest.raises(ValueError, match="Skill collision"):
        linux_review.install_skills(target)
    assert marker.read_text() == "preserve"
    with pytest.raises(ValueError, match="Skill unavailable"):
        linux_review.verify_skills(target)


@pytest.mark.parametrize("outcome", [0, 1, 2, "timeout"])
def test_probe_records_only_safe_status_and_has_hard_bound(monkeypatch: pytest.MonkeyPatch, outcome: int | str) -> None:
    marker = b"private-secret-or-response"

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        """Put the same marker in both process streams to detect disclosure on completion or timeout."""
        assert kwargs["timeout"] == 30
        assert kwargs["capture_output"] is True
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, 30, output=marker, stderr=marker)
        assert isinstance(outcome, int)
        return subprocess.CompletedProcess(argv, outcome, marker, marker)

    monkeypatch.setattr(linux_review.subprocess, "run", run)
    result = linux_review.probe()
    assert result["status"] == ("passed" if outcome == 0 else "unavailable")
    assert marker.decode() not in json.dumps(result)


def test_inventory_excludes_environment_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "private-test-marker")
    document = linux_review.inventory()
    assert "private-test-marker" not in json.dumps(document)
    source = document["source"]
    assert isinstance(source, dict)
    assert source["commit"] != "unavailable"
    assert source["content_digest"].startswith("sha256:")


def test_inventory_identifies_the_root_scanner_environment() -> None:
    scanner = linux_review.inventory()["scanner"]
    expected = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", REPOSITORY / ".venv"))
    assert Path(scanner["environment"]).samefile(expected)
    assert scanner["python"]["executable"] is not None
    assert Path(scanner["python"]["executable"]).parent.parent.samefile(expected)
    assert scanner["python"]["identity"].startswith("Python 3.15.")
    assert scanner["python"]["available"]
    assert scanner["python"]["pin_matches"]
    packages = tomllib.loads((REPOSITORY / "uv.lock").read_text())["package"]
    expected_version = next(package["version"] for package in packages if package["name"] == "semgrep")
    assert scanner["semgrep"]["identity"] == f"semgrep {expected_version}"
    assert scanner["semgrep"]["available"]
    assert scanner["semgrep"]["pin_matches"]
    assert Path(scanner["python"]["executable"]).parent.parent.samefile(Path(sys.executable).parent.parent)


def test_scanner_inventory_marks_a_missing_environment_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "missing scanner"))
    scanner = linux_review.inventory()["scanner"]
    assert not scanner["python"]["available"]
    assert not scanner["semgrep"]["available"]


def test_scanner_inventory_requires_an_executable_launcher(linux_boundary: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    environment = Path(linux_boundary["DOTFILES_REVIEW_PREFIX"]) / "venv"
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(environment))
    launcher = environment / "bin/semgrep"
    launcher.chmod(0o600)
    scanner = linux_review.scanner_inventory()
    assert scanner["python"]["pin_matches"]
    assert not scanner["semgrep"]["available"]
    assert not scanner["semgrep"]["pin_matches"]
    assert scanner["semgrep"]["executable"] is None
    launcher.chmod(0o700)
    assert linux_review.scanner_inventory()["semgrep"]["pin_matches"]


@pytest.mark.parametrize(
    "packages", ["", '[[package]]\nname = "semgrep"\n', '[[package]]\nname = "semgrep"\nversion = "1"\n[[package]]\nname = "semgrep"\nversion = "2"\n']
)
def test_scanner_inventory_rejects_ambiguous_or_missing_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packages: str) -> None:
    monkeypatch.setattr(linux_review, "REPOSITORY", tmp_path)
    (tmp_path / ".python-version").write_text("3.15", encoding="utf-8")
    (tmp_path / "uv.lock").write_text(packages, encoding="utf-8")
    with pytest.raises(ValueError, match=r"uv\.lock"):
        linux_review.scanner_inventory()


@pytest.mark.parametrize("observation", [None, [], "malformed", {"python_version": 314, "python_executable": None, "semgrep_version": 1182}])
def test_scanner_inventory_rejects_malformed_probe_output(monkeypatch: pytest.MonkeyPatch, observation: object) -> None:
    monkeypatch.setattr(linux_review, "command_output", lambda _argv: "not JSON" if observation == "malformed" else json.dumps(observation))
    scanner = linux_review.scanner_inventory()
    assert not scanner["python"]["available"]
    assert not scanner["semgrep"]["available"]


@pytest.mark.parametrize(("python_version", "semgrep_version", "missing"), [("3.13.9", "declared", "scanner Python"), ("3.15.9", "0.0.0", "Semgrep")])
def test_direct_check_distinguishes_scanner_pin_mismatch_from_unavailability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python_version: str, semgrep_version: str, missing: str
) -> None:
    actual = linux_review.scanner_inventory()
    observation = {
        "python_executable": actual["python"]["executable"],
        "python_version": python_version,
        "semgrep_version": actual["semgrep"]["expected_version"] if semgrep_version == "declared" else semgrep_version,
        "private_environment_field": "private-marker-must-not-be-recorded",
    }
    original = linux_review.command_output
    scanner_python = str(Path(actual["environment"]) / "bin/python")
    monkeypatch.setattr(linux_review, "command_output", lambda argv: json.dumps(observation) if argv[0] == scanner_python else original(argv))
    monkeypatch.setenv("DOTFILES_REVIEW_ARTIFACTS", str(tmp_path / "artifacts"))
    assert linux_review.main(["check"]) == 2
    report_path = next((tmp_path / "artifacts").glob("check-*/environment.json"))
    report = json.loads(report_path.read_text())
    assert report["status"] == "unavailable"
    assert missing in report["diagnostic"]
    assert report["scanner"]["python"]["available"]
    assert report["scanner"]["semgrep"]["available"]
    assert not (report_path.parent / "launch.json").exists()
    assert "private-marker" not in report_path.read_text()


def test_empty_version_output_is_an_unavailable_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = tmp_path / "stow"
    executable(tool, "sys.exit(0)")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    original = linux_review.command_output

    def output(argv: list[str]) -> str:
        return "" if argv[-1] == "--version" and argv[0] != str(tool) else original(argv)

    monkeypatch.setattr(linux_review, "command_output", output)
    tools = linux_review.inventory()["tools"]
    assert tools["stow"]["executable"] == str(tool)
    assert tools["stow"]["identity"] == "unavailable"
    assert all(not tool["available"] for tool in tools.values())


@pytest.mark.parametrize("identity", ["1.2.3", "1.2.3-rc.1+build.2", "1.2.3.4"])
def test_version_probe_preserves_cargo_suffixes(tmp_path: Path, identity: str) -> None:
    """Exercise the installer's actual probe without provisioning host tools."""
    tool = tmp_path / "tool"
    executable(tool, f"print('tool', {identity!r})")
    source = (REPOSITORY / "bin/linux-review.sh").read_text()
    probe = "tool_version() {" + source.split("tool_version() {", 1)[1].split("\ninstall_release()", 1)[0]
    result = subprocess.run(  # noqa: S603 - isolated binary and the repository's read-only version probe.
        ["/bin/bash", "-c", probe + '\ntool_version "$1" tool', "probe", str(tool)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == identity


@pytest.mark.parametrize("actual", ["1.2.3", "1.2.3-rc.1+build.2", "1.2.3-rc.2+build.2", "1.2.3-rc.1+build.2/unknown"])
def test_inventory_compares_the_complete_tool_version(monkeypatch: pytest.MonkeyPatch, actual: str) -> None:
    expected = "1.2.3-rc.1+build.2"
    original = linux_review.command_output

    def output(argv: list[str]) -> str:
        """Supply distinct pinned and installed dprint versions while forwarding unrelated commands."""
        if argv[-2:] == ["--evaluate", "dprint_version"]:
            return expected
        if Path(argv[0]).name == "dprint" and argv[-1] == "--version":
            return f"dprint {actual}"
        return original(argv)

    monkeypatch.setattr(linux_review, "command_output", output)
    tools = linux_review.inventory()["tools"]
    assert isinstance(tools, dict)
    assert tools["dprint"]["pin_matches"] is (actual == expected)


@pytest.mark.skipif(os.name != "posix", reason="POSIX byte filenames and newline filenames")
@pytest.mark.parametrize(
    "name",
    [
        b" leading.py",
        b"line\r\nbreak.py",
        pytest.param(
            b"non-utf8-\xff.py",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Native Linux filename bytes; this macOS test filesystem rejects invalid UTF-8 names"),
        ),
    ],
)
def test_source_digest_preserves_raw_git_filenames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: bytes) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    source = checkout / os.fsdecode(name)
    source.write_bytes(b"before")
    git = tmp_path / "git"
    executable(git, f"if args[0] == 'ls-files': sys.stdout.buffer.write({name + b'\0'!r})\nelif args[0] == 'rev-parse': print('a' * 40)")
    monkeypatch.setattr(linux_review, "REPOSITORY", checkout)
    monkeypatch.setattr(linux_review.shutil, "which", lambda _: str(git))
    before = linux_review.source_identity()
    source.write_bytes(b"after")
    after = linux_review.source_identity()
    assert before["content_digest"] != after["content_digest"]


@pytest.mark.parametrize("name", [b"", b"../outside", b"/absolute", b"nested//file", b".git/index", b"embedded\0separator"])
def test_git_source_paths_require_canonical_relative_names(name: bytes) -> None:
    with pytest.raises(ValueError, match="noncanonical source path"):
        linux_review.GitSourcePath(name)


@pytest.mark.parametrize("commit", ["0" * 64, "short-id", " " + "a" * 40])
def test_source_identity_requires_a_full_git_object_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: str) -> None:
    git = tmp_path / "git"
    executable(git, f"if args[0] == 'rev-parse': print({commit!r})")
    monkeypatch.setattr(linux_review.shutil, "which", lambda _: str(git))
    if commit == "0" * 64:
        assert linux_review.source_identity(tmp_path)["commit"] == commit
    else:
        with pytest.raises(ValueError, match="Git HEAD"):
            linux_review.source_identity(tmp_path)


def test_failed_git_enumeration_cannot_publish_a_passing_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    index = tmp_path / "malformed-index"
    marker = "private-index-fixture"
    index.write_text(marker)
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    monkeypatch.setenv("DOTFILES_REVIEW_ARTIFACTS", str(tmp_path / "artifacts"))
    assert linux_review.main(["smoke"]) == 2
    report_path = next((tmp_path / "artifacts").glob("smoke-*/environment.json"))
    report = json.loads(report_path.read_text())
    assert report["status"] == "unavailable"
    assert report["source"]["content_digest"] == "unavailable"
    assert not (report_path.parent / "graph").exists()
    assert marker not in report_path.read_text() + capsys.readouterr().err


def test_source_identity_distinguishes_file_kinds_and_execution_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git = tmp_path / "git"
    executable(git, "if args[0] == 'ls-files': sys.stdout.buffer.write(b'source\\0')\nelif args[0] == 'rev-parse': print('a' * 40)")
    monkeypatch.setattr(linux_review, "REPOSITORY", checkout)
    monkeypatch.setattr(linux_review.shutil, "which", lambda _: str(git))
    source = checkout / "source"
    missing = linux_review.source_identity()
    source.write_bytes(b"missing")
    source.chmod(0o644)
    regular = linux_review.source_identity()
    source.chmod(0o755)
    executable_file = linux_review.source_identity()
    source.unlink()
    source.symlink_to("missing")
    symlink = linux_review.source_identity()
    assert len({entry["content_digest"] for entry in (missing, regular, executable_file, symlink)}) == 4
    source.unlink()
    source.mkdir()
    with pytest.raises(ValueError, match="unsupported file kind"):
        linux_review.source_identity()


def test_source_identity_preserves_submodule_gitlink_checkout_and_dirty_content(tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git is not None

    def run(repository: Path, *arguments: str) -> str:
        """Run Git in disposable fixture repositories with local submodule transport and a reproducible commit identity."""
        return subprocess.run(  # noqa: S603 - local disposable repositories and explicit fixture commits.
            [
                git,
                "-c",
                "commit.gpgSign=false",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "protocol.file.allow=always",
                *arguments,
            ],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    original, parent = tmp_path / "module source", tmp_path / "parent"
    original.mkdir()
    parent.mkdir()
    run(original, "init", "-q")
    (original / "source.txt").write_text("original source")
    run(original, "add", "source.txt")
    run(original, "commit", "-qm", "first")
    first = run(original, "rev-parse", "HEAD")
    run(parent, "init", "-q")
    relative = "modules/child with spaces"
    run(parent, "submodule", "add", "--quiet", str(original), relative)
    run(parent, "commit", "-qam", "parent")
    child = parent / relative
    before = linux_review.source_identity(parent)
    tracked = linux_review.source_identity(parent, include_untracked=False)
    assert before == tracked

    source = child / "source.txt"
    source.write_text("dirty source")
    assert linux_review.source_identity(parent) != before
    source.write_text("original source")
    assert linux_review.source_identity(parent) == before
    untracked = child / "untracked.txt"
    untracked.write_text("new source")
    assert linux_review.source_identity(parent) != before
    assert linux_review.source_identity(parent, include_untracked=False) == tracked
    untracked.unlink()

    run(child, "commit", "--allow-empty", "-qm", "second")
    second = run(child, "rev-parse", "HEAD")
    assert linux_review.source_identity(parent) != before
    run(child, "checkout", "--quiet", "--detach", first)
    assert linux_review.source_identity(parent) == before
    run(parent, "update-index", "--cacheinfo", f"160000,{second},{relative}")
    recorded = linux_review.source_identity(parent)
    assert recorded["commit"] == before["commit"]
    assert recorded["content_digest"] != before["content_digest"]

    run(parent, "submodule", "deinit", "--force", "--", relative)
    uninitialized = linux_review.source_identity(parent)
    run(parent, "update-index", "--cacheinfo", f"160000,{first},{relative}")
    assert linux_review.source_identity(parent) != uninitialized
