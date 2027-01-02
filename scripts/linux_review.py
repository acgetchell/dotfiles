"""Record a portable review environment and run explicit, credential-free checks."""

__lazy_modules__ = ("argparse", "hashlib", "platform", "profile_rust", "re", "shutil", "skills_install", "subprocess", "tempfile", "time")

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

from profile_rust import pinned_rust_version
from skills_install import INCOMPLETE_LINK, SkillLinkError, inspect_links, link_skills, locked_versions, uv_pin

if TYPE_CHECKING:
    from collections.abc import Sequence

REPOSITORY = Path(__file__).resolve().parents[1]
SKILLS = REPOSITORY / "agents/.agents/skills"
TIMING = SKILLS / "review-validator/scripts/run_timed.py"
SMOKE = REPOSITORY / "tests/skills/review-graph/review_graph_smoke.py"
FORMATTERS = ("dprint", "rumdl")
RATE_LIMIT = "GitHub release rate limit"
INSTALL_FAILURE = "installation failed"
FORMATTER_FAILURE = f"formatter {INSTALL_FAILURE}"
FORMATTER_TIMEOUT = "formatter installation timed out"
PROVISION_DIAGNOSTICS = frozenset(
    {FORMATTER_FAILURE, FORMATTER_TIMEOUT} | {f"{tool} {reason}" for tool in FORMATTERS for reason in (RATE_LIMIT, INSTALL_FAILURE)}
)


class SourceIdentity(TypedDict, closed=True):
    """Exact source identities without additional untracked metadata fields."""

    commit: str
    content_digest: str


class ToolIdentity(TypedDict, closed=True):
    """Allowlisted identity and availability fields for one installed tool."""

    executable: str | None
    identity: str
    expected_version: str | None
    available: bool
    pin_matches: bool
    failure: NotRequired[str]


class ToolIdentities(TypedDict, extra_items=ToolIdentity):
    """Dynamic tool names whose values retain the same checked shape."""


class PythonIdentity(TypedDict, closed=True):
    """The executing interpreter's public identity."""

    version: str
    executable: str


class ScannerIdentity(TypedDict, closed=True):
    """The root tooling environment's scanner and its installed pins."""

    environment: str
    python: ToolIdentity
    semgrep: ToolIdentity


class EnvironmentInventory(TypedDict, closed=True):
    """Stable environment-report fields, independent of the invoking host."""

    schema_version: int
    source: SourceIdentity
    system: str
    distribution: dict[str, str]
    architecture: str
    libc: list[str]
    shell: str
    python: PythonIdentity
    tools: ToolIdentities
    scanner: ScannerIdentity
    verification_scope: str


class ProbeResult(TypedDict, closed=True):
    """Bounded probe outcome with no response bodies or caller-supplied errors."""

    status: str
    reason: str
    exit_code: int | None
    elapsed_seconds: float


class _ProbeError(ValueError):
    """A fixed failure category suitable for a public diagnostic."""


def command_output(argv: list[str]) -> str:
    """Return stripped stdout or raise a category without the command or its output."""
    try:
        result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=10, cwd=REPOSITORY)  # noqa: S603
    except subprocess.TimeoutExpired:
        category = "timeout"
    except OSError:
        category = "launch-error"
    except subprocess.SubprocessError, UnicodeError:
        category = "probe-error"
    else:
        if result.returncode == 0:
            return result.stdout.strip()
        category = "nonzero-exit"
    raise _ProbeError(category)


def _probe(argv: list[str]) -> tuple[str, str | None]:
    """Keep the cause separate from the value used for strict version checks."""
    try:
        output = command_output(argv)
    except _ProbeError as error:
        return "unavailable", str(error)
    return (output, None) if output else ("unavailable", "empty-output")


def _checkout_environment() -> dict[str, str]:
    """Read the selected checkout's own index, worktree and object store, even inside a Git hook."""
    # Cloud startup fingerprints source before RRT or the project environment is available.
    selectors = {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
    }
    return {**{name: value for name, value in os.environ.items() if name.upper() not in selectors}, "GIT_NO_REPLACE_OBJECTS": "1"}


def gitlinks(git: str, repository: Path) -> dict[bytes, bytes]:
    """Retain the parent's recorded submodule commits, including index stages."""
    listing = subprocess.run(  # noqa: S603 - fixed read-only index metadata; preserve raw path bytes.
        [git, "ls-files", "--stage", "-z"], check=True, capture_output=True, timeout=10, cwd=repository, env=_checkout_environment()
    ).stdout
    if listing and not listing.endswith(b"\0"):
        msg = "Source identity unavailable; Git index listing is incomplete."
        raise ValueError(msg)
    links: dict[bytes, bytes] = {}
    for record in listing.split(b"\0"):
        if record.startswith(b"160000 "):
            header, separator, name = record.partition(b"\t")
            if not separator or not name or re.fullmatch(rb"160000 (?:[0-9a-f]{40}|[0-9a-f]{64}) [0-3]", header) is None:
                msg = "Source identity unavailable; malformed Git submodule index entry."
                raise ValueError(msg)
            links[name] = links.get(name, b"") + record + b"\0"
    return links


def _source_content(path: Path, *, gitlink: bytes | None, include_untracked: bool) -> tuple[bytes, bytes]:
    """Read one worktree entry, preserving links and checked-out submodule state."""
    try:
        mode = path.stat(follow_symlinks=False).st_mode
    except FileNotFoundError, NotADirectoryError:
        mode = None
    if mode is None:
        kind, content = b"missing", b""
    elif stat.S_ISLNK(mode):
        kind, content = b"symlink", os.fsencode(os.readlink(path))  # noqa: PTH115 - Path.readlink normalizes literal target bytes.
    elif stat.S_ISREG(mode):
        kind = b"executable" if mode & 0o111 else b"regular"
        content = path.read_bytes()
    elif stat.S_ISDIR(mode) and gitlink is not None:
        if (path / ".git").exists():
            nested = source_identity(path, include_untracked=include_untracked)
            kind, content = b"submodule", (nested["commit"] + "\0" + nested["content_digest"]).encode()
        elif not any(path.iterdir()):
            kind, content = b"uninitialized-submodule", b""
        else:
            msg = f"Source identity unavailable; nonempty submodule has no repository metadata: {path.name!r}"
            raise ValueError(msg)
    else:
        msg = f"Source identity unavailable; unsupported file kind: {path.name!r}"
        raise ValueError(msg)
    if gitlink is not None:
        kind, content = b"gitlink-" + kind, gitlink + content
    return kind, content


@dataclass(frozen=True, slots=True)
class GitSourcePath:
    """A raw index name and its corresponding relative path on this host."""

    name: bytes

    def __post_init__(self) -> None:
        """Require canonical relative components and keep repository metadata outside the inventory."""
        if (
            not self.name
            or b"\0" in self.name
            or any(part.lower() in {b"", b".", b"..", b".git"} for part in self.name.split(b"/"))
            or self.relative.anchor
            or (os.name == "nt" and b"\\" in self.name)
        ):
            msg = "Source identity unavailable; Git returned a noncanonical source path."
            raise ValueError(msg)

    @property
    def relative(self) -> Path:
        """Decode native filenames losslessly, including non-UTF-8 bytes on POSIX."""
        return Path(os.fsdecode(self.name))

    def in_checkout(self, repository: Path) -> Path:
        """Reject a tracked directory replaced by a link before opening the selected file."""
        path = repository
        for part in self.relative.parts[:-1]:
            path /= part
            if path.is_symlink() or path.is_junction():
                msg = "Source identity unavailable; a selected path crosses a linked directory."
                raise ValueError(msg)
        return path / self.relative.name


def git_source_paths(git: str, repository: Path, *, include_untracked: bool, timeout: int) -> list[GitSourcePath]:
    """Parse unique Git filenames in byte order before path consumers can access them."""
    listing = subprocess.run(  # noqa: S603 - fixed, read-only Git enumeration.
        [git, "ls-files", "--cached", *(["--others", "--exclude-standard"] if include_untracked else []), "-z"],
        env=_checkout_environment(),
        check=True,
        capture_output=True,
        timeout=timeout,
        cwd=repository,
    ).stdout
    if listing and not listing.endswith(b"\0"):
        msg = "Source identity unavailable; Git file listing is incomplete."
        raise ValueError(msg)
    return [GitSourcePath(name) for name in sorted(set(listing.split(b"\0")[:-1]))]


def source_identity(repository: Path | None = None, *, include_untracked: bool = True) -> SourceIdentity:
    """Bind evidence to HEAD and selected checkout bytes without Git writes."""
    repository = repository or REPOSITORY
    git = shutil.which("git")
    if git is None:
        msg = "Source identity unavailable; Git is required."
        raise ValueError(msg)
    try:
        entries = git_source_paths(git, repository, include_untracked=include_untracked, timeout=10)
        head = subprocess.run(  # noqa: S603 - read HEAD from the same checkout as the file enumeration.
            [git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True, timeout=10, cwd=repository, env=_checkout_environment()
        )
        links = gitlinks(git, repository)
    except OSError, subprocess.SubprocessError:
        msg = "Source identity unavailable; Git file enumeration or HEAD read failed."
        raise ValueError(msg) from None
    commit = head.stdout.removesuffix("\n")
    if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit) is None:
        msg = "Source identity unavailable; Git HEAD could not be read."
        raise ValueError(msg)
    return {"commit": commit, "content_digest": selected_content_digest(repository, entries, links, include_untracked=include_untracked)}


def selected_content_digest(root: Path, entries: list[GitSourcePath], links: dict[bytes, bytes], *, include_untracked: bool) -> str:
    """Hash the selected names, file kinds, executable bits, and contents under one root."""
    digest = hashlib.sha256(b"dotfiles/linux-source/v2\0")
    for entry in entries:
        path = entry.in_checkout(root)
        digest.update(entry.name + b"\0")
        kind, content = _source_content(path, gitlink=links.get(entry.name), include_untracked=include_untracked)
        digest.update(kind + b"\0" + str(len(content)).encode() + b"\0" + content)
    return f"sha256:{digest.hexdigest()}"


def scanner_inventory() -> ScannerIdentity:
    """Probe the configured scanner interpreter, never an ambient PATH entry."""
    project = REPOSITORY
    environment = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", project / ".venv"))
    binaries = environment / ("Scripts" if os.name == "nt" else "bin")
    python = binaries / ("python.exe" if os.name == "nt" else "python")
    semgrep = binaries / ("semgrep.exe" if os.name == "nt" else "semgrep")
    selector = (project / ".python-version").read_text().strip()
    (expected,) = locked_versions(project, "semgrep")
    try:
        observed = json.loads(command_output([str(python), "-I", str(Path(__file__).with_name("import_probe.py")), "scanner"]))
    except ValueError:
        observed = {}
    if not isinstance(observed, dict):
        observed = {}
    python_version = observed.get("python_version")
    python_executable = observed.get("python_executable")
    semgrep_version = observed.get("semgrep_version")
    python_available = (
        python.is_file() and isinstance(python_version, str) and bool(python_version) and isinstance(python_executable, str) and bool(python_executable)
    )
    semgrep_executable = semgrep.is_file() and os.access(semgrep, os.X_OK)
    semgrep_available = semgrep_executable and isinstance(semgrep_version, str) and bool(semgrep_version)
    version = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:(?:a|b|rc)[0-9]+)?", python_version) if isinstance(python_version, str) else None
    return {
        "environment": str(environment),
        "python": {
            "executable": python_executable if python_available else None,
            "identity": f"Python {python_version}" if python_available else "unavailable",
            "expected_version": selector,
            "available": python_available,
            "pin_matches": bool(python_available and version and list(version.groups())[: len(selector.split("."))] == selector.split(".")),
        },
        "semgrep": {
            "executable": str(semgrep) if semgrep_executable else None,
            "identity": f"semgrep {semgrep_version}" if semgrep_available else "unavailable",
            "expected_version": expected,
            "available": semgrep_available,
            "pin_matches": bool(semgrep_available and expected and semgrep_version == expected),
        },
    }


def provision_summary(diagnostic: str) -> None:
    """Append only a caller-supplied safe diagnosis, never command output."""
    if destination := os.environ.get("GITHUB_STEP_SUMMARY", ""):
        try:
            with Path(destination).open("a", encoding="utf-8") as summary:
                print(f"\n**Linux provisioning failed** — {diagnostic}.", file=summary)
        except OSError:
            print("linux-review: cannot write the Actions step summary", file=sys.stderr)


def _run_formatter_sync(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Keep Just and the installer it launches in one owned process group."""
    if os.name != "posix":
        msg = "Linux formatter setup requires a POSIX process group"
        raise ValueError(msg)
    with subprocess.Popen(  # noqa: S603 - fixed setup recipe.
        command, cwd=REPOSITORY, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True
    ) as child:
        try:
            _, stderr = child.communicate(timeout=300)
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, child.returncode, stderr=stderr)


def _sync_formatters() -> None:
    """Retry only explicit release lookup throttling, retaining RRT's pinned install checks."""
    just = shutil.which("just")
    if just is None:
        msg = "just is required to install managed formatters"
        raise ValueError(msg)
    command = [just, "tools-sync", *(arg for name in FORMATTERS for arg in ("--tool", name))]
    diagnostic = FORMATTER_FAILURE
    # RRT 0.3.8 reports the HTTP status and reason, without response headers.
    for delay in (60, 120, 0):
        try:
            result = _run_formatter_sync(command)
        except subprocess.TimeoutExpired:
            diagnostic = FORMATTER_TIMEOUT
            break
        if result.returncode == 0:
            return
        match = re.search(rb"(?m)^research-repo-tools: (dprint|rumdl) installation failed: (.*)$", result.stderr)
        if not match:
            break
        tool = match[1].decode("ascii")
        limited = re.match(rb"binary release lookup failed: HTTP Error (?:429\b|403: (?:API )?rate limit exceeded\b)", match[2], re.IGNORECASE)
        if not limited or not delay:
            diagnostic = f"{tool} {RATE_LIMIT if limited else INSTALL_FAILURE}"
            break
        print(f"linux-review: retrying {tool} release lookup in {delay} seconds", file=sys.stderr, flush=True)
        time.sleep(delay)
    provision_summary(diagnostic)
    raise ValueError(diagnostic)


def formatter_inventory() -> ToolIdentities:
    """Inspect the same managed binaries as the formatter recipes, ignoring ambient copies."""
    from research_repo_tools import config, toolchain, toolchain_config  # noqa: PLC0415 - cloud startup fingerprints files before installing RRT.

    try:
        plan = toolchain_config.load(config.load(root=REPOSITORY))
        statuses = toolchain.Runtime(plan, tools=FORMATTERS).inspect()
    except (ValueError, RuntimeError) as error:
        # Raw configuration errors can contain authenticated dependency URLs.
        msg = "Cannot inspect managed formatters. Check pyproject.toml and RESEARCH_REPO_TOOLS_HOME, then rerun setup."
        raise ValueError(msg) from error
    tools: ToolIdentities = {}
    for status in statuses:
        # On failure actual may contain a diagnostic. Only record version identities.
        available = bool(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", status.actual))
        tools[status.name] = {
            "executable": status.path if available else None,
            "identity": f"{status.name} {status.actual}" if available else "unavailable",
            "expected_version": status.required,
            "available": available,
            "pin_matches": status.ok,
        }
    return tools


_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"


def _tool_identity(name: str, expected: str | None, bundled: str) -> ToolIdentity:
    """Compare the complete first line in memory and discard output from failed probes."""
    executable = shutil.which(name)
    output, failure = _probe([executable, "--version"]) if executable is not None else ("unavailable", "missing")
    identity = output.splitlines()[0]
    available = failure is None and identity != "unavailable"
    matches = expected is None or (expected != "unavailable" and identity.split()[:2] == [name, expected])
    if name == "cargo":
        matches = matches and identity == bundled
    if not available:
        failure = failure or "unavailable"
    elif not matches:
        failure = "pin-unavailable" if expected == "unavailable" else "pin-mismatch"
    tool: ToolIdentity = {
        "executable": executable,
        "identity": identity if failure is None else "unavailable",
        "expected_version": expected,
        "available": available,
        "pin_matches": matches,
    }
    if failure is not None:
        tool["failure"] = failure
    return tool


def inventory() -> EnvironmentInventory:
    """Record allowlisted host/tool fields, never the environment or credentials."""
    expected = {"uv": uv_pin(REPOSITORY, "review environment")}
    rust_version = pinned_rust_version(REPOSITORY)
    bundled, _ = _probe(["rustup", "run", rust_version, "cargo", "--version"])
    if bundled == "unavailable":
        sysroot = Path(_probe(["rustc", "--print", "sysroot"])[0])
        if sysroot.is_absolute():
            bundled, _ = _probe([str(sysroot / "bin/cargo"), "--version"])
    cargo = bundled.split()
    cargo_version = cargo[1] if len(cargo) >= 2 and cargo[0] == "cargo" else ""
    expected.update(rustc=rust_version, cargo=cargo_version if re.fullmatch(_VERSION, cargo_version) else "unavailable")
    just = shutil.which("just")
    just_version = _probe([just, "--evaluate", "just_version"])[0] if just is not None else "unavailable"
    expected["just"] = just_version if re.fullmatch(_VERSION, just_version) else "unavailable"
    tools = formatter_inventory()
    for name in ("uv", "just", "git", "bash", "zsh", "stow", "jq", "rustc", "cargo"):
        tools[name] = _tool_identity(name, expected.get(name), bundled)
    return {
        "schema_version": 1,
        "source": source_identity(),
        "system": platform.system(),
        "distribution": platform.freedesktop_os_release() if sys.platform == "linux" else {},
        "architecture": platform.machine(),
        "libc": list(platform.libc_ver()),
        "shell": os.environ.get("SHELL", "unspecified"),
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "tools": tools,
        "scanner": scanner_inventory(),
        "verification_scope": "this host only; cloud and HPC require separate native runs",
    }


def install_skills(destination: Path) -> None:
    """Link complete skill directories, refusing to replace unrelated installations."""
    if destination.resolve() != SKILLS.resolve():
        link_skills(SKILLS, destination)


def verify_skills(destination: Path) -> None:
    """Require discoverable directory links from this checkout."""
    inspect_links(SKILLS, destination, installed=True)


def run_timed(argv: list[str], output: Path) -> int:
    """Execute through #89's helper and retain the exact launch and timing receipt."""
    launch = output / "launch.json"
    content = (json.dumps({"schema_version": 1, "argv": argv, "working_directory": str(REPOSITORY)}) + "\n").encode()
    with launch.open("xb") as stream:
        stream.write(content)
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    return subprocess.run(  # noqa: S603 - fixed commands supplied by this command surface.
        [sys.executable, str(TIMING), "--input", str(launch), "--launch-digest", digest, "--receipt", str(output / "timing.jsonl")], check=False
    ).returncode


def probe() -> ProbeResult:
    """Bound the existing safe TypeSafe probe without publishing response/error bodies."""
    started = time.monotonic()
    try:
        result = subprocess.run(  # noqa: S603 - fixed credential-safe probe, no input repository content.
            [sys.executable, str(REPOSITORY / "scripts/typesafe_check.py")], check=False, capture_output=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        return {"status": "unavailable", "reason": "TypeSafe probe exceeded 30 seconds", "exit_code": None, "elapsed_seconds": time.monotonic() - started}
    except OSError:
        return {"status": "unavailable", "reason": "TypeSafe probe could not launch", "exit_code": None, "elapsed_seconds": time.monotonic() - started}
    return {
        "status": "passed" if result.returncode == 0 else "unavailable",
        "reason": {0: "bounded authentication probe passed", 2: "credential missing, unresolved, or invalid"}.get(
            result.returncode, "network, authentication, or response failure; details withheld"
        ),
        "exit_code": result.returncode,
        "elapsed_seconds": time.monotonic() - started,
    }


def _configure_tools() -> None:
    """Prefer the pinned tools and disable implicit Rust installs for the process."""
    os.environ["RUSTUP_AUTO_INSTALL"] = "0"
    # uv prepends the Python environment, whose transitive tools can shadow our pins.
    if prefix := os.environ.get("DOTFILES_REVIEW_PREFIX", ""):
        existing_path = os.environ.get("PATH", "")
        binaries = str(Path(prefix) / "bin")
        if existing_path.partition(os.pathsep)[0] != binaries:
            os.environ["PATH"] = binaries + (os.pathsep + existing_path if existing_path else "")


def _artifact_directory(mode: str) -> Path:
    """Create a private directory for one run before starting any tools."""
    root = Path(os.environ.get("DOTFILES_REVIEW_ARTIFACTS", REPOSITORY / "target/linux-review")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix=f"{mode}-", dir=root))
    output.chmod(0o700)
    return output


def _require_tools(environment: EnvironmentInventory) -> None:
    """Require both the review commands and the private scanner to match their pins."""
    required_tools = {**environment["tools"], "scanner Python": environment["scanner"]["python"], "Semgrep": environment["scanner"]["semgrep"]}
    missing = []
    for name, tool in required_tools.items():
        if not tool["available"] or not tool["pin_matches"]:
            reason = tool.get("failure", "pin-mismatch" if tool["available"] else "unavailable")
            missing.append(f"{name} ({reason})")
    if missing:
        msg = f"Required tools unavailable or incorrectly pinned: {', '.join(missing)}. Load site modules or rerun connected setup."
        raise ValueError(msg)


def _unavailable_diagnostic(error: OSError | ValueError) -> str:
    """Preserve cleanup warnings without disclosing arbitrary OS errors or private link paths."""
    if INCOMPLETE_LINK in getattr(error, "__notes__", ()):
        return INCOMPLETE_LINK
    if isinstance(error, SkillLinkError):
        return f"{error.diagnostic}. Check the skills directory and rerun setup."
    if isinstance(error, ValueError):
        return str(error)
    return "environment or skill directory unavailable; check tool pins and skill collisions, then rerun setup."


def main(argv: Sequence[str] | None = None) -> int:
    """Configure the process for pinned tools without Rust auto-install, then run the selected mode."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("setup", "check", "smoke", "probe"))
    args = parser.parse_args(argv)
    _configure_tools()
    try:
        output = _artifact_directory(args.mode)
    except OSError:
        print("linux-review: cannot create a private artifact directory. Check DOTFILES_REVIEW_ARTIFACTS and permissions.", file=sys.stderr)
        return 2
    report: dict[str, object] = {
        "schema_version": 1,
        "mode": args.mode,
        "status": "incomplete",
        "artifact_directory": str(output),
        "source": {"commit": "unavailable", "content_digest": "unavailable"},
    }
    code = 2
    try:
        if args.mode == "setup":
            _sync_formatters()
        environment = inventory()
        report.update(environment)
        _require_tools(environment)
        destination = Path(os.environ.get("DOTFILES_REVIEW_SKILLS_DIR", SKILLS))
        if args.mode == "setup":
            install_skills(destination)
            # Warm the pinned formatter plugin before publishing setup success.
            code = run_timed([str(shutil.which("just")), "yaml-fmt-check"], output)
        else:
            if destination.resolve() != SKILLS.resolve():
                verify_skills(destination)
            if args.mode == "probe":
                report["typesafe"] = result = probe()
                code = 0 if result["status"] == "passed" else 1
            elif args.mode == "check":
                code = run_timed([str(shutil.which("just")), "ci"], output)
            else:
                code = run_timed([sys.executable, str(SMOKE), "--output", str(output / "graph")], output)
        report["status"] = "passed" if code == 0 else "failed"
    except (ValueError, OSError) as error:
        report["status"] = "unavailable"
        report["diagnostic"] = diagnostic = _unavailable_diagnostic(error)
        print(f"linux-review: {diagnostic}", file=sys.stderr)
    report["exit_code"] = code
    receipt = output / "environment.json"
    try:
        with receipt.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    except OSError:
        print("linux-review: cannot write environment.json. Check the artifact directory and available space.", file=sys.stderr)
        return 2
    print(receipt)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
