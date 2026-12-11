"""Keep standalone RRT consumers in sync with the repository's selected supplier."""

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
SUPPLIER = Path("dependency-sources.toml")
SKILLS = Path("agents/.agents/skills")
WORKFLOW = Path(".github/workflows/dependabot-auto-merge.yml")
HELPER = SKILLS / "review-graph/scripts/review_graph_environment.py"
UPSTREAM = "https://github.com/acgetchell/research-repo-tools"
VERSION = r"[0-9][A-Za-z0-9.!+_-]*"
# This selector runs before the project environment exists. Match canonical public PyPI versions.
_NUMBER = r"(?:0|[1-9][0-9]*)"
_RELEASE = re.compile(rf"(?:[1-9][0-9]*!)?{_NUMBER}(?:\.{_NUMBER})*(?:(?:a|b|rc){_NUMBER})?(?:\.post{_NUMBER})?(?:\.dev{_NUMBER})?")
WORKFLOW_PIN = re.compile(rf"(?m)^( *uses: acgetchell/research-repo-tools/\.github/workflows/dependabot-approve\.yml@)([0-9a-f]{{40}}) # v({VERSION})\s*$")
TAG_LINK = rf"({re.escape(UPSTREAM)}/(?:blob|tree)/v){VERSION}"


def release_version(value: object) -> str:
    """Read a release identifier safe to use in both an exact requirement and a Git tag."""
    if not isinstance(value, str) or _RELEASE.fullmatch(value) is None:
        raise ValueError(f"Invalid RRT release version: {value!r}")
    return value


def supplier_version(policy: str) -> str:
    """Read the single release selection used by the dependency verifier."""
    return release_version(tomllib.loads(policy)["sources"]["tooling"]["version"])


def tag_commit(version: str) -> str:
    """Resolve lightweight and annotated tags to the commit required by GitHub Actions."""
    from research_repo_tools.process import ExecutableNotFoundError, run_git_command  # noqa: PLC0415 - the version query runs before installing RRT.

    ref = f"refs/tags/v{version}"
    try:
        result = run_git_command(["ls-remote", "--exit-code", "--tags", UPSTREAM, ref, ref + "^{}"], timeout=30)
    except ExecutableNotFoundError as error:
        msg = "Git is required to update the pinned approval workflow"
        raise ValueError(msg) from error
    refs = {}
    for line in result.stdout.splitlines():
        oid, name = line.split("\t")
        if name in refs or name not in {ref, ref + "^{}"} or not re.fullmatch(r"[0-9a-f]{40}", oid):
            raise ValueError(f"Unexpected Git object for RRT {version}")
        refs[name] = oid
    if ref not in refs:
        raise ValueError(f"Missing RRT release tag v{version}")
    return refs.get(ref + "^{}", refs[ref])


def update_policy(policy: str, version: str) -> str:
    """Replace just the version in the tooling source table, preserving surrounding TOML."""
    header = re.search(r"(?m)^\[sources\.tooling\][^\S\n]*(?:#[^\n]*)?\n", policy)
    if header is None:
        msg = "Cannot locate [sources.tooling] in dependency-sources.toml"
        raise ValueError(msg)
    start = header.end()
    end = re.search(r"(?m)^\s*\[", policy[start:])
    stop = start + end.start() if end else len(policy)
    table, count = re.subn(rf"""(?m)^([ \t]*version[ \t]*=[ \t]*)(["']){VERSION}\2""", rf'\g<1>"{version}"', policy[start:stop])
    if count != 1:
        msg = "Cannot locate the exact version in [sources.tooling]"
        raise ValueError(msg)
    return policy[:start] + table + policy[stop:]


def projections(root: Path, version: str, *, check: bool) -> tuple[dict[Path, bytes], dict[Path, bytes]]:
    """Prepare matching input snapshots and their versioned replacements."""
    notebook = SKILLS / "jupyter-notebook-review/references/shared-notebooks.md"
    # Shared tooling also cites historical releases. Only its current path API link moves.
    references = {
        HELPER: rf'(?m)^(STANDALONE_HELPER_VERSION = "){VERSION}(?=")',
        notebook: rf"({re.escape(UPSTREAM)}/(?:blob|tree)/v|research-repo-tools(?:\[[a-z0-9,-]+\])?==){VERSION}",
        SKILLS / "pr-push-gate/references/benchmark-review.md": TAG_LINK + r"(?=/)",
        Path("docs/shared-tooling.md"): TAG_LINK + r"(?=/docs/files-api\.md)",
    }
    originals: dict[Path, bytes] = {}
    updates: dict[Path, bytes] = {}
    for path, pattern in references.items():
        path = root / path
        originals[path] = path.read_bytes()
        text, count = re.subn(pattern, rf"\g<1>{version}", originals[path].decode("utf-8"))
        if count == 0:
            raise ValueError(f"Expected release reference missing from {path}")
        if text.encode() != originals[path]:
            updates[path] = text.encode()

    workflow = root / WORKFLOW
    originals[workflow] = workflow.read_bytes()
    text = originals[workflow].decode("utf-8")
    pins = list(WORKFLOW_PIN.finditer(text))
    if len(pins) != 1:
        raise ValueError(f"Expected one immutable approval workflow reference in {WORKFLOW}")
    pin = pins[0]
    if pin[3] != version:
        # The offline check only reports drift. Sync resolves the new tag before publishing.
        commit = pin[2] if check else tag_commit(version)
        updates[workflow] = (text[: pin.start(2)] + f"{commit} # v{version}" + text[pin.end(3) :]).encode()
    return originals, updates


def sync(root: Path, *, version: str | None = None, check: bool = False) -> None:
    """Verify or update the release mirrors, retaining historical version references."""
    policy = (root / SUPPLIER).read_bytes().decode("utf-8")
    current = supplier_version(policy)
    target = current if version is None else release_version(version)
    from skills_install import locked_versions  # noqa: PLC0415 - reading the source must work before the project environment exists.

    if locked_versions(root, "research-repo-tools") != (target,):
        raise ValueError(f"uv.lock must select RRT {target}; run just shared-python-update")
    originals, changes = projections(root, target, check=check)
    originals[root / SUPPLIER] = policy.encode()
    if target != current:
        changes[root / SUPPLIER] = update_policy(policy, target).encode()
    if check and changes:
        raise ValueError("RRT release references need synchronization: " + ", ".join(map(str, changes)))
    if changes:
        from research_repo_tools.files import replace_many  # noqa: PLC0415 - the bootstrap version query only needs the standard library.

        replace_many(changes, expected=originals)
        for path in changes:
            print(f"Updated {path.relative_to(root)}")


def main(argv: Sequence[str] | None = None) -> int:
    """Expose the repository's offline drift check and maintainer update commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version").add_argument("override", nargs="?")
    commands.add_parser("check")
    commands.add_parser("sync").add_argument("--version")
    args = parser.parse_args(argv)
    try:
        if args.command == "version":
            print(release_version(args.override) if args.override else supplier_version((ROOT / SUPPLIER).read_text(encoding="utf-8")))
        elif args.command == "check":
            sync(ROOT, check=True)
        else:
            sync(ROOT, version=args.version)
        return 0
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"RRT release: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
