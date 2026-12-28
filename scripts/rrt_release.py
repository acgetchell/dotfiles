"""Keep standalone RRT consumers in sync with the repository's selected supplier."""

import argparse
import re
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
TAG_LINK = rf"({re.escape(UPSTREAM)}/(?:blob|tree)/v){VERSION}"


def release_version(value: object) -> str:
    """Read a release identifier safe to use in both an exact requirement and a Git tag."""
    if not isinstance(value, str) or _RELEASE.fullmatch(value) is None:
        raise ValueError(f"Invalid RRT release version: {value!r}")
    return value


def supplier_version(policy: str) -> str:
    """Read the single release selection used by the dependency verifier."""
    return release_version(tomllib.loads(policy)["sources"]["tooling"]["version"])


def projections(root: Path, version: str, just: str, markdown: str) -> tuple[dict[Path, bytes], dict[Path, bytes]]:
    """Prepare matching input snapshots and their versioned replacements."""
    from research_repo_tools import dependency_sources, tool_pins, workflow_uses  # noqa: PLC0415 - the version query uses only the standard library.

    notebook = SKILLS / "jupyter-notebook-review/references/shared-notebooks.md"
    environment = SKILLS / "review-graph/references/python-environment.md"
    # Preserve historical release citations in the tooling guide.
    references = {
        HELPER: (rf'(?m)^(STANDALONE_HELPER_VERSION = "){VERSION}(?=")', version),
        environment: (rf"""((['"])markdown-it-py[ \t]*==[ \t]*)(?P<parser>{VERSION})(?=\2)""", markdown),
        notebook: (rf"({re.escape(UPSTREAM)}/(?:blob|tree)/v|research-repo-tools(?:\[[a-z0-9,-]+\])?==){VERSION}", version),
        SKILLS / "local-validation/references/benchmark-review.md": (TAG_LINK + r"(?=/)", version),
        Path("docs/shared-tooling.md"): (TAG_LINK + r"(?=/docs/files-api\.md)", version),
    }
    originals: dict[Path, bytes] = {}
    updates: dict[Path, bytes] = {}
    for path, (pattern, pin) in references.items():
        path = root / path
        originals[path] = path.read_bytes()
        original = originals[path].decode("utf-8")
        if path == root / environment:
            # Parser pins follow locked_versions, including canonical local labels.
            for match in re.finditer(pattern, original):
                try:
                    dependency_sources.exact_version("python", match["parser"], local=True)
                except ValueError as error:
                    raise ValueError(f"Invalid markdown-it-py version in {path}: {match['parser']!r}") from error
        text, count = re.subn(pattern, rf"\g<1>{pin}", original)
        # The standalone guide installs the parser via uv add, uv run and uv pip.
        if path == root / environment and count != 3:
            raise ValueError(f"Expected three quoted exact markdown-it-py requirements in {path}")
        if count == 0:
            raise ValueError(f"Expected release reference missing from {path}")
        if text.encode() != originals[path]:
            updates[path] = text.encode()

    # The shared updater owns the reusable workflow. Detect drift offline without editing it.
    workflow = root / WORKFLOW
    originals[workflow] = workflow.read_bytes()
    text = workflow_uses.decode_workflow(workflow, originals[workflow])
    calls = workflow_uses.references(workflow, text)
    caller = calls[0] if len(calls) == 1 else None
    expected = "acgetchell/research-repo-tools/.github/workflows/dependabot-approve.yml"
    if (
        caller is None
        or caller.external is None
        or caller.external.action != expected
        or not workflow_uses.SHA.fullmatch(caller.external.ref)
        or workflow_uses.version_comment(caller, text)[2] != f"v{version}"
    ):
        raise ValueError(f"{WORKFLOW} must call {expected} exactly once at v{version}. Run just shared-python-plan")

    justfile = root / "justfile"
    originals[justfile] = justfile.read_bytes()
    text, changed = tool_pins.update_text(originals[justfile].decode(), {"rust-just": just}, {"just_version": "rust-just"})
    if changed:
        updates[justfile] = text.encode()
    return originals, updates


def sync(root: Path, *, version: str | None = None, check: bool = False) -> None:
    """Verify or update the release mirrors, retaining historical version references."""
    policy = (root / SUPPLIER).read_bytes().decode("utf-8")
    current = supplier_version(policy)
    target = current if version is None else release_version(version)
    from research_repo_tools.toml_source import replace_string  # noqa: PLC0415 - the version query uses only the standard library.

    from skills_install import locked_versions  # noqa: PLC0415 - standalone version lookup runs before installation.

    locked, just, markdown = locked_versions(root, "research-repo-tools", "rust-just", "markdown-it-py")
    if locked != target:
        raise ValueError(
            f"uv.lock must select RRT {target}. Run 'just shared-python-plan {target}' and review the changes. "
            f"Then run 'just shared-python-update {target} PLAN_ID' with the printed plan ID."
        )
    originals, changes = projections(root, target, just, markdown)
    originals[root / SUPPLIER] = policy.encode()
    if target != current:
        changes[root / SUPPLIER] = replace_string(policy, "sources.tooling", "version", target).encode()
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
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(f"RRT release: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
