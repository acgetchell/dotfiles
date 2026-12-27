"""Replay a long literal path selection from its original capture manifest."""

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from review_graph_integrity import GIT_OBJECT_ID_RE, digest_json, parse_sha256_digest
from review_graph_results import read_json_object
from review_graph_session import runtime_command, verify_current_snapshot

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class CaptureSelection:
    """Absolute capture location and the identity of its ordered requested paths."""

    capture: Path
    digest: str

    def __post_init__(self) -> None:
        """Bind the absolute source and digest before they can be rendered as arguments."""
        if not isinstance(self.capture, Path) or not self.capture.is_absolute():
            msg = "selection requires an absolute capture path"
            raise ValueError(msg)
        parse_sha256_digest(self.digest, "selection digest")

    def arguments(self) -> list[str]:
        """Render one reference for the capture CLI and the independent diff."""
        return ["--paths-from-capture", str(self.capture), "--paths-digest", self.digest]

    def read(self) -> list[str]:
        """Read ordered repository-relative paths and verify the digest of that list."""
        if not self.capture.is_file():
            msg = f"selection requires an existing absolute capture file: {self.capture}"
            raise ValueError(msg)
        paths = read_json_object(self.capture).get("requested_paths")
        if (
            not isinstance(paths, list)
            or not paths
            or not all(isinstance(path, str) and path and "\0" not in path and not Path(path).anchor and ".." not in Path(path).parts for path in paths)
        ):
            msg = f"invalid requested_paths in retained capture: {self.capture}"
            raise ValueError(msg)
        if digest_json(paths) != self.digest:
            msg = f"requested_paths digest mismatch in retained capture: {self.capture}"
            raise ValueError(msg)
        return cast("list[str]", paths)

    def diff_command(self, prefix: Sequence[str]) -> str:
        """Build the exact immutable-base command recognized during repair and handoff."""
        return shlex.join(runtime_command(Path(__file__), "--git-diff", shlex.join(prefix), *self.arguments()))

    @classmethod
    def from_tail(cls, words: Sequence[str]) -> CaptureSelection | None:
        """Parse the trailing capture flags, returning None if absent or malformed."""
        if len(words) < 4 or words[-4] != "--paths-from-capture" or words[-2] != "--paths-digest":
            return None
        try:
            return cls(Path(words[-3]), words[-1])
        except ValueError:
            return None


def branch_sides_command(base: str, paths: Sequence[str], selection: CaptureSelection | None) -> str:
    """Render separate committed, staged and working diffs over the same literal selection."""
    tail = selection.arguments() if selection else ["--", *(paths or ["."])]
    return shlex.join(runtime_command(Path(__file__), "--branch-sides", base, *tail))


def _show_branch_sides(git: str, base: str, paths: Sequence[str], environment: dict[str, str]) -> int:
    """Show each Git side over literal paths, preserving the first failing exit code."""
    if not GIT_OBJECT_ID_RE.fullmatch(base):
        msg = "branch comparison requires an immutable merge base"
        raise ValueError(msg)
    for label, revisions in (("Committed", [base, "HEAD"]), ("Staged", ["--cached", "HEAD"]), ("Worktree", [])):
        print(label, flush=True)
        command = [git, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", *revisions, "--", *paths]
        result = subprocess.run(command, env=environment, check=False)  # noqa: S603 - fixed local Git comparison, literal path operands.
        if result.returncode:
            return result.returncode
    return 0


def main() -> int:
    """Stream the selected Git comparisons over the original literal path selection."""
    from capture_scope import capture_git_environment  # noqa: PLC0415 - capture_scope imports CaptureSelection.
    from review_graph_git import literal_diff_base  # noqa: PLC0415 - review_graph_git imports CaptureSelection.

    parser = argparse.ArgumentParser(description=__doc__)
    comparisons = parser.add_mutually_exclusive_group(required=True)
    comparisons.add_argument("--git-diff", help="Literal worktree or staged diff prefix with an immutable base")
    comparisons.add_argument("--branch-sides", help="Show merge base to HEAD, HEAD to index, and index to worktree")
    parser.add_argument("--paths-from-capture", type=Path)
    parser.add_argument("--paths-digest")
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    try:
        verify_current_snapshot()
        if args.paths_from_capture is not None or args.paths_digest is not None:
            if args.paths or args.paths_from_capture is None or args.paths_digest is None:
                msg = "supply the capture path and digest together without inline paths"
                raise ValueError(msg)
            paths = CaptureSelection(args.paths_from_capture, args.paths_digest).read()
        elif args.branch_sides is not None and args.paths:
            paths = args.paths
        else:
            msg = "comparison requires a path selection"
            raise ValueError(msg)
        git = shutil.which("git")
        if git is None:
            msg = "git is unavailable"
            raise ValueError(msg)
        environment = capture_git_environment()
        environment["GIT_OPTIONAL_LOCKS"] = "0"
        if args.branch_sides is not None:
            return _show_branch_sides(git, args.branch_sides, paths, environment)
        prefix = shlex.split(args.git_diff)
        if literal_diff_base(prefix, staged=bool({"--cached", "--staged"}.intersection(prefix))) is None:
            msg = "selection requires a literal diff against an immutable Git base"
            raise ValueError(msg)
        os.execve(git, [git, *prefix[1:], "--", *paths], environment)  # noqa: S606 - resolved Git executable, validated flags and literal operands.
    except (OSError, ValueError) as error:
        print(f"review_graph_selection: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
