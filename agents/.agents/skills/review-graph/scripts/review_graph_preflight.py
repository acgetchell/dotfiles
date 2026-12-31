"""Read-only validation diagnostics and executable observations for inspected uv recipes."""

import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from review_graph_handoffs import literal_command_words

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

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


_CACHE_KEYS = {"UV_CACHE_DIR", "XDG_CACHE_HOME"}
_UV_ISOLATION_KEYS = {"UV_ISOLATED", "UV_NO_PROJECT"}
_LAUNCH_KEYS = _CACHE_KEYS | _UV_ISOLATION_KEYS | {"UV_WORKING_DIR", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "UV_ENV_FILE", "UV_NO_ENV_FILE", "PATH"}
_UV_FALSE = {"0", "false", "f", "no", "n", "off"}
_UV_TRUE = {"1", "true", "t", "yes", "y", "on"}
_UNVERIFIED_OPTIONS = {
    "--active",
    "--isolated",
    "--no-project",
    "--no_workspace",  # uv accepts this alias for --no-project.
    "--script",
    "-s",
    "--gui-script",
    "--with",
    "-w",
    "--with-editable",
    "--with-requirements",
}


def _launch_prefix(words: list[str], *, inherit: bool) -> tuple[str, dict[str, str], list[str]]:
    """Interpret literal env assignments and removals, keeping only launch-related settings."""
    settings = {key: os.environ[key] for key in _LAUNCH_KEYS if inherit and key in os.environ}
    arguments = iter(words)
    for word in arguments:
        name, separator, value = word.partition("=")
        if word.startswith(("-u", "--unset=")):
            key = value if name == "--unset" else word[2:] or next(arguments, "")
            settings.pop(key, None)
        elif separator:
            if name in _LAUNCH_KEYS:
                settings[name] = value
        elif word in {"-", "-i", "--ignore-environment"}:
            settings.clear()
        elif word == "--unset":
            settings.pop(next(arguments, ""), None)
        elif word != "--" and _tool_name(word) != "env":
            return word, settings, list(arguments)
    return "", settings, []


def _launch_settings(words: list[str]) -> tuple[str, dict[str, str], str, list[str]]:
    """Separate leading assignments, uv options and the literal child argv without executing it."""
    executable, settings, arguments = _launch_prefix(words, inherit=False)
    tool = _tool_name(executable)
    caches = {key: value for key, value in settings.items() if key in _CACHE_KEYS}
    if tool not in {"uv", "uvx"}:
        return tool, caches, "", [tool, *arguments]
    launch = _uv_launch(tool, iter(arguments))
    if "--cache-dir" in launch.options:
        caches["UV_CACHE_DIR"] = launch.options["--cache-dir"]
    return tool, caches, launch.options.get("--directory", settings.get("UV_WORKING_DIR", "")), launch.child


@dataclass(frozen=True, slots=True)
class _UvLaunch:
    """Keep the literal child available for grant checks even when its environment is unknown."""

    options: dict[str, str]
    child: list[str]
    project_run: bool

    def uses_project(self, settings: dict[str, str]) -> bool:
        """Implicit scripts may select inline dependencies independently of the project."""
        if not self.project_run or not self.child:
            return False
        if any(settings.get(key, "false").casefold() not in _UV_FALSE for key in _UV_ISOLATION_KEYS):
            return False
        ignore_files = "--no-env-file" in self.options or settings.get("UV_NO_ENV_FILE", "").casefold() in _UV_TRUE
        if not ignore_files and ("--env-file" in self.options or settings.get("UV_ENV_FILE", "")):
            return False
        executable = self.child[0].casefold()
        return executable != "-" and not executable.endswith((".py", ".pyw")) and not executable.startswith(("http://", "https://"))


def _uv_launch(tool: str, arguments: Iterator[str]) -> _UvLaunch:
    """Parse uv run, uv tool run and uvx up to the first child argument."""
    command = ["tool", "run"] if tool == "uvx" else []
    options: dict[str, str] = {}
    child: list[str] = []
    unverified = False
    for arg in arguments:
        launching = command in (["run"], ["tool", "run"])
        if arg == "--":
            child = list(arguments) if launching else []
            break
        if not arg.startswith("-") or arg == "-":
            if launching:
                child = [arg, *arguments]
                break
            command.append(arg)
            continue
        name, separator, value = arg.partition("=")
        if name in _UNVERIFIED_OPTIONS:
            unverified = True
        if name == "--no-env-file":
            options[name] = "true"
        elif name in {"--cache-dir", "--directory", "--project", "--env-file"}:
            options[name] = value if separator else next(arguments, "")
        elif not separator and name in _UV_VALUE_OPTIONS:
            next(arguments, None)
    return _UvLaunch(options, child, project_run=command == ["run"] and not unverified)


def cache_observation(path: Path) -> dict[str, Any]:
    """Observe traversal and host write access without creating a cache or claiming sandbox permission."""
    ancestor = path
    try:
        while not ancestor.exists(follow_symlinks=False) and ancestor.parent != ancestor:
            ancestor = ancestor.parent
        with os.scandir(ancestor) as entries:
            next(entries, None)
        accessible = os.access(ancestor, os.R_OK | os.W_OK | os.X_OK)
        reason = "read/traversal succeeded; write mode available" if accessible else "cache parent is not writable/traversable"
    except OSError as error:
        accessible, reason = False, str(error)
    return {"path": str(path), "accessible": accessible, "evidence": reason}


def _uv_scripts(directory: Path, settings: dict[str, str], options: dict[str, str], projects: list[dict[str, Any]]) -> Path | None:
    """Use the nearest declared matching workspace, never an unrelated inspected environment."""
    project = (directory / options.get("--project", settings.get("UV_PROJECT", "."))).resolve()
    candidates = [Path(item["project_directory"]).resolve() for item in projects if project.is_relative_to(Path(item["project_directory"]).resolve())]
    if not candidates:
        return None
    root = max(candidates, key=lambda path: len(path.parts))
    environment = root / settings.get("UV_PROJECT_ENVIRONMENT", ".venv")
    if any(Path(item["environment_path"]).resolve() == environment.resolve() and Path(item["project_directory"]).resolve() == root for item in projects):
        return environment / ("Scripts" if os.name == "nt" else "bin")
    return None


@dataclass(frozen=True, slots=True)
class _ChildEnvironment:
    """Local search state. Only the resulting names and permission checks belong in a receipt."""

    directory: Path
    settings: dict[str, str]
    search: list[Path] | None
    bare_virtualenv: bool


def _child_environment(words: list[str], directory: Path, projects: list[dict[str, Any]]) -> _ChildEnvironment:
    """Model direct Python and existing uv project launches without running inspected commands."""
    executable, settings, args = _launch_prefix(words, inherit=True)
    tool = _tool_name(executable)
    scripts = None
    supported = bool(executable) and not executable.startswith("-") and tool != "uvx"
    if tool == "uv":
        launch = _uv_launch(tool, iter(args))
        directory /= launch.options.get("--directory", settings.get("UV_WORKING_DIR", ""))
        if "--cache-dir" in launch.options:
            settings["UV_CACHE_DIR"] = launch.options["--cache-dir"]
        if launch.uses_project(settings):
            scripts = _uv_scripts(directory, settings, launch.options, projects)
        supported = scripts is not None
    search = [directory / item for item in settings.get("PATH", os.defpath).split(os.pathsep)]
    if scripts is not None:
        search.insert(0, scripts)
    bare = False
    if Path(executable).is_absolute() and re.fullmatch(r"python(?:\d+(?:\.\d+)?)?t?", tool):
        sibling = Path(executable).parent
        bare = (sibling.parent / "pyvenv.cfg").is_file() and all(item.resolve() != sibling.resolve() for item in search)
    return _ChildEnvironment(directory, settings, search if supported else None, bare)


def inspect_launches(unit: ValidationUnit, prerequisite: dict[str, Any], projects: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Check explicit child and cache requirements per command, never returning PATH or environment values."""
    if not unit.commands:
        # Structured DOI operations own a working directory but have no shell launcher.
        return [], [], []
    children = list(dict.fromkeys(prerequisite.get("child_executables", [])))
    variables = list(dict.fromkeys(prerequisite.get("cache_variables", [])))
    launches, blockers, warnings = [], [], []
    for index, (command, cwd) in enumerate(zip(unit.commands, unit.working_directories, strict=True), 1):
        words, _ = _launch_words(command)
        if not (children or variables):
            executable, _, _ = _launch_prefix(words, inherit=False)
            if not Path(executable).is_absolute():
                continue
        launch = _child_environment(words, Path(cwd), projects)
        if launch.bare_virtualenv:
            warnings.append(
                f"Command {index} uses an absolute virtualenv interpreter without its scripts directory on PATH. "
                "Prefer the repository test launcher or verify intentional isolation and declare child_executables."
            )
        if not (children or variables):
            continue
        if launch.search is None:
            blockers.append(f"Command {index} launch environment could not be verified. Inspect the launcher and declare its uv project if applicable.")
            continue
        missing = [name for name in children if not any(_environment_executable(name, path)["available"] for path in launch.search)]
        if missing:
            blockers.append(f"Command {index} missing child executables: {', '.join(missing)}")
        caches = {key: bool(launch.settings.get(key) and cache_observation(launch.directory / launch.settings[key])["accessible"]) for key in variables}
        blockers.extend(f"Command {index} cache {key} is unset or lacks read, traversal or write access" for key, ok in caches.items() if not ok)
        launches.append({"command_index": index, "missing_children": missing, "cache_access": caches})
    return launches, blockers, warnings


def recipe_guidance(units: Iterable[ValidationUnit]) -> dict[str, str]:
    """Prompt inspection of opaque Just recipes separately from concrete grant warnings."""
    for unit in units:
        for command in unit.commands:
            words, _ = _launch_words(command)
            _, _, _, argv = _launch_settings(words)
            if argv and _tool_name(argv[0]) == "just":
                return {
                    "validation_guidance": (
                        "Inspect nested Just recipes for shared tooling. Check Semgrep report, attempt marker and temporary sibling paths. "
                        "Keep aggregate checks in separate validation units from independent commands."
                    )
                }
    return {}


def _semgrep_destination(argv: list[str], directory: Path) -> Path | None:
    """Recognize RRT scans only. Relative outputs use the consumer root, independent of Cargo."""
    if not argv or _tool_name(argv[0]) != "research-repo-tools":
        return None
    args = iter(argv[1:])
    options: dict[str, str] = {}
    for word in args:
        name, separator, value = word.partition("=")
        if name not in {"--root", "--config"}:
            if word != "semgrep" or next(args, None) != "scan":
                return None
            break
        options[name] = value if separator else next(args, "")
    else:
        return None
    root = directory / options["--root"] if "--root" in options else (directory / options.get("--config", "pyproject.toml")).parent
    output = "target/security/semgrep"
    for word in args:
        name, separator, value = word.partition("=")
        if name == "--output":
            output = value if separator else next(args, "")
    return root / output if output else None


def _covered(path: Path, directories: list[Path]) -> bool:
    return ".." not in path.parts and any(path.is_relative_to(root) and path.resolve().is_relative_to(root) for root in directories)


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


def outputs_overlap(left: Path, right: Path) -> bool:
    """Compare path components on the host without traversing either output tree."""
    return left.is_relative_to(right) or right.is_relative_to(left)


def shared_cache_warnings(units: Iterable[ValidationUnit], root: Path, grants: dict[str, dict[str, str]]) -> dict[str, list[str]]:
    """Identify writable cache trees shared by distinct units, including nested grants."""
    directories = [(node, Path(path)) for node, outputs in grants.items() for path, kind in outputs.items() if kind == "directory"]
    shared: dict[str, set[Path]] = {}
    for unit in units:
        for artifact in unit.allowed_artifacts:
            if artifact.kind != "cache":
                continue
            cache = root / artifact.path
            for node, directory in directories:
                if node != unit.node_id and outputs_overlap(cache, directory):
                    shared.setdefault(unit.node_id, set()).add(cache)
                    shared.setdefault(node, set()).add(directory)
    return {
        node: [
            (
                f"Validators share writable cache paths ({', '.join(map(str, sorted(paths)))}). "
                "Use separate private directories when possible. Earlier commands can leave hard links. Recheck before each launch."
            )
        ]
        for node, paths in shared.items()
    }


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
        tool, settings, working_dir, argv = _launch_settings(words)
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
        output = _semgrep_destination(argv, cache_root)
        if output is not None and not _covered(output.parent, directories):
            warnings.append(
                f"Semgrep publishes {output}, {output}.attempt.json and temporary siblings. "
                f"Check directory write grants for {output.parent}. Use a dedicated ignored or external parent for the scan."
            )
        if len(unit.commands) == 1 and not _bound_log(Path(directory), log, grants):
            warnings.append(
                "Cannot verify a bound recovery log. Declare a kind=log file, redirect with > FILE 2>&1 and record it in execution artifact_paths. "
                "A timing receipt and diagnostic alone cannot recover a failed command."
            )
    for path, origin in caches.items():
        if not _covered(path, directories):
            warnings.append(
                f"{origin}: {path} is outside this validator's directory write grants. Choose a declared private cache. Leave shared caches untouched."
            )
    return list(dict.fromkeys(warnings))
