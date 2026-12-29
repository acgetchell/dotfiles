"""Install complete skill directories without changing global instructions or settings."""

__lazy_modules__ = ("skill_validate",)

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, cast

from skill_validate import validate_skill

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "agents/.agents/skills"
ENVIRONMENT = SKILLS / "review-graph/scripts/review_graph_environment.py"
SELECTORS = (
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PYTHON",
    "UV_PROJECT",
    "UV_WORKING_DIR",
    "UV_CONFIG_FILE",
    "UV_SYSTEM_PYTHON",
    "UV_TARGET",
    "UV_PREFIX",
    "UV_OVERRIDE",
    "PYTHONHOME",
    "PYTHONPATH",
)


class SkillLinkError(ValueError):
    """Keep path-bearing local context separate from the public setup report."""

    def __init__(self, diagnostic: str, detail: str) -> None:
        """Expose a path-free diagnostic and retain details for local callers."""
        self.diagnostic = diagnostic
        super().__init__(f"{diagnostic}: {detail}")


def skill_sources(source: Path) -> tuple[Path, ...]:
    """Require a nonempty, concrete source inventory."""
    sources = tuple(sorted(path.parent for path in source.glob("*/SKILL.md")))
    if not sources:
        problem = "No skills found in the source directory"
        raise SkillLinkError(problem, str(source))
    for directory in sources:
        manifest = directory / "SKILL.md"
        if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            problem = "Expected a regular SKILL.md in a concrete skill directory"
            raise SkillLinkError(problem, str(manifest))
    return sources


def inspect_links(source: Path, destination: Path, *, installed: bool) -> tuple[Path, ...]:
    """Return sorted source skill directories after checking destination links.

    Preflight permits missing links. With installed=True, each skill must already
    have a directory link and a regular SKILL.md. Conflicts raise ValueError.
    """
    sources = skill_sources(source)
    source_root = source.resolve()
    if destination.resolve().is_relative_to(source_root):
        problem = "Skill destination must be separate from its source"
        raise SkillLinkError(problem, str(destination))
    if destination.is_symlink():
        problem = "Skill destination is a directory link"
        raise SkillLinkError(problem, str(destination))
    if destination.exists() and not destination.is_dir():
        problem = "Skill destination is not a directory"
        raise SkillLinkError(problem, str(destination))
    expected = {path.name for path in sources}
    if destination.is_dir():
        for entry in destination.iterdir():
            if entry.name not in expected and entry.is_symlink() and entry.resolve().is_relative_to(source_root):
                problem = "Stale managed skill link"
                raise SkillLinkError(problem, f"{entry}; inspect and remove this obsolete link explicitly")
    for path in sources:
        target = destination / path.name
        present = target.exists() or target.is_symlink()
        if present and (not target.is_symlink() or target.resolve() != path.resolve()):
            problem = "Skill unavailable due to a link conflict" if installed else "Skill collision"
            raise SkillLinkError(problem, f"{target}; preserve existing content and choose another destination or resolve it manually")
        if installed and (not present or not (target / "SKILL.md").is_file() or (target / "SKILL.md").is_symlink()):
            problem = "Skill unavailable due to a missing or incomplete link"
            raise SkillLinkError(problem, f"{target}; install complete directory links, not individual SKILL.md links")
    return sources


INCOMPLETE_LINK = "Check the skills directory for an incomplete skill link before retrying."


def _rollback_links(created: list[tuple[Path, Path, os.stat_result]], error: BaseException) -> None:
    """Keep unrelated replacements and report cleanup failures without masking the cause."""
    for target, expected, original in reversed(created):
        try:
            current = target.lstat()
            if os.path.samestat(current, original) and current.st_ctime_ns == original.st_ctime_ns and target.readlink() == expected:
                target.unlink()
        except FileNotFoundError:
            continue
        except OSError as failure:
            error.add_note(INCOMPLETE_LINK)
            error.add_note(f"Could not roll back {target}: {failure}")


def link_skills(source: Path, destination: Path) -> None:
    """Create missing skill directory links after checking the whole destination.

    Roll back only links whose recorded identity and target still match.
    If identity capture fails, leave the unverified link for manual inspection
    and attach the incomplete-link warning to the original failure.
    """
    sources = inspect_links(source, destination, installed=False)
    destination.mkdir(parents=True, exist_ok=True)
    created: list[tuple[Path, Path, os.stat_result]] = []
    try:
        for path in sources:
            target = destination / path.name
            expected = path.resolve()
            try:
                target.symlink_to(expected, target_is_directory=True)
                created.append((target, expected, target.lstat()))
            except FileExistsError:
                if not target.is_symlink() or target.resolve() != expected:
                    problem = "Skill collision"
                    raise SkillLinkError(problem, f"{target}; preserve existing content and resolve it manually") from None
            except BaseException as failure:
                # Never remove a pathname whose ownership we could not record.
                failure.add_note(INCOMPLETE_LINK)
                failure.add_note(f"Check for an incomplete skill link at {target}")
                raise
    except BaseException as error:
        _rollback_links(created, error)
        raise


def uv_pin(path: Path, name: str) -> str:
    """Parse the owning repository's exact uv requirement before using the tool."""
    metadata = tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))
    tool = metadata.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    pin = uv.get("required-version") if isinstance(uv, dict) else None
    if not isinstance(pin, str) or not re.fullmatch(r"==\d+\.\d+\.\d+", pin):
        raise ValueError(f"{name}: provide its exact [tool.uv] required-version before running this lifecycle")
    return pin[2:]


def locked_versions(project: Path, *names: str) -> tuple[str, ...]:
    """Read one unambiguous version per distribution in request order, using normalized package names."""
    from research_repo_tools.dependency_sources import exact_version, locked_packages, package_name  # noqa: PLC0415 - cloud startup precedes installation.

    packages = locked_packages(project / "uv.lock")
    versions = []
    for name in names:
        key = package_name("python", name)
        try:
            pins = {exact_version("python", item.get("version"), local=True) for item in packages if package_name("python", item["name"]) == key}
        except ValueError as error:
            raise ValueError(f"uv.lock must pin a valid version of {name}") from error
        if len(pins) != 1:
            raise ValueError(f"uv.lock must pin exactly one version of {name}")
        versions.append(pins.pop())
    return tuple(versions)


def locked_helper_versions() -> tuple[str, str]:
    """Read the locked research-repo-tools and markdown-it-py versions."""
    helper, markdown = locked_versions(ROOT, "research-repo-tools", "markdown-it-py")
    return helper, markdown


def review_prefix() -> Path:
    """Locate the persistent tools and private environment shared by the review profile."""
    prefix = Path(os.environ.get("DOTFILES_REVIEW_PREFIX", Path.home() / ".local/share/dotfiles-review"))
    if not prefix.is_absolute():
        msg = "DOTFILES_REVIEW_PREFIX must be absolute"
        raise ValueError(msg)
    return prefix


def default_helper_directory() -> Path:
    """Select a directory for the pinned helper while preserving older runtimes."""
    helper_version, parser_version = locked_helper_versions()
    return review_prefix() / f"helper-{helper_version}-markdown-it-{parser_version}"


def check_helper(helper: Path) -> dict[str, object]:
    """Probe the actual isolated interpreter with the graph's existing origin checks."""
    if not helper.is_absolute() or not helper.is_file():
        msg = f"Isolated helper Python is missing at {helper}; run just skills-helper-setup or Linux profile setup"
        raise ValueError(msg)
    helper_version, parser_version = locked_helper_versions()
    result = subprocess.run(  # noqa: S603 - explicit interpreter and repository-owned read-only probe.
        [str(helper), "-E", "-s", str(ENVIRONMENT), "--repository", str(ROOT), "--helper-version", helper_version, "--markdown-version", parser_version],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError(f"Isolated helper check failed: {result.stderr.strip()}")
    report: object = json.loads(result.stdout)
    if not isinstance(report, dict):
        msg = "Invalid isolated helper origin report"
        raise TypeError(msg)
    required = {"helper_version", "executable", "prefix", "package", "distribution_root", "version", "record_digest"}
    if set(report) != required or any(not isinstance(value, str) or not value for value in report.values()):
        msg = "Incomplete isolated helper origin report"
        raise ValueError(msg)
    if report["version"] != helper_version or report["helper_version"] != helper_version:
        msg = "Isolated helper origin report has an incompatible version"
        raise ValueError(msg)
    return cast("dict[str, object]", report)  # Exact key-set equality above establishes string keys.


def prepare_helper(directory: Path) -> None:
    """Create a new locked packaged helper; never upgrade an existing frozen helper."""
    directory = directory.absolute()
    if directory.resolve().is_relative_to(ROOT):
        msg = "The helper must be outside the dotfiles checkout"
        raise ValueError(msg)
    python = directory / "bin/python"
    if directory.exists() or directory.is_symlink():
        check_helper(python)
        return
    environment = {key: value for key, value in os.environ.items() if key not in SELECTORS}
    uv = shutil.which("uv")
    if uv is None:
        msg = "uv is required to prepare the isolated helper"
        raise ValueError(msg)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{directory.name}-", dir=directory.parent) as temporary:
        staged = Path(temporary) / "helper"
        environment["UV_PROJECT_ENVIRONMENT"] = str(staged)
        # Relocatable scripts keep working after the verified environment is published.
        subprocess.run(  # noqa: S603 - repository-pinned Python in a new staging directory.
            [uv, "venv", "--relocatable", "--python", (ROOT / ".python-version").read_text().strip(), str(staged)], check=True, env=environment, timeout=600
        )
        subprocess.run(  # noqa: S603 - supported locked sync into the staged environment.
            [uv, "sync", "--locked", "--project", str(ROOT), "--only-group", "tooling", "--no-default-groups", "--link-mode", "copy"],
            check=True,
            env=environment,
            timeout=600,
        )
        check_helper(staged / "bin/python")
        if directory.exists() or directory.is_symlink():
            raise FileExistsError(f"Helper destination appeared during setup: {directory}; preserve it and retry")
        staged.rename(directory)


def main(argv: Sequence[str] | None = None) -> int:
    """Keep installation, helper preparation, and read-only checking explicit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("install", "check", "helper-setup"))
    parser.add_argument("--destination", type=Path, default=Path.home() / ".agents/skills")
    parser.add_argument("--helper", type=Path, help="override the default versioned helper directory")
    args = parser.parse_args(argv)
    try:
        if sys.platform not in {"darwin", "linux"}:
            msg = "Skills setup supports macOS and Linux; other platforms are unverified"
            raise ValueError(msg)
        helper = args.helper if args.helper is not None else default_helper_directory()
        if args.mode == "helper-setup":
            prepare_helper(helper)
            return 0
        # Check runtime and metadata before adding any discovery links.
        check_helper(helper.absolute() / "bin/python")
        for source in skill_sources(SKILLS):
            valid, diagnostic = validate_skill(source)
            if not valid:
                raise ValueError(f"Invalid skill {source.name}: {diagnostic}")
        destination = args.destination.absolute()
        if args.mode == "install":
            link_skills(SKILLS, destination)
        installed = inspect_links(SKILLS, destination, installed=True)
        print(f"Verified {len(installed)} skill directory links, metadata, and isolated helper at {destination}.")
        print("Start a new agent session to verify discovery. This command does not verify an agent's loaded skill catalog.")
        return 0
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"skills: {error}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            print(note, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
