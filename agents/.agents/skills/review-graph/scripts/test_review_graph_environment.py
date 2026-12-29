"""Offline helper isolation with a same-version editable consumer and a real wheel."""

import ast
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import venv
import zipfile
from importlib.metadata import version
from pathlib import Path

import pytest
import review_graph_environment as helper_environment
from markdown_it import MarkdownIt
from review_graph_environment import ORIGIN_FILE, REQUIRED_APIS, STANDALONE_HELPER_VERSION, capture_python_origin
from review_graph_session import freeze_runtime
from test_support_review_graph import STATE_FIXTURE, _captured_rust_repository
from test_support_review_graph_capture import _git
from test_support_review_graph_lifecycle import _baseline_planning_inputs

SCRIPTS = Path(__file__).resolve().parent
CHILD = str(SCRIPTS / "graph_child.py")
VERSION = "0.2.3"
DIST = f"research_repo_tools-{VERSION}.dist-info"
SELECTORS = (
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PYTHON",
    "UV_PROJECT",
    "UV_WORKING_DIR",
    "UV_CONFIG_FILE",
    "UV_NO_CACHE",
    "UV_TARGET",
    "UV_PREFIX",
    "UV_SYSTEM_PYTHON",
    "UV_OVERRIDE",
    "PYTHONHOME",
)


def _run(argv: list[str], directory: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Capture both streams and the exit status under the supplied environment."""
    return subprocess.run(argv, cwd=directory, env=environment, text=True, capture_output=True, check=False, timeout=60)  # noqa: S603 - offline fixture commands.


def _wheel(directory: Path) -> Path:
    """Write a minimal wheel whose import marker identifies the packaged distribution."""
    directory.mkdir()
    files = {
        "research_repo_tools/__init__.py": (SCRIPTS / "packaged_origin.py").read_bytes(),
        f"{DIST}/METADATA": f"Metadata-Version: 2.1\nName: research-repo-tools\nVersion: {VERSION}\n".encode(),
        f"{DIST}/WHEEL": b"Wheel-Version: 1.0\nGenerator: review-graph-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = []
    for name, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        record.append(f"{name},sha256={digest},{len(content)}\n")
    files[f"{DIST}/RECORD"] = ("".join(record) + f"{DIST}/RECORD,,\n").encode()
    wheel = directory / f"research_repo_tools-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return wheel


def _editable(repository: Path, environment: dict[str, str]) -> Path:
    """Create a project virtual environment and a conflicting Python version pin for isolation tests."""
    target = repository / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(target)
    python = target / "bin/python"
    location = _run([str(python), CHILD, "purelib"], repository, environment)
    assert location.returncode == 0, location.stderr
    site = Path(location.stdout.strip())
    source = repository / "src/research_repo_tools"
    source.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / "editable_origin.py", source / "__init__.py")
    (site / "consumer.pth").write_text(str(source.parent) + "\n")
    metadata = site / DIST
    metadata.mkdir()
    (metadata / "METADATA").write_text(f"Metadata-Version: 2.1\nName: research-repo-tools\nVersion: {VERSION}\n")
    (metadata / "direct_url.json").write_text(json.dumps({"url": repository.as_uri(), "dir_info": {"editable": True}}))
    (metadata / "RECORD").write_text("")
    (repository / "pyproject.toml").write_text(f'[project]\nname = "research-repo-tools"\nversion = "{VERSION}"\n')
    (repository / ".python-version").write_text("3.9\n")
    return python


def _skills(directory: Path) -> Path:
    """Write a probe skill that reports its import origin and the runtime command it resolved."""
    scripts = directory / "review-graph/scripts"
    scripts.mkdir(parents=True)
    for name in (
        "review_graph_session.py",
        "review_graph_environment.py",
        "review_graph_execution.py",
        "review_graph_files.py",
        "review_graph_results.py",
        "review_graph_schema.py",
    ):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    shutil.copyfile(SCRIPTS / "capture_fixture.py", scripts / "capture_scope.py")
    return directory


@pytest.mark.parametrize("active", [False, True])
def test_isolated_launch_selects_packaged_bytes_and_retains_environment(tmp_path: Path, active: bool) -> None:  # noqa: PLR0915 - complete offline provenance lifecycle.
    """Give an editable checkout and wheel the same version so their import markers reveal which distribution the runner actually loaded."""
    uv = shutil.which("uv")
    assert uv is not None
    repository = tmp_path / "consumer"
    repository.mkdir()
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("UV_", "PYTHON")) and key not in SELECTORS}
    python = _editable(repository, environment)
    (repository / "dependency-sources.toml").write_text(f'[sources.tooling]\npackage = "research-repo-tools"\nversion = "{VERSION}"\n')
    wheel = _wheel(tmp_path / "wheelhouse")
    skills = _skills(tmp_path / "skills")
    destination = tmp_path / "runtime"
    environment.update(UV_CACHE_DIR=str(tmp_path / "cache"), UV_OFFLINE="1", PYTHONPATH=str(repository / "src"))
    if active:
        environment.update({name: str(python.parent.parent) for name in ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_PROJECT_ENVIRONMENT")})
        environment.update(UV_PYTHON=str(python), UV_PROJECT=str(repository), UV_WORKING_DIR=str(repository))
        environment["PATH"] = str(python.parent) + os.pathsep + environment["PATH"]
    # The old documented command really does satisfy ==0.2.3 from the editable checkout.
    old = _run(
        [
            uv,
            "run",
            "--no-project",
            "--python",
            f"{sys.version_info.major}.{sys.version_info.minor}",
            "--with",
            f"research-repo-tools=={VERSION}",
            "python",
            CHILD,
            "origin",
        ],
        repository,
        environment,
    )
    assert old.returncode == 0, old.stderr
    assert json.loads(old.stdout) == [str(python), "unpublished editable consumer"]
    protected = {path: path.read_bytes() for path in repository.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
    # Ambient selectors are explicit here, including values which would prevent Python startup.
    environment.update(PYTHONHOME=str(repository / "invalid-home"), UV_CONFIG_FILE=str(repository / "missing-uv.toml"), UV_NO_CACHE="1")
    env = shutil.which("env")
    assert env is not None
    launch = [env, *(argument for name in SELECTORS for argument in ("-u", name)), uv, "--no-config"]
    helper_root = tmp_path / "helper"
    helper_python = helper_root / "bin/python"
    created = _run([*launch, "venv", "--no-project", "--python", str(Path(sys.executable).resolve()), str(helper_root)], repository, environment)
    assert created.returncode == 0, created.stderr
    installed = _run(
        [
            *launch,
            "pip",
            "install",
            "--python",
            str(helper_python),
            "--link-mode",
            "copy",
            "--no-index",
            "--find-links",
            str(wheel.parent),
            f"research-repo-tools=={VERSION}",
        ],
        repository,
        environment,
    )
    assert installed.returncode == 0, installed.stderr
    result = _run([str(helper_python), "-E", "-s", CHILD, "freeze", str(skills), str(destination), str(repository), VERSION], repository, environment)
    assert result.returncode == 0, result.stderr
    reference = json.loads(result.stdout)
    origin = json.loads((destination / ORIGIN_FILE).read_bytes())
    helper = Path(origin["executable"])
    assert helper == helper_python
    assert helper.exists()
    assert Path(origin["prefix"]) != python.parent.parent
    assert not Path(origin["prefix"]).is_relative_to(repository)
    assert Path(origin["package"]).is_relative_to(Path(origin["prefix"]))
    assert origin["version"] == origin["helper_version"] == VERSION
    frozen_script = destination / "skills/review-graph/scripts/capture_scope.py"
    for scripts in (skills / "review-graph/scripts", frozen_script.parent):
        pin = _run([str(python), "-I", "-S", str(scripts / "review_graph_environment.py"), "--print-helper-version"], repository, environment)
        assert pin.returncode == 0, pin.stderr
        assert pin.stdout.splitlines() == [STANDALONE_HELPER_VERSION]
    retained = _run([str(helper), "-E", "-s", str(frozen_script)], repository, environment)
    assert retained.returncode == 0, retained.stderr
    output = json.loads(retained.stdout)
    assert output == {"marker": "packaged distribution", "command": [str(helper), "-E", "-s", str(frozen_script)]}
    # Shared base executable bytes do not authorize switching to the consumer environment.
    switched = _run([str(python), "-E", "-s", str(frozen_script)], repository, environment)
    assert switched.returncode != 0
    assert "original interpreter invocation and environment" in switched.stderr
    # Consumer validation still runs in the editable consumer environment.
    consumer = _run([str(python), "-E", "-s", CHILD, "origin"], repository, environment)
    assert consumer.returncode == 0, consumer.stderr
    assert json.loads(consumer.stdout) == [str(python), "unpublished editable consumer"]
    assert {path: path.read_bytes() for path in repository.rglob("*") if path.is_file() and "__pycache__" not in path.parts} == protected
    manifest = json.loads(Path(reference["path"]).read_bytes())
    assert ORIGIN_FILE in manifest["files"]


def test_editable_origin_fails_before_freezing(tmp_path: Path) -> None:
    repository = tmp_path / "consumer"
    repository.mkdir()
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    python = _editable(repository, environment)
    destination = tmp_path / "runtime"
    result = _run([str(python), "-E", "-s", CHILD, "freeze", str(SCRIPTS.parent.parent), str(destination), str(repository)], repository, environment)
    assert result.returncode != 0
    assert "editable research-repo-tools" in result.stderr
    assert not destination.exists()


@pytest.mark.parametrize("metadata", [[], {"dir_info": []}, {"dir_info": {"editable": 0}}])
def test_invalid_installation_metadata_rejected_before_origin_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: object) -> None:
    from importlib.metadata import PathDistribution  # noqa: PLC0415 - simulate malformed installed distribution metadata.

    monkeypatch.setattr(PathDistribution, "read_text", lambda _self, _name: json.dumps(metadata))
    with pytest.raises(TypeError, match=r"direct_url\.json"):
        capture_python_origin(tmp_path)


def test_existing_runtime_cannot_be_relabelled_as_an_isolated_helper(tmp_path: Path) -> None:
    repository, skills, destination = tmp_path / "consumer", _skills(tmp_path / "skills"), tmp_path / "runtime"
    repository.mkdir()
    reference = freeze_runtime(skills, destination, repository=repository)
    protected = {path: path.read_bytes() for path in destination.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match="helper origin policy cannot change"):
        freeze_runtime(skills, destination, repository=repository, helper_version=VERSION)
    assert {path: path.read_bytes() for path in destination.rglob("*") if path.is_file()} == protected
    assert reference["path"] == str(destination / "runtime-manifest.json")


def test_package_origin_shadowing_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import research_repo_tools  # noqa: PLC0415 - alter only the already imported module's spec for this probe.

    assert research_repo_tools.__spec__ is not None
    monkeypatch.setattr(research_repo_tools.__spec__, "origin", str(tmp_path / "research_repo_tools/__init__.py"))
    with pytest.raises(ValueError, match=r"does not match.*RECORD"):
        capture_python_origin(tmp_path)


@pytest.mark.parametrize("wrong_version", [False, True])
def test_bootstrap_checks_origin_before_fanout_and_preserves_flags(tmp_path: Path, wrong_version: bool) -> None:
    _git, repository, template, capture = _baseline_planning_inputs(tmp_path)
    capture_path, input_path, output = (tmp_path / name for name in ("capture.json", "input.json", "bootstrap.json"))
    capture_path.write_text(json.dumps(capture))
    input_path.write_text(json.dumps(template))
    version = "0.0.0" if wrong_version else capture_python_origin(repository)["version"]
    command = [
        sys.executable,
        "-E",
        "-s",
        str(SCRIPTS / "review_graph_bootstrap.py"),
        "--helper-version",
        version,
        "--capture",
        str(capture_path),
        "--input",
        str(input_path),
        "--output",
        str(output),
    ]
    result = _run(command, repository, dict(os.environ))
    if wrong_version:
        assert result.returncode == 2
        assert "requires research-repo-tools==0.0.0" in result.stderr
        assert not output.exists()
        assert not output.with_suffix(".runtime").exists()
        return
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["next_command"][:3] == [sys.executable, "-E", "-s"]
    dispatched = _run(receipt["next_command"], repository, dict(os.environ))
    assert dispatched.returncode == 0, dispatched.stderr
    original = output.read_bytes()
    retry = _run(command, repository, dict(os.environ))
    assert retry.returncode == 0, retry.stderr
    assert output.read_bytes() == original
    changed = command.copy()
    changed[changed.index("--helper-version") + 1] = "0.0.0"
    rejected = _run(changed, repository, dict(os.environ))
    assert rejected.returncode == 2
    assert "helper origin policy cannot change" in rejected.stderr
    assert output.read_bytes() == original


@pytest.mark.parametrize("private_profile", [False, True])
def test_installed_helper_examples_review_a_branch_without_a_python_project(tmp_path: Path, *, private_profile: bool) -> None:
    """Exercise the published POSIX commands in a Rust checkout using a private install prefix."""
    capture = _captured_rust_repository(tmp_path, branch=True)
    repository = Path(capture["repository_root"])
    _git(repository, "update-ref", "refs/remotes/origin/main", capture["merge_base"])
    prefix = tmp_path / "tool prefix"
    prefix.mkdir()
    helper = prefix / f"helper-{STANDALONE_HELPER_VERSION}-markdown-it-{version('markdown-it-py')}"
    skills = tmp_path / "installed skills"
    skills.symlink_to(SCRIPTS.parents[1], target_is_directory=True)
    home = tmp_path / "private tools"
    environment = {
        "HOME": str(tmp_path),
        "PATH": os.pathsep.join([str(Path(sys.executable).resolve().parent), os.environ["PATH"]]),
        "DOTFILES_REVIEW_SKILLS_DIR": str(skills),
        "DOTFILES_REVIEW_PREFIX": str(prefix),
        "RESEARCH_REPO_TOOLS_HOME": str(home),
        "UV_OFFLINE": "1",
    }
    if private_profile:
        # A fresh Linux profile exposes uv on PATH, but keeps Python private.
        (prefix / "venv").symlink_to(sys.prefix, target_is_directory=True)
        tools = prefix / "bin"
        tools.mkdir()
        for name in ("uv", "git", "cp"):
            executable = shutil.which(name)
            assert executable is not None
            (tools / name).symlink_to(executable)
        environment["PATH"] = str(tools)

    def examples(name: str) -> list[str]:
        guide = (SCRIPTS.parent / "references" / name).read_text(encoding="utf-8")
        return [token.content for token in MarkdownIt().parse(guide) if token.type == "fence" and token.info == "sh"]

    probe = examples("python-environment.md")[0]
    missing = _run(["/bin/sh", "-ec", probe + '\nprintf "%s\\n" "$RRT_VERSION" "$PIN_PYTHON" "$REVIEW_PYTHON"'], repository, environment)
    assert missing.returncode == 0, missing.stderr
    pin, interpreter, selected = missing.stdout.splitlines()
    assert pin == STANDALONE_HELPER_VERSION
    assert Path(interpreter).is_file()
    assert selected == ""
    # A symlink to the checkout environment can report its real executable
    # on framework builds of Python. Exercise a separate installed helper.
    _install_helper(tmp_path, repository, helper, supported=True)
    start, pause, resume, finish = examples("managed-storage.md")
    branch = examples("bootstrap-starter.md")[0]
    commands = f"{probe}\n{start}\n{branch}\n{pause}\n{resume}\n{finish}"
    result = _run(["/bin/sh", "-ec", commands], repository, environment)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[0])["executable"] == str(helper / "bin/python")
    (run,) = (home / "review-runs").iterdir()
    assert (run / "finished.json").is_file()
    assert json.loads((run / "proof/capture.json").read_bytes())["captured_scope_paths"] == [STATE_FIXTURE]
    assert not (repository / ".venv").exists()
    assert _git(repository, "status", "--porcelain") == ""


def test_documented_helper_matches_dependency_policy_and_all_runtime_imports() -> None:
    repository = SCRIPTS.parents[4]
    policy = tomllib.loads((repository / "pyproject.toml").read_text())
    pins = [
        item for group in ("dev", "tooling") for item in policy["dependency-groups"][group] if isinstance(item, str) and item.startswith("research-repo-tools")
    ]
    assert pins
    assert version("research-repo-tools") == STANDALONE_HELPER_VERSION
    assert all(pin.endswith("==" + STANDALONE_HELPER_VERSION) for pin in pins)
    guide = (SCRIPTS.parent / "references/python-environment.md").read_text()
    assert set(re.findall(r"research-repo-tools==([^\s`'\"\\]+)", guide)) == {"$RRT_VERSION"}
    assert set(re.findall(r"--helper-version ([^\s\\]+)", guide)) == {'"$RRT_VERSION"'}
    for path in SCRIPTS.glob("*.py"):
        if path.name.startswith("test"):
            continue
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.ImportFrom) and node.module is not None and node.module.startswith("research_repo_tools."):
                assert {alias.name for alias in node.names} <= set(REQUIRED_APIS[node.module.removeprefix("research_repo_tools.")]), path


@pytest.mark.parametrize("release", ["0.2.9", "0.3.0", "0.3.7", "0.3.8"])
def test_origin_probe_requires_only_versioned_interfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], release: str
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe", "--repository", str(tmp_path), "--helper-version", release])
    monkeypatch.setattr(helper_environment, "capture_python_origin", lambda _repository, helper_version: {"version": helper_version})
    monkeypatch.setitem(sys.modules, "research_repo_tools.review_clean", None)
    with pytest.raises(ValueError, match="review_clean"):
        helper_environment.check_helper_compatibility()
    status = helper_environment.main()
    output = capsys.readouterr()
    if release == "0.3.8":
        assert status == 2
        assert "review_clean" in output.err
        return
    assert status == 0, output.err
    assert json.loads(output.out)["version"] == release
    monkeypatch.setitem(sys.modules, "markdown_it", None)
    assert helper_environment.main() == (0 if release == "0.2.9" else 2)
    if release != "0.2.9":
        assert "Markdown parser" in capsys.readouterr().err


def _assert_markdown_pin(python: Path, repository: Path, environment: dict[str, str]) -> None:
    """Probe both version outcomes in the same freshly installed external helper."""
    probe = [
        str(python),
        "-E",
        "-s",
        str(SCRIPTS / "review_graph_environment.py"),
        "--repository",
        str(repository),
        "--helper-version",
        STANDALONE_HELPER_VERSION,
        "--markdown-version",
    ]
    wrong = _run([*probe, "0.0.0"], repository, environment)
    assert wrong.returncode == 2
    assert not wrong.stdout
    assert "markdown-it-py==0.0.0" in wrong.stderr
    correct = _run([*probe, version("markdown-it-py")], repository, environment)
    assert correct.returncode == 0, correct.stderr
    assert json.loads(correct.stdout)["executable"] == str(python)


def _install_helper(tmp_path: Path, repository: Path, helper: Path, *, supported: bool) -> tuple[Path, dict[str, str]]:
    """Install the documented registry package from the cache populated by locked setup."""
    uv = shutil.which("uv")
    assert uv is not None
    cache = os.environ.get("UV_CACHE_DIR")
    if cache is None:
        selected = _run([uv, "cache", "dir"], Path.cwd(), dict(os.environ))
        assert selected.returncode == 0, selected.stderr
        cache = selected.stdout.strip()
    assert cache
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("UV_", "PYTHON")) and key not in SELECTORS}
    environment.update(UV_CACHE_DIR=str(Path(cache).resolve()), UV_OFFLINE="1")
    created = _run([uv, "venv", "--no-project", "--no-config", "--python", str(Path(sys.executable).resolve()), str(helper)], repository, environment)
    assert created.returncode == 0, created.stderr
    python = helper / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if supported:
        # Locked setup caches registry artifacts, but not the index metadata
        # needed by an offline pip resolution. Use the documented locked-cache
        # route, with only published tooling dependencies in the new helper.
        installed = _run(
            [uv, "sync", "--locked", "--project", str(SCRIPTS.parents[4]), "--only-group", "tooling", "--no-default-groups", "--link-mode", "copy"],
            repository,
            {**environment, "UV_PROJECT_ENVIRONMENT": str(helper)},
        )
    else:
        installed = _run(
            [uv, "pip", "install", "--no-config", "--python", str(python), "--link-mode", "copy", str(_wheel(tmp_path / "old-wheel"))], repository, environment
        )
    assert installed.returncode == 0, installed.stderr
    return python, environment


@pytest.mark.parametrize("supported", [True, False])
def test_clean_external_helper_captures_and_bootstraps_real_repository(tmp_path: Path, supported: bool) -> None:
    _git, repository, template, _capture = _baseline_planning_inputs(tmp_path)
    helper = tmp_path / "external helper"
    python, environment = _install_helper(tmp_path, repository, helper, supported=supported)
    capture, planning, output = (tmp_path / name for name in ("real-capture.json", "planning.json", "bootstrap.json"))
    planning.write_text(json.dumps(template))
    result = _run(
        [str(python), "-E", "-s", str(SCRIPTS / "capture_scope.py"), "--repo", str(repository), "--mode", "baseline", "--output", str(capture)],
        repository,
        environment,
    )
    if not supported:
        assert result.returncode == 2
        assert "incompatible review helper" in result.stderr
        assert f"research-repo-tools=={STANDALONE_HELPER_VERSION}" in result.stderr
        assert not capture.exists()
        return
    assert result.returncode == 0, result.stderr
    captured = json.loads(capture.read_bytes())
    _assert_markdown_pin(python, repository, environment)
    assert {"tool.py", "state.rs"} <= set(captured["captured_scope_paths"])
    result = _run(
        [
            str(python),
            "-E",
            "-s",
            str(SCRIPTS / "review_graph_bootstrap.py"),
            "--helper-version",
            STANDALONE_HELPER_VERSION,
            "--capture",
            str(capture),
            "--input",
            str(planning),
            "--output",
            str(output),
        ],
        repository,
        environment,
    )
    assert result.returncode == 0, result.stderr
    bundle = json.loads(output.read_bytes())
    origin = json.loads((Path(bundle["runtime_snapshot"]["path"]).parent / ORIGIN_FILE).read_bytes())
    assert origin["version"] == STANDALONE_HELPER_VERSION
    assert origin["executable"] == str(python)
    dispatched = _run(json.loads(result.stdout)["next_command"], repository, environment)
    assert dispatched.returncode == 0, dispatched.stderr
    (repository / "guide.md").write_bytes(b"<!--\n~~~text\n-->\n\n~~~python\nprint(42)\n~~~\n")
    result = _run(
        [str(python), "-E", "-s", str(SCRIPTS / "capture_scope.py"), "--repo", str(repository), "--mode", "worktree", "--path", "guide.md"],
        repository,
        environment,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["captured_python_example_paths"] == ["guide.md"]
