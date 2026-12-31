"""Read-only preflight diagnostics and a confined execution of the general planning example."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import review_graph_preflight as preflight
import review_graph_runtime as runtime
from capture_scope import _scope_data
from graph_tool import install_tool
from review_graph_bootstrap import main as bootstrap_main
from review_graph_receipts import stage_receipt
from review_graph_schema import SchemaValidationError
from review_graph_starter import starter_template
from test_support_review_graph import _run_fixture_launch
from test_support_review_graph_scheduling import _preflight_request
from test_support_review_graph_sessions import _fixture


def _executable(path: Path) -> None:
    """Install an executable Python stub whose exit code exposes an accidental launch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    install_tool(path)
    path.chmod(0o755)


@pytest.fixture(autouse=True)
def _clear_uv_launch_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select project and isolation settings only from the synthetic launch."""
    for name in ("UV_WORKING_DIR", "UV_PROJECT_ENVIRONMENT", "UV_PROJECT", "UV_ENV_FILE", "UV_NO_ENV_FILE", "UV_ISOLATED", "UV_NO_PROJECT"):
        monkeypatch.delenv(name, raising=False)


def _uv_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Build a uv preflight request and install a guard against starting subprocesses."""
    request = _preflight_request(tmp_path)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=["just check ci", "just coverage-rust coverage-summary"], working_directories=[str(tmp_path)] * 2)
    request["command_policy"] = [{"command": command, "disposition": "allowed", "reason": "inspected nested locked uv recipes"} for command in unit["commands"]]
    host = tmp_path / "host-bin"
    for name in ("env", "uv", "just"):
        _executable(host / name)
    monkeypatch.setenv("PATH", str(host))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "0.1.0"\nrequires-python = ">=3.14"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text('version = 1\nrevision = 3\nrequires-python = ">=3.14"\n', encoding="utf-8")
    environment = tmp_path / "configured-env"
    directory = environment / "bin"
    directory.mkdir(parents=True)
    (environment / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).resolve().parent}\n", encoding="utf-8")
    (directory / "python").symlink_to(Path(sys.executable).resolve())
    _executable(directory / "pytest")
    request["execution_prerequisites"][0].update(
        executables=["just", "uv"], uv_projects=[{"project_directory": ".", "environment_path": "configured-env", "executables": ["python", "pytest"]}]
    )

    def forbidden_launch(*_args: Any, **_kwargs: Any) -> None:
        """Fail the test if preflight attempts to start a process."""
        pytest.fail("preflight must not launch a process, sync, or download")

    monkeypatch.setattr(subprocess, "Popen", forbidden_launch)
    return request


def test_cache_observation_distinguishes_missing_directories_and_dangling_links(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert preflight.cache_observation(cache / "child")["accessible"]
    cache.symlink_to(tmp_path / "missing", target_is_directory=True)
    assert not preflight.cache_observation(cache)["accessible"]
    assert not preflight.cache_observation(cache / "child")["accessible"]


@pytest.mark.parametrize(
    ("launch", "isolated", "ready"),
    [
        ("uv tool run pytest", None, False),
        ("uv run check.py", None, False),
        ("uv run python", None, True),
        ("uv run --no-project python", None, False),
        ("uv run --no_workspace python", None, False),
        ("uv run python check.py", None, True),
        ("UV_ISOLATED=1 uv run python", None, False),
        ("uv run python", "true", False),
        ("uv run python", "0", True),
        ("env -u UV_ISOLATED uv run python", "1", True),
        ("UV_NO_PROJECT=1 uv run python", None, False),
        ("UV_NO_PROJECT=off uv run python", None, True),
        ("UV_NO_PROJECT=On uv run python", None, False),
        ("uv run python", "NO", True),
        ("uv run python", "yes", False),
        ("uv run python", "f", True),
        ("UV_PROJECT=.. uv run python", None, False),
        ("UV_PROJECT=.. uv run --project . python", None, True),
        ("UV_ENV_FILE=overrides.env uv run python", None, False),
        ("UV_ENV_FILE=overrides.env uv run --no-env-file python", None, True),
        ("UV_NO_ENV_FILE=On uv run --env-file overrides.env python", None, True),
        ("UV_NO_ENV_FILE=off uv run --env-file overrides.env python", None, False),
        ("uv run --env-file overrides.env --no-env-file python", None, True),
        ("UV_ENV_FILE=overrides.env uv run python --no-env-file", None, False),
        ("uv run -s check.py", None, False),
        ("uv run python --isolated check.py", None, True),
    ],
)
def test_only_project_launches_can_use_project_only_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch: str, isolated: str | None, *, ready: bool
) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    (tmp_path / "check.py").write_text("# /// script\n# dependencies = []\n# ///\n")
    if isolated is not None:
        monkeypatch.setenv("UV_ISOLATED", isolated)
    command = f"env UV_PROJECT_ENVIRONMENT=configured-env {launch}"
    request["plan"]["coalesced_validation_units"][0].update(commands=[command], working_directories=[str(tmp_path)])
    request["command_policy"] = [{"command": command, "disposition": "allowed", "reason": "tool environment"}]
    request["execution_prerequisites"][0]["child_executables"] = ["pytest"]
    report = runtime.preflight_validation(request)
    assert report["status"] == ("ready" if ready else "blocked")
    assert not any(note.startswith(("UV_ISOLATED:", "UV_NO_PROJECT:", "UV_PROJECT:", "UV_ENV_FILE:")) for note in report["units"][0]["warnings"])
    if not ready:
        assert "launch environment could not be verified" in str(report["units"][0]["launch_blockers"])


@pytest.mark.parametrize("launcher", ["bare", "standalone", "uv", "override", "missing-cache"])
def test_children_use_launch_path_and_cache_without_starting_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str) -> None:
    environment = tmp_path / "configured-env"
    executable = environment / "bin/python"
    package = environment / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/fixture_package.py"
    package.parent.mkdir(parents=True)
    package.write_text("AVAILABLE = True\n")
    with monkeypatch.context() as patch:
        request = _uv_request(tmp_path, patch)
    subprocess.run([str(executable), "-I", "-B", "-c", "import fixture_package"], check=True)  # noqa: S603 - isolated synthetic package import
    _executable(environment / "bin/fixture-tool")
    monkeypatch.setenv("PATH", str(tmp_path / "host-bin"))
    cache = tmp_path / "cache"
    if launcher == "missing-cache":
        cache.write_text("file")
    command = ["env", f"UV_CACHE_DIR={cache}"]
    prerequisite = request["execution_prerequisites"][0]
    prerequisite.update(child_executables=["python", "fixture-tool"], cache_variables=["UV_CACHE_DIR"])
    if launcher == "uv":
        command.extend(["UV_PROJECT_ENVIRONMENT=configured-env", "uv", "run", "--locked", "--no-sync", "python"])
        prerequisite["executables"] = ["env", "uv"]
    else:
        if launcher in {"override", "missing-cache"}:
            command.append(f"PATH={environment / 'bin'}")
        if launcher == "standalone":
            del prerequisite["child_executables"]
        command.append(str(executable))
        prerequisite["executables"] = ["env", str(executable)]
        del prerequisite["uv_projects"]
    launch = shlex.join([*command, "-B", "-m", "pytest", "-p", "no:cacheprovider"])
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=[launch], working_directories=[str(tmp_path)])
    request["command_policy"] = [{"command": launch, "disposition": "allowed", "reason": "isolated fixture"}]
    before = deepcopy(request)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("launched during preflight"))
    report = runtime.preflight_validation(request)
    assert before == request
    saved = tmp_path / "preflight.json"
    saved.write_text(json.dumps(report))
    receipt = stage_receipt("preflight-validation", saved, report)
    assert str(tmp_path / "host-bin") not in json.dumps(receipt)
    assert report["status"] == ("blocked" if launcher in {"bare", "missing-cache"} else "ready")
    if launcher in {"bare", "standalone"}:
        assert "virtualenv" in str(receipt["validation_warnings"])
    if launcher == "bare":
        assert "fixture-tool" in str(receipt["execution_blockers"])
    elif launcher == "missing-cache":
        assert "UV_CACHE_DIR" in str(receipt["execution_blockers"])
    elif launcher in {"uv", "override"}:
        assert report["units"][0]["executor_observations"]["launches"][0]["missing_children"] == []


def _tree_snapshot(root: Path) -> dict[str, Any]:
    """Capture metadata, file contents, and symlink targets for detecting preflight writes."""
    return {
        str(path.relative_to(root)): (
            (path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns),
            path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def test_locked_uv_template_resolves_environment_without_ambient_python_or_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    assert shutil.which("python") is None
    before = _tree_snapshot(tmp_path)

    report = runtime.preflight_validation(request)

    assert report["status"] == "ready"
    assert _tree_snapshot(tmp_path) == before
    observations = report["units"][0]["executor_observations"]
    assert [item["executable"] for item in observations["host_executables"]] == ["just", "uv"]
    project = observations["uv_projects"][0]
    assert project["environment_path"] == str(tmp_path / "configured-env")
    assert [item["executable"] for item in project["executables"]] == ["python", "pytest"]
    assert project["executables"][0]["resolved_path"] == str(Path(sys.executable).resolve())
    assert all(item["available"] for item in project["executables"])
    assert not report["cache_checks"]
    assert any("Multi-command" in warning for warning in report["units"][0]["warnings"])


def test_uv_console_tool_requires_environment_interpreter_even_when_not_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    request["execution_prerequisites"][0]["uv_projects"][0]["executables"] = ["pytest"]
    (tmp_path / "configured-env" / "bin" / "python").unlink()
    _executable(tmp_path / "host-bin" / "python")
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    observations = report["units"][0]["executor_observations"]["uv_projects"][0]["executables"]
    assert not observations[0]["available"]
    assert observations[1]["available"]
    assert any("/bin/python" in blocker for blocker in report["units"][0]["execution_blockers"])


def test_uv_tool_names_are_normalized_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    request["execution_prerequisites"][0]["uv_projects"][0]["executables"] = ["pytest", "python", "pytest"]
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    observations = report["units"][0]["executor_observations"]["uv_projects"][0]["executables"]
    assert [item["executable"] for item in observations] == ["python", "pytest"]


@pytest.mark.parametrize("suffix", [".exe", ".com", ".bat", ".cmd"])
@pytest.mark.parametrize("explicit_suffix", [False, True])
def test_windows_environment_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, explicit_suffix: bool) -> None:
    """Model Windows discovery on the host; this is not native Windows execution."""
    request = _uv_request(tmp_path, monkeypatch)
    directory = tmp_path / "configured-env" / "Scripts"
    (directory.parent / "bin").rename(directory)
    (directory / "python").rename(directory / "python.exe")
    (directory / "pytest").rename(directory / f"pytest{suffix}")
    if explicit_suffix:
        request["execution_prerequisites"][0]["uv_projects"][0]["executables"] = [f"pytest{suffix}"]
    monkeypatch.setattr(preflight, "os", SimpleNamespace(name="nt", access=os.access, X_OK=os.X_OK))
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    observations = report["units"][0]["executor_observations"]["uv_projects"][0]["executables"]
    assert [item["path"] for item in observations] == [str(directory / "python.exe"), str(directory / f"pytest{suffix}")]


@pytest.mark.parametrize("missing", ["python", "pytest"])
def test_windows_environment_discovery_does_not_fall_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    directory = tmp_path / "configured-env" / "Scripts"
    _executable(directory / ("pytest.exe" if missing == "python" else "python.exe"))
    _executable(tmp_path / "host-bin" / f"{missing}.exe")
    monkeypatch.setattr(preflight, "os", SimpleNamespace(name="nt", access=os.access, X_OK=os.X_OK))
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    observations = report["units"][0]["executor_observations"]["uv_projects"][0]["executables"]
    assert [item["executable"] for item in observations if not item["available"]] == [missing]
    assert any(str(directory / f"{missing}.exe") in blocker for blocker in report["units"][0]["execution_blockers"])


@pytest.mark.parametrize(
    "metadata",
    [
        "foo = 1",
        'requires-python = ">=3.14"',
        "version = 1",
        'version = "1"\nrequires-python = ">=3.14"',
        'version = true\nrequires-python = ">=3.14"',
        "version = 1\nrequires-python = 314",
    ],
)
def test_uv_lock_requires_typed_header_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    (tmp_path / "uv.lock").write_text(metadata, encoding="utf-8")
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    assert any("expected integer version and string requires-python" in blocker for blocker in report["units"][0]["execution_blockers"])


@pytest.mark.parametrize("metadata", ['[tool.uv.workspace]\nmembers = ["packages/*"]', '[dependency-groups]\ndev = ["pytest"]'])
def test_uv_preflight_accepts_projectless_metadata_and_optional_lock_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    (tmp_path / "pyproject.toml").write_text(metadata, encoding="utf-8")
    (tmp_path / "uv.lock").write_text('version = 1\nrequires-python = ">=3.14"\n', encoding="utf-8")
    assert runtime.preflight_validation(request)["status"] == "ready"


def test_uv_project_availability_cannot_satisfy_another_declared_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    request["execution_prerequisites"][0]["uv_projects"].append({"project_directory": ".", "environment_path": "another-env", "executables": ["pytest"]})
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    observations = report["units"][0]["executor_observations"]["uv_projects"]
    assert not observations[0]["blockers"]
    assert any("another-env" in blocker for blocker in observations[1]["blockers"])


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [
        ("environment", "uv project environment unavailable"),
        ("lock", "uv project metadata unavailable"),
        ("metadata", "uv project metadata unavailable"),
        ("configuration", "has no Python home"),
        ("interpreter", "uv project executable unavailable"),
        ("broken-interpreter", "uv project executable unavailable"),
        ("tool", "uv project executable unavailable"),
        ("non-executable", "uv project executable unavailable"),
    ],
)
def test_invalid_uv_environment_blocks_without_ambient_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str, diagnostic: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    environment = tmp_path / "configured-env"
    if defect == "environment":
        request["execution_prerequisites"][0]["uv_projects"][0]["environment_path"] = "missing-env"
    elif defect == "lock":
        (tmp_path / "uv.lock").unlink()
    elif defect == "metadata":
        (tmp_path / "pyproject.toml").write_text("invalid [", encoding="utf-8")
    elif defect == "configuration":
        (environment / "pyvenv.cfg").write_text("version = 3.14\n", encoding="utf-8")
    elif defect in {"interpreter", "broken-interpreter"}:
        (environment / "bin" / "python").unlink()
        if defect == "broken-interpreter":
            (environment / "bin" / "python").symlink_to(tmp_path / "absent-python")
        _executable(tmp_path / "host-bin" / "python")
    else:
        tool = environment / "bin" / "pytest"
        if defect == "tool":
            tool.unlink()
        else:
            tool.chmod(0o644)
        _executable(tmp_path / "host-bin" / "pytest")
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    unit = report["units"][0]
    assert any(diagnostic in blocker for blocker in unit["execution_blockers"])
    assert unit["configuration_errors"] == unit["repository_findings"] == []


@pytest.mark.parametrize("kind", ["missing", "non-executable", "different", "matching"])
def test_configured_interpreter_path_must_match_existing_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    project = request["execution_prerequisites"][0]["uv_projects"][0]
    configured = tmp_path / "selected-python"
    if kind == "matching":
        configured.symlink_to(Path(sys.executable).resolve())
    elif kind in {"non-executable", "different"}:
        _executable(configured)
        if kind == "non-executable":
            configured.chmod(0o644)
    project["configured_python"] = "selected-python"
    report = runtime.preflight_validation(request)
    assert report["status"] == ("ready" if kind == "matching" else "blocked")
    observation = report["units"][0]["executor_observations"]["uv_projects"][0]["configured_python"]
    assert observation["matches_environment"] == (kind == "matching")
    if kind != "matching":
        assert any("configured uv interpreter" in blocker for blocker in report["units"][0]["execution_blockers"])


@pytest.mark.parametrize("blocker", ["host", "native", "cache"])
def test_uv_availability_does_not_satisfy_other_executor_prerequisites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    if blocker == "host":
        (tmp_path / "host-bin" / "uv").unlink()
        _executable(tmp_path / "configured-env" / "bin" / "uv")
        diagnostic = "executor executable unavailable: uv"
    elif blocker == "native":
        request["execution_prerequisites"][0].update(native_available=False, reason="required native runner unavailable")
        diagnostic = "native environment unavailable"
    else:
        request["cache_paths"] = [".uv-cache"]

        def denied(_path: Path) -> None:
            msg = "cache traversal denied"
            raise PermissionError(msg)

        monkeypatch.setattr(runtime.os, "scandir", denied)
        diagnostic = "executor cache is inaccessible"
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    unit = report["units"][0]
    assert unit["executor_observations"]["uv_projects"][0]["blockers"] == []
    assert any(diagnostic in reason for reason in unit["execution_blockers"])
    if blocker == "cache":
        assert not report["cache_checks"][0]["accessible"]


def test_hosted_obligation_remains_blocked_without_inspecting_local_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    request["plan"]["coalesced_validation_units"][0].update(commands=[], working_directories=[], canonical_recipe=None)
    request["execution_prerequisites"][0]["uv_projects"][0]["environment_path"] = "missing-env"
    report = runtime.preflight_validation(request)
    assert report["status"] == "blocked"
    unit = report["units"][0]
    assert not unit["warnings"]
    assert unit["execution_blockers"] == ["no local command; retain the hosted or unexecutable obligation as blocked"]
    assert unit["executor_observations"] == {"host_executables": [], "uv_projects": []}


def test_uv_projects_resolve_relative_to_declared_workspace_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    project = tmp_path / "workspace"
    project.mkdir()
    for name in ("pyproject.toml", "uv.lock", "configured-env"):
        (tmp_path / name).rename(project / name)
    declaration = request["execution_prerequisites"][0]["uv_projects"][0]
    declaration["project_directory"] = "workspace"
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    assert report["units"][0]["executor_observations"]["uv_projects"][0]["environment_path"] == str(project / "configured-env")
    declaration["environment_path"] = str(project / "configured-env")
    assert runtime.preflight_validation(request)["status"] == "ready"


@pytest.mark.parametrize("name", ["", "../python", "/bin/python", "bin/python", "python -m pytest"])
def test_uv_template_rejects_paths_and_commands_in_tool_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    request["execution_prerequisites"][0]["uv_projects"][0]["executables"] = [name]
    with pytest.raises(SchemaValidationError, match="uv_projects"):
        runtime.preflight_validation(request)


def test_published_uv_template_requires_only_environment_path_and_tool_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    example_path = Path(runtime.__file__).parents[1] / "references" / "runtime-operation-examples-v1.json"
    example = json.loads(example_path.read_text(encoding="utf-8"))["preflight-validation"]["execution_prerequisites"][0]
    example["node_id"] = request["execution_prerequisites"][0]["node_id"]
    (tmp_path / "configured-env").rename(tmp_path / ".venv")
    request["execution_prerequisites"] = [example]
    assert runtime.preflight_validation(request)["status"] == "ready"


def test_general_preflight_warns_before_confined_just_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _uv_request(tmp_path, monkeypatch)
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(commands=["just check"], working_directories=[str(tmp_path)], environment="UV_CACHE_DIR=.uv-cache")
    request["command_policy"] = [{"command": "just check", "disposition": "allowed", "reason": "inspected uv lock --check"}]
    request["cache_paths"] = [".uv-cache"]
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / ".uv-cache"))
    before, tree = deepcopy(request), _tree_snapshot(tmp_path)
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready"
    assert report["cache_checks"][0]["accessible"]
    assert request == before
    assert _tree_snapshot(tmp_path) == tree
    observed = report["units"][0]
    assert not observed["blockers"]
    assert not observed["repository_findings"]
    warnings = observed["warnings"]
    assert any("UV_CACHE_DIR" in note and "XDG_CACHE_HOME" in note for note in warnings)
    assert any(str(tmp_path / ".uv-cache") in note and "write grants" in note for note in warnings)
    assert any("bound recovery log" in note and "artifact_paths" in note for note in warnings)
    saved = tmp_path / "preflight.json"
    saved.write_text(json.dumps(report))
    assert stage_receipt("preflight-validation", saved, report)["validation_warnings"] == {unit["node_id"]: warnings}


@pytest.mark.parametrize(
    ("command", "destination"),
    [
        ("env CARGO_TARGET_DIR=elsewhere uv run --locked --group dev research-repo-tools semgrep scan --include '*.py'", "target/security/semgrep"),
        ("uv tool run research-repo-tools semgrep scan", "target/security/semgrep"),
        ("uv tool run --from research-repo-tools -- research-repo-tools semgrep scan --output checks/out", "checks/out"),
        ("research-repo-tools semgrep scan --include '*.py' --output 'private tree/reports'", "private tree/reports"),
        ("uv --directory sub run -- research-repo-tools semgrep scan --output=out/current --include '*.py'", "sub/out/current"),
        ("research-repo-tools --root sub semgrep scan --include '*.py'", "sub/target/security/semgrep"),
    ],
)
def test_semgrep_scan_needs_its_sibling_writes(tmp_path: Path, command: str, destination: str) -> None:
    raw = _preflight_request(tmp_path)["plan"]["coalesced_validation_units"][0]
    raw["commands"] = [f"{command} > scan.log 2>&1"]
    unit = runtime._validation_unit(raw)
    output = tmp_path / destination
    marker = output.with_name(output.name + ".attempt.json")
    output.mkdir(parents=True)
    marker.write_bytes(b"previous attempt")
    before = _tree_snapshot(tmp_path)
    grants = {str(output): "directory", str(marker): "file", str(tmp_path / "scan.log"): "log"}
    original = grants.copy()
    warnings = preflight.validation_warnings(unit, grants)
    assert any(str(marker) in note and "temporary" in note and str(output.parent) in note for note in warnings)
    assert grants == original
    covered = preflight.validation_warnings(unit, {str(output.parent): "directory", str(tmp_path / "scan.log"): "log"})
    assert not any("Semgrep" in note for note in covered)
    assert _tree_snapshot(tmp_path) == before


@pytest.mark.parametrize("defect", ["none", "quoted", "uv", "xdg", "missing-xdg", "redirect", "report", "directory", "no-redirect", "stdout-only"])
def test_cache_and_log_warnings_use_exact_unit_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    request = _uv_request(repo, monkeypatch)
    root = tmp_path / ("private > outputs" if defect == "quoted" else "private ' outputs")
    root.mkdir()
    uv, xdg, log = root / "uv", root / "xdg", root / "ci.log"
    if defect == "directory":
        log.mkdir()
    overrides = [f"UV_CACHE_DIR={root / 'uv-other' if defect == 'uv' else uv / 'nested'}", f"XDG_CACHE_HOME={log if defect == 'xdg' else xdg}"]
    if defect == "missing-xdg":
        overrides.pop()
    target = root / "other.log" if defect == "redirect" else log
    command = shlex.join(["env", *overrides, "just", "check"])
    if defect != "no-redirect":
        command += f" > {shlex.quote(str(target))}"
        if defect != "stdout-only":
            command += " 2>&1"
    artifacts = [(uv, "cache"), (xdg, "cache"), (log, "report" if defect == "report" else "log")]
    unit = request["plan"]["coalesced_validation_units"][0]
    unit.update(
        commands=[command],
        working_directories=[str(repo)],
        isolation_root=str(root),
        allowed_artifacts=[
            {"path": str(path), "kind": kind, "repository_status": "outside-repository", "status_source": "isolated-output-directory"}
            for path, kind in artifacts
        ],
    )
    request["cache_paths"] = [str(uv), str(xdg)]
    request["command_policy"] = [{"command": command, "disposition": "allowed", "reason": "inspected fixture"}]
    before = _tree_snapshot(tmp_path)
    report = runtime.preflight_validation(request)
    assert _tree_snapshot(tmp_path) == before
    assert report["status"] == "ready"
    warnings = report["units"][0]["warnings"]
    if defect in {"none", "quoted"}:
        assert not warnings
    else:
        expected = {"uv": "UV_CACHE_DIR", "xdg": "XDG_CACHE_HOME", "missing-xdg": "XDG_CACHE_HOME"}.get(defect, "bound recovery log")
        assert len(warnings) == 1
        assert expected in warnings[0]


@pytest.mark.parametrize(
    "command",
    [
        "uv lock --check --cache-dir other/uv",
        "uv.exe --cache-dir other/uv run pytest",
        "env.exe UV_CACHE_DIR=own C:/tools/UVX.EXE --cache-dir other/uv tool",
        "env UV_CACHE_DIR=other/uv uv run python demo.py --cache-dir own",
        "UV_CACHE_DIR=own uv run --python 3.14 --cache-dir other/uv pytest",
        "env UV_CACHE_DIR=own uv run --project . --cache-dir other/uv python demo.py",
        "env UV_CACHE_DIR=own uv run --locked --group dev --cache-dir=other/uv python -V",
        "env UV_CACHE_DIR=own uv run --trusted-host localhost --cache-dir other/uv python",
        "env UV_CACHE_DIR=own uvx --constraint pins.txt --cache-dir other/uv tool",
        "uv --directory other --cache-dir uv lock --check",
        "env UV_CACHE_DIR=uv uv run --directory=other python --directory own",
        "env UV_WORKING_DIR=other UV_CACHE_DIR=uv uv lock --check",
        "env UV_CACHE_DIR=own uvx --from package --cache-dir other/uv tool",
        "env UV_CACHE_DIR=other/uv uv run --python 3.14 python demo.py --cache-dir own",
    ],
)
def test_direct_uv_cannot_borrow_another_units_cache_grant(tmp_path: Path, command: str) -> None:
    request = _preflight_request(tmp_path)
    raw = request["plan"]["coalesced_validation_units"][0]
    raw.update(commands=[f"{command} > ci.log 2>&1"])
    unit = runtime._validation_unit(raw)
    grants = {str(tmp_path / "ci.log"): "log", str(tmp_path / "own"): "directory"}
    sibling = str(tmp_path / "other")
    checks = [{"path": sibling}, {"path": str(tmp_path / "own")}]
    assert not preflight.unclaimed_caches(checks, {unit.node_id: grants, "sibling": {sibling: "directory"}})
    (warning,) = preflight.validation_warnings(unit, grants)
    assert str(tmp_path / "other/uv") in warning
    assert "write grants" in warning


@pytest.mark.parametrize(
    ("command", "executables", "variable"), [("env.exe UV_CACHE_DIR=own just.exe check", [], "XDG_CACHE_HOME"), ("check", [r"C:\tools\uv.exe"], "UV_CACHE_DIR")]
)
def test_windows_cache_warnings(tmp_path: Path, command: str, executables: list[str], variable: str) -> None:
    raw = _preflight_request(tmp_path)["plan"]["coalesced_validation_units"][0]
    raw["commands"] = [f"{command} > ci.log 2>&1"]
    grants = {str(tmp_path / "ci.log"): "log", str(tmp_path / "own"): "directory"}
    (warning,) = preflight.validation_warnings(runtime._validation_unit(raw), grants, {"executables": executables})
    assert variable in warning


def test_uv_directory_keeps_absolute_caches_and_shell_redirects_at_their_original_paths(tmp_path: Path) -> None:
    raw = _preflight_request(tmp_path)["plan"]["coalesced_validation_units"][0]
    cache = tmp_path / "private cache"
    raw["commands"] = [f"uv --directory other --cache-dir {shlex.quote(str(cache))} lock --check > ci.log 2>&1"]
    grants = {str(tmp_path / "ci.log"): "log", str(cache): "directory"}
    assert not preflight.validation_warnings(runtime._validation_unit(raw), grants)


@pytest.mark.parametrize("reset", ["-i", "--ignore-environment", "--unset=XDG_CACHE_HOME", "-u XDG_CACHE_HOME", "-uXDG_CACHE_HOME"])
def test_env_reset_clears_only_inherited_cache_settings(tmp_path: Path, reset: str) -> None:
    raw = _preflight_request(tmp_path)["plan"]["coalesced_validation_units"][0]
    raw["commands"] = [f"UV_CACHE_DIR=own XDG_CACHE_HOME=own env {reset} UV_CACHE_DIR=own just check > ci.log 2>&1"]
    grants = {str(tmp_path / "ci.log"): "log", str(tmp_path / "own"): "directory"}
    (warning,) = preflight.validation_warnings(runtime._validation_unit(raw), grants)
    assert "XDG_CACHE_HOME" in warning


def _general_gate(tmp_path: Path, mode: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Give uv a real locked project and ungranted, disposable ambient caches."""
    capture, choices = _fixture(tmp_path)
    repo = Path(capture["repository_root"])
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.14"\n')
    (repo / "justfile").write_text('check:\n    @echo "$XDG_CACHE_HOME"\n    uv lock --check\n')
    uv = shutil.which("uv")
    assert uv is not None
    env = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    env.update(UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS="never", UV_OFFLINE="1", XDG_CACHE_HOME=str(tmp_path / "ambient-xdg"))
    subprocess.run([uv, "lock"], cwd=repo, env={**env, "UV_CACHE_DIR": str(tmp_path / "setup")}, check=True, capture_output=True, timeout=30)  # noqa: S603
    env["UV_CACHE_DIR"] = str(tmp_path / "ambient-uv")
    capture = _scope_data("git", repo, "branch", capture["merge_base"], capture["requested_paths"])
    template = starter_template(capture, choices)
    reference = Path(runtime.__file__).parents[1] / "references"
    example = (reference / "validation-preflight.md").read_text().split("### General Planning Example")[1].split("```json")[1].split("```")[0]
    policy = json.loads((reference / "runtime-operation-examples-v1.json").read_bytes())["preflight-validation"]["command_policy"][0]
    documented = json.loads(example)["validation_requirements"][0]
    assert documented["commands"] == [policy["command"]]
    placeholder = documented["isolation_root"]
    root = tmp_path / "validation"
    root.mkdir()
    template.update(json.loads(example.replace(placeholder, json.dumps(str(root))[1:-1])))
    requirement = template["validation_requirements"][0]
    if mode != "ambient":
        # Quote literal operands when the fixture's temporary parent contains shell metacharacters.
        command, log = policy["command"].removesuffix(" 2>&1").split(" > ")
        argv = [word.replace(placeholder, str(root)) for word in shlex.split(command)]
        if mode == "denied":
            argv[1] = f"UV_CACHE_DIR={env['UV_CACHE_DIR']}"
        requirement["commands"] = [f"{shlex.join(argv)} > {shlex.quote(log.replace(placeholder, str(root)))} 2>&1"]
    else:
        requirement.update(commands=["just check"], allowed_artifacts=[], expected_evidence="exit status and timing receipt")
    source, inputs, output = (tmp_path / name for name in ("capture.json", "general.json", "bundle.json"))
    source.write_text(json.dumps(capture))
    inputs.write_text(json.dumps(template))
    assert bootstrap_main(["--capture", str(source), "--input", str(inputs), "--output", str(output)]) == 0
    bundle = json.loads(output.read_bytes())
    assert bundle["plan"]["coalesced_validation_units"][0]["commands"] == requirement["commands"]
    return bundle, env


@pytest.mark.parametrize("mode", ["ambient", "private", "denied"])
def test_general_bootstrap_early_gate_diagnostics(tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str) -> None:
    bundle, env = _general_gate(tmp_path, mode)
    root = tmp_path / "validation"
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["validation_warnings"] == bundle["validation_warnings"]
    assert "Semgrep" in receipt["validation_guidance"]
    assert "aggregate" in receipt["validation_guidance"]
    (node,) = bundle["plan"]["pre_review_validation_nodes"]
    (unit,) = bundle["plan"]["coalesced_validation_units"]
    request = {
        "plan": bundle["plan"],
        "repository_root": bundle["materialization_input"]["repository_root"],
        "cache_paths": [item["path"] for item in unit["allowed_artifacts"] if item["kind"] == "cache"],
        "command_policy": [{"command": unit["commands"][0], "disposition": "allowed", "reason": "offline lock check in disposable project"}],
        "execution_prerequisites": [{"node_id": node, "executables": ["env", "just", "uv"], "native_available": True, "reason": "native check"}],
    }
    report = runtime.preflight_validation(request)
    assert report["status"] == "ready", report["units"][0]["blockers"]
    assert report["validation_guidance"] == receipt["validation_guidance"]
    assert report["units"][0]["warnings"] == receipt["validation_warnings"].get(node, [])
    assert not list(root.iterdir())
    entries = runtime.materialize_dispatches(bundle["materialization_input"])["dispatches"]
    entry = next(item for item in entries if item["node_id"] == node)
    run, _elapsed = _run_fixture_launch(entry, 0, env=env)
    assert not Path(env["UV_CACHE_DIR"]).exists()
    assert not Path(env["XDG_CACHE_HOME"]).exists()
    log = root / "ci.log"
    if mode == "private":
        assert not receipt["validation_warnings"]
        assert run.returncode == 0, (run.stderr, log.read_bytes())
        assert (root / "uv-cache/CACHEDIR.TAG").is_file()
        assert log.read_text().splitlines()[0] == str(root / "xdg-cache")
    else:
        assert any("UV_CACHE_DIR" in message for message in receipt["validation_warnings"][node])
        assert run.returncode == 2
        if mode == "ambient":
            assert any("bound recovery log" in message for message in receipt["validation_warnings"][node])
            assert not log.exists()
            diagnostic = run.stderr.decode()
        else:
            diagnostic = log.read_text()
            assert "uv lock --check" in diagnostic
        assert env["UV_CACHE_DIR"] in diagnostic
        assert "Operation not permitted" in diagnostic or "Permission denied" in diagnostic
