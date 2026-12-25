"""Read-only validation diagnostics and executable observations for inspected uv recipes."""

import os
import re
import shutil
import tomllib
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from review_graph_handoffs import literal_command_words

if TYPE_CHECKING:
    from collections.abc import Iterator

    from review_graph_plan import ValidationUnit


def _project_path(raw: str, root: Path) -> Path:
    """Interpret relative paths from the declared project root and preserve absolute paths."""
    path = Path(raw)
    return path if path.is_absolute() else root / path


def _environment_executable(name: str, directory: Path) -> dict[str, Any]:
    """Inspect the executable in the declared environment directory, including Windows executable suffixes."""
    candidates = [directory / name]
    if os.name == "nt" and Path(name).suffix.lower() not in {".exe", ".com", ".bat", ".cmd"}:
        candidates = [directory / (name + suffix) for suffix in (".exe", ".com", ".bat", ".cmd")]
    path = next((candidate for candidate in candidates if candidate.is_file() and os.access(candidate, os.X_OK)), None)
    return {"executable": name, "path": str(path or candidates[0]), "resolved_path": str(path.resolve()) if path else None, "available": path is not None}


def _project_files(project: Path, environment: Path) -> list[str]:
    """Collect diagnostics for the project manifest, uv lockfile, and virtual environment configuration."""
    blockers: list[str] = []
    for name in ("pyproject.toml", "uv.lock"):
        path = project / name
        try:
            metadata = tomllib.loads(path.read_text(encoding="utf-8"))
            if name == "uv.lock" and (type(metadata.get("version")) is not int or not isinstance(metadata.get("requires-python"), str)):
                blockers.append(f"uv project metadata invalid: {path}: expected integer version and string requires-python fields")
        except (OSError, UnicodeError, ValueError) as error:
            blockers.append(f"uv project metadata unavailable: {path}: {error}")
    try:
        configuration = (environment / "pyvenv.cfg").read_text(encoding="utf-8")
        if not any(line.partition("=")[0].strip() == "home" and line.partition("=")[2].strip() for line in configuration.splitlines()):
            blockers.append(f"uv project environment invalid: {environment}/pyvenv.cfg has no Python home")
    except (OSError, UnicodeError) as error:
        blockers.append(f"uv project environment unavailable: {environment}: {error}")
    return blockers


def _inspect_uv_project(declaration: dict[str, Any], repository_root: Path) -> dict[str, Any]:
    """Report the declared environment's executables, configured Python, and preflight blockers."""
    project = _project_path(declaration["project_directory"], repository_root)
    environment = _project_path(declaration["environment_path"], project)
    blockers = _project_files(project, environment)
    directory = environment / ("Scripts" if os.name == "nt" else "bin")
    # Every environment requires its own interpreter, even for console tools.
    executables = [_environment_executable(name, directory) for name in dict.fromkeys(("python", *declaration["executables"]))]
    blockers.extend(f"uv project executable unavailable: {item['path']}" for item in executables if not item["available"])
    configured_python = declaration.get("configured_python")
    configured_observation = None
    if configured_python is not None:
        path = _project_path(configured_python, project)
        available = path.is_file() and os.access(path, os.X_OK)
        matches = available and executables[0]["available"] and path.resolve() == Path(executables[0]["resolved_path"])
        configured_observation = {"path": str(path), "available": available, "matches_environment": matches}
        if not matches:
            blockers.append(f"configured uv interpreter unavailable or differs from project environment: {path}")
    return {
        "project_directory": str(project),
        "environment_path": str(environment),
        "executables": executables,
        "configured_python": configured_observation,
        "blockers": blockers,
    }


def inspect_executor_executables(prerequisite: dict[str, Any], repository_root: Path) -> tuple[dict[str, Any], list[str]]:
    """Resolve declared host tools and uv tools separately without launching either."""
    host = [{"executable": name, "resolved_path": shutil.which(name)} for name in prerequisite["executables"]]
    projects = [_inspect_uv_project(item, repository_root) for item in prerequisite.get("uv_projects", [])]
    blockers = [f"executor executable unavailable: {item['executable']}" for item in host if item["resolved_path"] is None]
    blockers.extend(blocker for project in projects for blocker in project["blockers"])
    return {"host_executables": host, "uv_projects": projects}, blockers


def _launch_words(command: str) -> tuple[list[str], str | None]:
    """Recognize a literal launch and the starter's terminal combined log redirect. Never evaluate shell text."""
    for redirect in re.finditer(r"[ \t]+1?>[ \t]*", command):
        try:
            words = literal_command_words(command[: redirect.start()])
        except ValueError:
            continue  # A quoted > leaves the literal prefix incomplete.
        if not command.endswith(" 2>&1"):
            return words, None
        try:
            targets = literal_command_words(command[redirect.end() :].removesuffix(" 2>&1"))
        except ValueError:
            return words, None
        return words, targets[0] if len(targets) == 1 else None
    try:
        return literal_command_words(command), None
    except ValueError:
        return [], None


# Options consuming a separate value before the child command in uv run and uvx.
_UV_VALUE_OPTIONS = frozenset(
    [
        "-C",
        "-P",
        "-b",
        "-c",
        "-f",
        "-i",
        "-p",
        "-w",
        "--allow-insecure-host",
        "--build-constraint",
        "--build-constraints",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-setting-package",
        "--config-settings",
        "--config-settings-package",
        "--constraint",
        "--constraints",
        "--default-index",
        "--env-file",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--from",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-editable-package",
        "--no-extra",
        "--no-group",
        "--no-sources-package",
        "--only-group",
        "--override",
        "--overrides",
        "--package",
        "--prerelease",
        "--prerelease-package",
        "--preview-feature",
        "--preview-features",
        "--project",
        "--python",
        "--python-platform",
        "--python-preference",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--tls-ca-store",
        "--torch-backend",
        "--trusted-host",
        "--upgrade-group",
        "--upgrade-package",
        "--variants-target",
        "--with",
        "--with-editable",
        "--with-requirements",
    ]
)


def _tool_name(executable: str) -> str:
    """Classify a literal POSIX or Windows executable without changing the launch command."""
    return PureWindowsPath(executable).name.casefold().removesuffix(".exe")


def _cache_settings(words: list[str]) -> tuple[str, dict[str, str], str]:
    """Inspect leading assignments and direct uv options without running the recipe."""
    settings: dict[str, str] = {}
    arguments = iter(words)
    tool = ""
    for word in arguments:
        name, separator, value = word.partition("=")
        if word.startswith(("-u", "--unset=")):
            key = value if name == "--unset" else word[2:] or next(arguments, "")
            settings.pop(key, None)
        elif separator:
            if name in {"UV_CACHE_DIR", "XDG_CACHE_HOME", "UV_WORKING_DIR"}:
                settings[name] = value
        elif word in {"-", "-i", "--ignore-environment"}:
            settings.clear()
        elif word == "--unset":
            settings.pop(next(arguments, ""), None)
        elif word != "--" and (executable := _tool_name(word)) != "env":
            tool = executable
            break
    working_dir = settings.pop("UV_WORKING_DIR", "")
    if tool not in {"uv", "uvx"}:
        return tool, settings, ""
    overrides = _uv_cache_options(tool, arguments)
    if "--cache-dir" in overrides:
        settings["UV_CACHE_DIR"] = overrides["--cache-dir"]
    return tool, settings, overrides.get("--directory", working_dir)


def _uv_cache_options(tool: str, arguments: Iterator[str]) -> dict[str, str]:
    """Ignore cache options passed through to the child of uv run or uvx."""
    launching = tool == "uvx"
    overrides: dict[str, str] = {}
    for arg in arguments:
        if arg == "--" or (launching and not arg.startswith("-")):
            break
        launching |= arg == "run"
        name, separator, value = arg.partition("=")
        if name in {"--cache-dir", "--directory"}:
            overrides[name] = value if separator else next(arguments, "")
        elif not separator and name in _UV_VALUE_OPTIONS:
            next(arguments, None)
    return overrides


def _bound_log(directory: Path, log: str | None, grants: dict[str, str]) -> bool:
    """A directory grant cannot bind a recovery file, even if it contains the redirected bytes."""
    if log is None or log == "":
        return False
    path = directory / log
    return grants.get(str(path)) == "log" and not path.is_dir()


def unclaimed_caches(checks: list[dict[str, Any]], grants: dict[str, dict[str, str]]) -> tuple[str, ...]:
    """Avoid attributing another unit's private cache to every command in a multi-unit plan."""
    roots = {Path(path) for outputs in grants.values() for path, kind in outputs.items() if kind == "directory"}
    paths = (Path(item["path"]) for item in checks)
    return tuple(str(path) for path in paths if not any(path.is_relative_to(root) for root in roots))


def validation_warnings(
    unit: ValidationUnit, grants: dict[str, str], prerequisite: dict[str, Any] | None = None, cache_paths: tuple[str, ...] = ()
) -> list[str]:
    """Compare observable destinations with this unit's grants without changing execution identity or readiness."""
    if not unit.commands:
        return []  # Hosted obligations and structured DOI receipts have no shell launch.
    warnings: list[str] = []
    directories = [Path(path) for path, kind in grants.items() if kind == "directory"]
    # Explicit command destinations always use this unit's grants, even when a sibling owns the path.
    caches = {Path(path): "cache_paths" for path in cache_paths}
    inspected_uv = prerequisite is not None and (
        prerequisite.get("uv_projects") or any(_tool_name(name) in {"uv", "uvx"} for name in prerequisite["executables"])
    )
    if len(unit.commands) > 1:
        warnings.append("Execution recovery requires one failed command. Multi-command units cannot replay earlier checks.")
    for command, directory in zip(unit.commands, unit.working_directories, strict=True):
        words, log = _launch_words(command)
        tool, settings, working_dir = _cache_settings(words)
        if (inspected_uv or tool in {"uv", "uvx", "just"}) and not settings.get("UV_CACHE_DIR", ""):
            warnings.append(
                "Check nested recipes for uv. Its default cache may be outside the write grants. "
                "Set private UV_CACHE_DIR and XDG_CACHE_HOME in the command and declare matching cache directories."
            )
        elif tool == "just" and not settings.get("XDG_CACHE_HOME", ""):
            warnings.append("Nested tools may use the default cache. Set XDG_CACHE_HOME to a declared private directory in the command.")
        # uv changes directory before opening its cache. The shell opens the log before starting uv.
        cache_root = Path(directory) / working_dir
        caches.update({cache_root / value: name for name, value in settings.items() if value})
        if len(unit.commands) == 1 and not _bound_log(Path(directory), log, grants):
            warnings.append(
                "Cannot verify a bound recovery log. Declare a kind=log file, redirect with > FILE 2>&1 and record it in execution artifact_paths. "
                "A timing receipt and diagnostic alone cannot recover a failed command."
            )
    for path, origin in caches.items():
        if ".." in path.parts or not any(path.is_relative_to(root) and path.resolve().is_relative_to(root) for root in directories):
            warnings.append(
                f"{origin}: {path} is outside this validator's directory write grants. Choose a declared private cache. Leave shared caches untouched."
            )
    return list(dict.fromkeys(warnings))
