"""Check the installed helper's origin before retaining any runtime resources."""

import argparse
import base64
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

ORIGIN_FILE = "python-origin.json"
_PACKAGE = "research_repo_tools"
# Generated from the dotfiles supplier pin for standalone and frozen skill copies.
STANDALONE_HELPER_VERSION = "0.3.8"
_HISTORICAL_APIS = {
    "archives": ("ArchiveLimits",),
    "evidence": ("sha256",),
    "git_inspect": ("git_diff_paths_bytes", "git_status_bytes"),
    "process": ("ExecutableNotFoundError", "format_exception_diagnostics", "run_command_bytes", "run_git_bytes"),
    "release_tags": ("validate_semver",),
}
_MARKDOWN_APIS = {**_HISTORICAL_APIS, "_archive_paths": ("ArchivePaths",), "toolchain_config": ("home",)}
REQUIRED_APIS = {**_MARKDOWN_APIS, "review_clean": ("_head",)}


def _requirements(origin_version: str | None) -> tuple[dict[str, tuple[str, ...]], bool]:
    """Version exceptions apply only to explicit origin probes of older packages."""
    if origin_version is not None:
        from packaging.version import Version  # noqa: PLC0415 - only the versioned origin probe needs the release boundaries.

        release = Version(origin_version)
        if release < Version("0.3.0"):
            return _HISTORICAL_APIS, False
        if release < Version("0.3.8"):
            return _MARKDOWN_APIS, True
    return REQUIRED_APIS, True


def check_helper_compatibility(*, origin_version: str | None = None) -> None:
    """Check capture dependencies before setup, allowing origin probes of historical helpers."""
    try:
        apis, require_markdown = _requirements(origin_version)
        for module, names in apis.items():
            imported = importlib.import_module(f"{_PACKAGE}.{module}")
            for name in names:
                if not callable(getattr(imported, name, None)):
                    raise TypeError(f"missing callable {_PACKAGE}.{module}.{name}")
        if require_markdown and importlib.util.find_spec("markdown_it") is None:
            msg = "missing Markdown parser (markdown-it-py)"
            raise ImportError(msg)
    except (ImportError, TypeError) as error:
        msg = (
            f"incompatible review helper: {error}; create a new isolated packaged helper with research-repo-tools=={STANDALONE_HELPER_VERSION} "
            "and markdown-it-py using review-graph/references/python-environment.md. Preserve existing frozen runs and their original helper."
        )
        raise ValueError(msg) from error


def _installed_package() -> tuple[importlib.metadata.Distribution, Path]:
    """Return the distribution and import origin after verifying the origin file's SHA-256 against RECORD."""
    spec = importlib.util.find_spec(_PACKAGE)
    if spec is None or spec.origin is None:
        msg = "review runtime requires the installed research-repo-tools dependency"
        raise ValueError(msg)
    try:
        distribution = importlib.metadata.distribution("research-repo-tools")
    except importlib.metadata.PackageNotFoundError as error:
        msg = "review helper import has no installed research-repo-tools distribution metadata"
        raise ValueError(msg) from error
    direct_url_text = distribution.read_text("direct_url.json")
    direct_url = {} if direct_url_text is None else json.loads(direct_url_text)
    directory = direct_url.get("dir_info", {}) if isinstance(direct_url, dict) else None
    if not isinstance(directory, dict) or not isinstance(directory.get("editable", False), bool):
        msg = "review helper direct_url.json requires an object with a boolean editable flag when supplied"
        raise TypeError(msg)
    if directory.get("editable"):
        msg = "review helper origin is an editable research-repo-tools installation; use an isolated packaged helper"
        raise ValueError(msg)
    origin = Path(spec.origin).resolve()
    entries = [entry for entry in distribution.files or () if str(entry) == f"{_PACKAGE}/__init__.py"]
    if len(entries) != 1 or Path(str(distribution.locate_file(entries[0]))).resolve() != origin:
        msg = "review helper import origin does not match its installed distribution RECORD"
        raise ValueError(msg)
    entry = entries[0]
    if entry.hash is None or entry.hash.mode != "sha256":
        msg = "review helper distribution requires a SHA-256 RECORD for its package origin"
        raise ValueError(msg)
    actual = base64.urlsafe_b64encode(hashlib.sha256(origin.read_bytes()).digest()).decode().rstrip("=")
    if actual != entry.hash.value:
        msg = "review helper package origin differs from its installed distribution RECORD"
        raise ValueError(msg)
    return distribution, origin


def _check_isolation(repository: Path, prefix: Path, executable: Path) -> None:
    """Require an external virtual environment and interpreter flags that isolate the helper from user configuration."""
    if sys.prefix == sys.base_prefix or prefix.is_relative_to(repository) or executable.is_relative_to(repository):
        msg = "isolated helper requires a separate virtual environment outside the reviewed repository"
        raise ValueError(msg)
    # uv sets VIRTUAL_ENV to the newly selected helper; it is not evidence of
    # reuse. Check actual paths here; the launch clears discovery selectors.
    if not sys.flags.ignore_environment or not sys.flags.no_user_site:
        msg = "isolated helper requires Python -E -s to ignore Python environment selectors and user site packages"
        raise ValueError(msg)


def capture_python_origin(repository: Path, helper_version: str | None = None) -> dict[str, Any]:
    """Verify package provenance and, when requested, an independent helper environment."""
    prefix, executable = Path(sys.prefix).resolve(), Path(sys.executable).absolute()
    if helper_version is not None:
        _check_isolation(repository.resolve(), prefix, executable)
    distribution, package = _installed_package()
    site = Path(str(distribution.locate_file(""))).resolve()
    if (helper_version is not None and not site.is_relative_to(prefix)) or not package.is_relative_to(site):
        msg = "review helper distribution/import must belong to the executing Python environment"
        raise ValueError(msg)
    if helper_version is not None and distribution.version != helper_version:
        raise ValueError(f"review helper requires research-repo-tools=={helper_version}, found {distribution.version}")
    return {
        "helper_version": helper_version,
        "executable": str(executable),
        "prefix": str(prefix),
        "package": str(package),
        "distribution_root": str(site),
        "version": distribution.version,
        "record_digest": "sha256:" + hashlib.sha256((distribution.read_text("RECORD") or "").encode()).hexdigest(),
    }


def verify_helper_environment(origin: object) -> None:
    """Keep an isolated run bound to its original environment, even for shared Python binaries."""
    if not isinstance(origin, dict) or "helper_version" not in origin:
        msg = "frozen helper origin requires an explicit helper_version"
        raise ValueError(msg)
    if origin["helper_version"] is None:
        return
    if not isinstance(origin["helper_version"], str) or not origin["helper_version"].strip():
        msg = "frozen isolated helper requires a nonempty helper_version"
        raise ValueError(msg)
    if str(Path(sys.executable).absolute()) != origin.get("executable") or str(Path(sys.prefix).resolve()) != origin.get("prefix"):
        msg = "frozen isolated helper requires its original interpreter invocation and environment"
        raise ValueError(msg)
    if not sys.flags.ignore_environment or not sys.flags.no_user_site:
        msg = "frozen isolated helper requires Python -E -s"
        raise ValueError(msg)


def check_retained_origin(destination: Path, helper_version: str | None) -> None:
    """Never retrofit an isolation claim or a new version onto an existing runtime."""
    if helper_version is None:
        return
    path = destination / ORIGIN_FILE
    origin = json.loads(path.read_bytes()) if path.is_file() else None
    if not isinstance(origin, dict) or origin.get("helper_version") != helper_version:
        msg = "frozen runtime helper origin policy cannot change; retain its evidence and report the setup blocker"
        raise ValueError(msg)


def main() -> int:
    """Check the installed helper imports and print the Python environment provenance."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-helper-version", action="version", version=STANDALONE_HELPER_VERSION, help="print this skill's standalone RRT pin and exit")
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--helper-version", required=True)
    parser.add_argument("--markdown-version", help="require the managed helper's locked markdown-it-py version")
    args = parser.parse_args()
    try:
        check_helper_compatibility(origin_version=args.helper_version)
        if args.markdown_version is not None:
            installed = importlib.metadata.version("markdown-it-py")
            if installed != args.markdown_version:
                raise ValueError(f"review helper requires markdown-it-py=={args.markdown_version}, found {installed}")
        print(json.dumps(capture_python_origin(args.repository, args.helper_version), sort_keys=True))
    except (ImportError, OSError, TypeError, ValueError) as error:
        print(f"review helper origin: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
