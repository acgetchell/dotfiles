"""Regression tests for the repository-wide Python validation policy."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from research_repo_tools.just_inspect import dry_run, inspect_justfile
from research_repo_tools.process import run_command

from test_support_git import isolated_git
from test_support_tools import FIXTURES, executable

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_TESTS = "tests/skills/review-graph/test_review_graph_contracts.py"


def test_fixture_launcher_preserves_spaced_virtualenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    environment = tmp_path / "reviewer's environment"
    interpreter = Path(sys.executable)
    environment.symlink_to(interpreter.parent.parent, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(environment / interpreter.parent.name / interpreter.name))
    tool = tmp_path / "uv stand-in"
    log = tmp_path / "calls.jsonl"
    executable(tool, "policy_uv", mode="parallel", log=log, contract=CONTRACT_TESTS)
    result = subprocess.run(  # noqa: S603 - exercise the local fixture with the active pytest installation.
        [tool, "run", "--locked", "pytest", "--version"], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert "pytest " in result.stdout
    assert json.loads(log.read_bytes()) == ["--version"]


def test_native_scan_uses_the_configured_root_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner = tmp_path / "root environment"
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(scanner))
    commands = dry_run(REPOSITORY_ROOT, "semgrep").stderr
    binary = scanner / ("Scripts/semgrep.exe" if os.name == "nt" else "bin/semgrep")
    assert str(binary) in commands
    assert "uv run --locked --group dev research-repo-tools semgrep scan" in commands


def test_ci_requires_full_python_inventory_and_shared_baseline() -> None:
    """CI runs the iteration checks before both execution lanes."""
    recipes = inspect_justfile(REPOSITORY_ROOT).recipes
    assert [dependency["recipe"] for dependency in recipes["check"]["dependencies"]] == ["python-sync", "test-review-contracts", "_check-policy"]
    assert [dependency["recipe"] for dependency in recipes["ci"]["dependencies"]] == ["check", "_check-execution"]
    for parent, child in (
        ("_check-policy", "python-check"),
        ("_check-execution", "test-python"),
        ("_check-execution", "_check-semgrep"),
        ("_check-semgrep", "semgrep"),
        ("_check-semgrep", "semgrep-test"),
    ):
        assert child in {dependency["recipe"] for dependency in recipes[parent]["dependencies"]}
    assert recipes["python-check"]["body"] == [
        ["uv run --locked --offline --no-sync --no-python-downloads python scripts/rrt_release.py check"],
        ["uv run --locked --group dev research-repo-tools python check"],
    ]
    assert recipes["python-typecheck"]["body"] == [["uv run --locked --group dev research-repo-tools python typecheck"]]


def test_scanner_guard_rejects_executable_in_stale_environment(tmp_path: Path) -> None:
    """An executable alone must not authorize scanning against a stale lock."""
    scanner_environment = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", REPOSITORY_ROOT / ".venv"))
    stale = tmp_path / "stale scanner"
    uv = shutil.which("uv")
    just = shutil.which("just")
    assert uv is not None
    assert just is not None
    subprocess.run(  # noqa: S603 - real empty environment in a disposable fixture.
        [uv, "venv", "--python", str(scanner_environment / "bin/python"), str(stale)], check=True, capture_output=True, timeout=30
    )
    scanner = stale / "bin/semgrep"
    executable(scanner)

    def snapshot() -> dict[str, tuple[str, bytes | str]]:
        """Preserve object types, file bytes, and literal symlink targets."""
        return {
            str(path.relative_to(stale)): ("symlink", str(path.readlink()))
            if path.is_symlink()
            else ("file", path.read_bytes())
            if path.is_file()
            else ("directory", "")
            for path in stale.rglob("*")
            if path != stale / ".lock"
        }

    before = snapshot()
    result = subprocess.run(  # noqa: S603 - actual recipe validates the isolated stale environment without synchronizing it.
        [just, "_ensure-semgrep"],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(stale), "UV_OFFLINE": "1"},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "Run just python-sync" in result.stderr
    # uv may create its synchronization lock even when --check installs nothing.
    assert snapshot() == before


def test_scanner_guard_accepts_root_python_selector() -> None:
    """The real locked scanner check works when the site selects root Python 3.15."""
    just = shutil.which("just")
    assert just is not None
    result = subprocess.run(  # noqa: S603 - read-only locked check of the provisioned scanner environment.
        [just, "_ensure-semgrep"],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "UV_PYTHON": sys.executable, "UV_OFFLINE": "1"},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def policy_just(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Resolve real Just before putting the test's uv launcher first on PATH."""
    just = shutil.which("just")
    assert just is not None
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    return just


def _record_uv(tmp_path: Path, mode: str, **settings: object) -> Path:
    """Install the pinned uv stand-in and return this test's call log."""
    log = tmp_path / "launches.jsonl"
    version = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["required-version"].removeprefix("==")
    executable(tmp_path / "uv", "policy_uv", mode=mode, log=log, version=version, contract=CONTRACT_TESTS, **settings)
    return log


@pytest.mark.parametrize("options", [[], ["--dry-run"], ["--keep-root", "other checkout"], ["--apply", "--keep-root", "other checkout"]])
def test_cleanup_forwards_retention_and_requires_explicit_apply(tmp_path: Path, policy_just: str, options: list[str]) -> None:
    """Record the real Just invocation without ever launching a destructive operation."""
    log = _record_uv(tmp_path, "record")
    run_command(policy_just, ["clean", *options], cwd=REPOSITORY_ROOT, timeout=10)
    mode = [] if "--apply" in options or "--dry-run" in options else ["--dry-run"]
    assert [json.loads(line) for line in log.read_text().splitlines()] == [
        ["--version"],
        ["run", "--no-cache", "--locked", "--no-sync", "--no-python-downloads", "research-repo-tools", "clean", *mode, *options],
    ]


def test_python_sync_selects_one_environment_for_tooling_and_scanner(tmp_path: Path, policy_just: str) -> None:
    """Execute the real recipe and preserve the caller's shared environment."""
    log = _record_uv(tmp_path, "environment")
    scanner_environment = tmp_path / "scanner environment"
    result = subprocess.run(  # noqa: S603 - real recipe with a recording uv launcher; no packages are installed.
        [policy_just, "python-sync"],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "UV_PYTHON": sys.executable, "UV_PROJECT_ENVIRONMENT": str(scanner_environment)},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    root, helper = calls
    assert root["argv"] == ["sync", "--locked", "--group", "dev"]
    assert root["python"] == sys.executable
    assert root["environment"] == str(scanner_environment)
    assert helper["argv"] == ["run", "--locked", "--isolated", "--only-group", "tooling", "python", "-I", "scripts/import_probe.py", "tooling"]


def test_offline_helper_cache_is_independent_of_satisfied_project(tmp_path: Path) -> None:
    """Populate a new cache from a local wheel, disconnect the index, and retry."""
    uv, just = shutil.which("uv"), shutil.which("just")
    assert uv is not None
    assert just is not None
    source = tmp_path / "package"
    module = source / "src/research_repo_tools"
    module.mkdir(parents=True)
    (module / "__init__.py").touch()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "research-repo-tools"\nversion = "0.1.0"\n[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n', encoding="utf-8"
    )
    index = tmp_path / "index"
    package_index = index / "research-repo-tools"
    consumer = tmp_path / "consumer"
    (consumer / "scripts").mkdir(parents=True)
    shutil.copy2(REPOSITORY_ROOT / "scripts/import_probe.py", consumer / "scripts")
    shutil.copy2(REPOSITORY_ROOT / "justfile", consumer / "justfile")
    pin = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["required-version"]
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "cache-test"\nversion = "1.0"\nrequires-python = ">=3.15"\n'
        '[dependency-groups]\ntooling = ["research-repo-tools==0.1.0"]\ndev = [{include-group = "tooling"}]\n'
        f'[tool.uv]\nrequired-version = "{pin}"\n[[tool.uv.index]]\nurl = "{index.as_uri()}"\ndefault = true\n',
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "UV_CACHE_DIR": str(tmp_path / "setup cache"),
        "UV_PROJECT_ENVIRONMENT": str(consumer / ".venv"),
        "UV_PYTHON": sys.executable,
        "UV_NO_SYNC": "1",
        "UV_OFFLINE": "1",
    }

    def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, cwd=consumer, env=environment, capture_output=True, text=True, check=check, timeout=30)  # noqa: S603 - local fixture and pinned tools.

    run(uv, "build", "--wheel", "--out-dir", str(package_index), str(source))
    (wheel,) = package_index.glob("*.whl")
    (package_index / "index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>', encoding="utf-8")
    run(uv, "lock")
    run(uv, "sync", "--locked", "--group", "dev")
    environment["UV_CACHE_DIR"] = str(tmp_path / "branch cache")
    hidden = wheel.rename(tmp_path / wheel.name)
    run(uv, "sync", "--locked", "--group", "dev", "--check")
    cold = run(just, "python-sync", check=False)
    assert cold.returncode != 0
    assert wheel.name in cold.stderr
    hidden.rename(wheel)
    run(just, "python-sync")
    wheel.unlink()
    run(just, "python-sync")


@pytest.mark.parametrize(
    ("content", "diagnostic"),
    [
        ('"""Fixture."""\n\nvalue=1\n', "would be reformatted"),
        ('"""Fixture."""\n\nprint(undefined_value)\n', "F821"),
        ('"""Fixture."""\n\nvalue: int = "wrong"\n', "invalid-assignment"),
    ],
)
def test_shared_python_gate_checks_excluded_consumer_fixtures(tmp_path: Path, content: str, diagnostic: str) -> None:
    """The published command catches each failure even under native tool exclusions."""
    for name in ("pyproject.toml", ".python-version", "uv.lock"):
        shutil.copy2(REPOSITORY_ROOT / name, tmp_path)
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace("[tool.ruff]\n", '[tool.ruff]\nexclude = ["tests/semgrep"]\n'), encoding="utf-8")
    fixture = tmp_path / "tests/semgrep/negative.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(content, encoding="utf-8")
    git = shutil.which("git")
    executable = shutil.which("research-repo-tools")
    assert git is not None
    assert executable is not None
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True, capture_output=True)  # noqa: S603 - isolated consumer repository.
    result = subprocess.run(  # noqa: S603 - installed public checker against a disposable consumer fixture.
        [executable, "--root", str(tmp_path), "python", "check"], capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode != 0
    assert diagnostic in result.stdout + result.stderr, result.stdout + result.stderr
    assert fixture.read_text() == content


def test_python_fix_and_fixture_lint_use_disjoint_rrt_inventories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the real fixer and fixture lint without rewriting negative scanner inputs."""
    git = isolated_git(monkeypatch)
    run_command(git, ["init", "-q"], cwd=tmp_path, timeout=10)
    for name in ("justfile", "pyproject.toml", "uv.lock", ".python-version"):
        shutil.copy2(REPOSITORY_ROOT / name, tmp_path)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_SYNC", "1")
    inputs = [
        tmp_path / name
        for name in ("conftest.py", "agents/.agents/skills/a skill/scripts/sample.py", "scripts/nested/test_example.py", "tests/skills/example/test_example.py")
    ]
    for path in inputs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('"""Example."""\n\nimport os\n\nvalue=1\n', encoding="utf-8")
    run_command(git, ["add", "--", "conftest.py"], cwd=tmp_path, timeout=10)
    fixture = tmp_path / "tests/semgrep/negative/example.py"
    fixture.parent.mkdir(parents=True)
    original = b'"""Example."""\n\nimport os\n\nvalue=missing_name\n'
    fixture.write_bytes(original)

    run_command("just", ["python-fix"], cwd=tmp_path, timeout=30)
    for path in inputs:
        assert path.read_text(encoding="utf-8") == '"""Example."""\n\nvalue = 1\n'
    assert fixture.read_bytes() == original

    result = run_command("just", ["python-fixture-lint"], cwd=tmp_path, check=False, timeout=30)
    assert result.returncode != 0
    assert "F821" in result.stdout
    assert "F401" in result.stdout
    assert fixture.read_bytes() == original


def test_ci_runs_disjoint_prompt_and_remaining_test_phases_once(request: pytest.FixtureRequest) -> None:
    """Actual Just expansion partitions the inventory already collected by this run."""
    expanded = dry_run(REPOSITORY_ROOT, "ci")
    commands = expanded.stderr
    early_command = f"pytest {CONTRACT_TESTS}"
    remaining_command = f"pytest --ignore {CONTRACT_TESTS}"
    assert commands.count(early_command) == 1
    assert commands.count(remaining_command) == 1
    assert commands.index(early_command) < commands.index("scripts/skill_validate.py") < commands.index(remaining_command)
    contract_path = REPOSITORY_ROOT / CONTRACT_TESTS
    for item in request.session.items:
        is_contract = item.path == contract_path
        assert (item.get_closest_marker("review_contract") is not None) == is_contract, item.nodeid
        if "prompt_budgets" in item.name:
            assert is_contract, item.nodeid


@pytest.fixture
def policy_cases(tmp_path: Path) -> Path:
    """Keep child reports and worker markers beside an isolated copy."""
    return shutil.copyfile(FIXTURES / "policy_cases.py", tmp_path / "test_policy_cases.py")


def test_contract_gate_collects_only_its_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bounded early collector must not import other review-graph test modules."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-v")
    arguments = [CONTRACT_TESTS, "--collect-only", "-q", "--color=no"]
    report = tmp_path / "collection.json"
    monkeypatch.setenv("COLLECTION_REPORT", str(report))
    result = subprocess.run(  # noqa: S603 - only the explicit local contract module is collected.
        [sys.executable, "-m", "pytest", "-p", "scripts.fixtures.policy_cases", *arguments],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    unexpected, items = json.loads(report.read_bytes())
    assert not unexpected
    assert items
    contract_path = REPOSITORY_ROOT / CONTRACT_TESTS
    assert all(Path(path) == contract_path for path, _name in items)
    assert any("test_ordinary_validator_and_all_surface_prompt_budgets" in name for _path, name in items)


@pytest.mark.parametrize("failure", [False, True])
def test_worker_cleans_implicit_temp_directories_on_session_exit(tmp_path: Path, policy_cases: Path, *, failure: bool) -> None:
    """Observe real worker and child allocations before and after pytest teardown."""
    base = tmp_path / "worker"
    base.mkdir()
    sibling = base / "other-session"
    sibling.touch()
    result = subprocess.run(  # noqa: S603 - run only the local scratch fixture and repository conftest.
        [sys.executable, "-m", "pytest", "-q", "-p", "conftest", "-p", "no:cacheprovider", f"{policy_cases}::test_scratch"],
        cwd=REPOSITORY_ROOT,
        env={
            **os.environ,
            "PYTEST_ADDOPTS": "",
            "TMPDIR": str(base),
            "TEMP": str(base),
            "TMP": str(base),
            "SCRATCH_FAILURE": str(int(failure)),
            "REVIEW_GRAPH_USAGE_LEDGER": str(sibling),
            "CHILD_PID": str(sibling),
            "REPAIR_MARKER": str(sibling),
            "BLOCK_NETWORK": "1",
            "FAKE_LIBC": "1",
            "PLUGIN_CHECK_EXIT_CODE": "1",
            "FAIL_COMMAND": "1",
            "MUTATE_SOURCE": "1",
            "FORBID_INSTALL": "1",
            "OVERRIDE_PATH": "1",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == int(failure), result.stdout + result.stderr
    assert list(base.iterdir()) == [sibling]
    assert not sibling.read_bytes()
    for directory in json.loads(policy_cases.with_suffix(".json").read_bytes()):
        assert Path(directory).is_relative_to(base)
        assert not Path(directory).exists()


def test_capture_fixture_ignores_inherited_index_and_commit_signing(tmp_path: Path) -> None:
    external_index = tmp_path / "external.index"
    config = tmp_path / "gitconfig"
    config.write_text("[commit]\n\tgpgSign = true\n[gpg]\n\tprogram = missing-test-signing-program\n", encoding="utf-8")
    capture_test = "tests/skills/review-graph/test_capture_scope.py::test_selection_capture_preserves_union_across_staging_and_detects_ignore_changes"
    result = subprocess.run(  # noqa: S603 - exercise an existing disposable Git fixture with controlled external config.
        [sys.executable, "-m", "pytest", "-q", "--color=no", "--basetemp", str(tmp_path / "pytest"), "-p", "no:cacheprovider", capture_test],
        cwd=REPOSITORY_ROOT,
        env={
            **os.environ,
            "GIT_CONFIG_SYSTEM": str(config),
            "GIT_INDEX_FILE": str(external_index),
            "GIT_CONFIG_NOSYSTEM": "0",
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "commit.gpgSign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "gpg.program",
            "GIT_CONFIG_VALUE_1": "missing-test-signing-program",
            "GIT_CONFIG_PARAMETERS": "'commit.gpgSign'='true' 'gpg.program'='missing-test-signing-program'",
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert not external_index.exists()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


@pytest.mark.parametrize("workers", [pytest.param(None, id="default"), "2", "0"])
def test_focused_selection_forwards_arguments_once(tmp_path: Path, policy_just: str, monkeypatch: pytest.MonkeyPatch, workers: str | None) -> None:
    """Real Just preserves selector arguments and runs each phase once."""
    if workers is None:
        monkeypatch.delenv("DOTFILES_TEST_WORKERS", raising=False)
    else:
        monkeypatch.setenv("DOTFILES_TEST_WORKERS", workers)
    log = _record_uv(tmp_path, "record")
    selection = [str(tmp_path / "test quoted.py"), "-k", "selected or other", "--durations=25", "-n", "0"]
    result = subprocess.run(  # noqa: S603 - real recipe uses a recording launcher instead of running tests.
        [policy_just, "test-python", *selection], cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=False, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [json.loads(line) for line in log.read_text().splitlines()] == [
        ["--version"],
        ["run", "--locked", "pytest", CONTRACT_TESTS, "-n", "0"],
        ["sync", "--locked", "--group", "dev"],
        ["run", "--locked", "--isolated", "--only-group", "tooling", "python", "-I", "scripts/import_probe.py", "tooling"],
        ["run", "--locked", "pytest", "--ignore", CONTRACT_TESTS, "-n", workers or "4", "--dist", "worksteal", "--max-worker-restart", "0", *selection],
    ]


def test_prompt_regression_stops_recipe_before_remaining_tests(tmp_path: Path, policy_cases: Path, policy_just: str) -> None:
    """An actual budget assertion survives recipe propagation without starting phase two."""
    selection = f"{policy_cases}::test_regression"
    graph_scripts = REPOSITORY_ROOT / "agents/.agents/skills/review-graph/scripts"
    log = _record_uv(tmp_path, "budget", scripts=graph_scripts, test=selection)
    result = subprocess.run(  # noqa: S603 - isolated launcher injects a failing budget, never edits reviewed instructions.
        [policy_just, "test-python"], cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "ordinary coordinator prompt proxy is" in result.stdout
    assert [json.loads(line) for line in log.read_text().splitlines()] == [["--version"], ["run", "--locked", "pytest", CONTRACT_TESTS, "-n", "0"]]


def test_parallel_recipe_runs_every_case_and_propagates_worker_failure(tmp_path: Path, policy_cases: Path, policy_just: str) -> None:
    """Real workers retain passing cases and an intentional assertion failure."""
    delegations = _record_uv(tmp_path, "parallel")
    selection = f"{policy_cases}::test_case"
    report = tmp_path / "results.xml"
    unrelated_temp_root = tmp_path / "unrelated-pytest-runs"
    unrelated_temp_root.mkdir()
    result = subprocess.run(  # noqa: S603 - the contract gate is stubbed; real workers execute an isolated failing fixture.
        [policy_just, "test-python", selection, "-n", "2", "--color=no", f"--junitxml={report}", f"--basetemp={tmp_path / 'nested-pytest'}"],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "PYTEST_ADDOPTS": "", "PYTEST_DEBUG_TEMPROOT": str(unrelated_temp_root)},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    assert "intentional parallel regression" in result.stdout
    arguments = [json.loads(line) for line in delegations.read_text().splitlines()]
    assert len(arguments) == 1
    assert selection in arguments[0]
    cases = list(ET.parse(report).iter("testcase"))  # noqa: S314 - generated by this local pytest fixture, never supplied externally.
    assert {case.attrib["name"] for case in cases} == {f"test_case[{index}]" for index in range(8)}
    assert len(cases) == 8
    assert sum(case.find("failure") is not None for case in cases) == 1
    assert not any(case.find("skipped") is not None or case.find("error") is not None for case in cases)
    assert {path.name for path in tmp_path.glob("executed-*")} == {f"executed-{index}" for index in range(8)}
    assert {(tmp_path / f"executed-{index}").read_text() for index in range(8)} == {"gw0", "gw1"}
    assert list(unrelated_temp_root.iterdir()) == []
