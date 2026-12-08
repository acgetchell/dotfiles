"""Run offline benchmark preflight, then launch a live just review and verify its coverage against the staged inventory."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from research_repo_tools.candidate_reuse import parse_candidate_policy, preflight_candidate_release
from research_repo_tools.evidence import parse_evidence, sha256
from research_repo_tools.process import ExecutableNotFoundError, run_command_bytes
from research_repo_tools.review_protocol import CompletedReview

DEFAULT_REVIEW_TIMEOUT = 30 * 60


def _git(repo: Path, *args: str) -> bytes:
    """Run read-only Git inspection without refreshing the repository index."""
    git = shutil.which("git")
    if git is None:
        msg = "Git is required"
        raise ValueError(msg)
    result = run_command_bytes(git, ("--no-replace-objects", "--no-optional-locks", "-C", str(repo), *args), check=False, timeout=120)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace") or f"Git comparison failed: {args}")
    return result.stdout


def _paths(repo: Path, *args: str) -> list[str]:
    """Read complete literal pathnames, including deletes and both sides of renames."""
    paths = _git(repo, "diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", *args, "--")
    return [os.fsdecode(path) for path in paths.split(b"\0") if path]


def _selection(args: argparse.Namespace) -> dict[str, Any]:
    """Recheck the preparation commit, staging projection and live base tip."""
    publication = (args.owner / "publication.json").read_bytes()
    preflight = preflight_candidate_release(
        args.checkout,
        parse_evidence((args.owner / "run.json").read_bytes(), (args.owner / "evidence.json").read_bytes()),
        parse_candidate_policy((args.owner / "policy.json").read_bytes()),
        commit=args.preparation,
        acquisition_sha256=args.acquisition_sha256,
        publication_receipt=publication,
        publication_sha256=args.publication_sha256,
    )
    receipt = json.loads(publication)
    raw = f"{receipt['archive']}/runs/{preflight.identity}/run.json"
    tree = args.review_tree
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.base_tip) or args.base.startswith("-"):
        msg = "expected the base reference and its original full tip"
        raise ValueError(msg)
    base = _git(tree, "merge-base", "--all", args.base_tip, preflight.commit).decode().strip()
    if _git(tree, "rev-parse", "HEAD").decode().strip() != base:
        msg = "review tree must start at the unique preparation merge base"
        raise ValueError(msg)
    outgoing = _paths(tree, base, preflight.commit)
    staged = _paths(tree, "--cached", base)
    if raw not in outgoing or set(staged) != set(outgoing) - {raw} or _paths(tree, "--cached", preflight.commit) != [raw]:
        msg = "staged review must contain every sibling at its exact preparation identity and omit only the verified payload"
        raise ValueError(msg)
    flags = _git(tree, "ls-files", "-v", "-z").split(b"\0")
    if any(flag[:1].islower() or flag.startswith(b"S ") for flag in flags):
        msg = "review tree has index flags that can hide worktree changes"
        raise ValueError(msg)
    if _paths(tree) or _git(tree, "ls-files", "--others", "--exclude-standard", "-z"):
        msg = "review tree contains unstaged or untracked changes"
        raise ValueError(msg)
    for repository in {args.checkout, tree}:
        if _git(repository, "rev-parse", "--verify", "--end-of-options", args.base + "^{commit}").decode().strip() != args.base_tip:
            msg = f"comparison base tip changed in {repository}"
            raise ValueError(msg)
    return {
        "preparation": preflight.commit,
        "base_ref": args.base,
        "base_tip": args.base_tip,
        "merge_base": base,
        "payload": raw,
        "publication_sha256": sha256(publication),
        "acquisition_sha256": args.acquisition_sha256,
        "preflight": {"identity": preflight.identity, "changed_paths": preflight.changed_paths},
        "staged_paths": staged,
    }


def _review_log(stderr: bytes | None, stdout: bytes | None) -> None:
    """Preserve diagnostics on success, failure and timeout without mixing them into the receipt."""
    for stream in (stderr, stdout):
        if stream is not None:
            print(stream.decode("utf-8", errors="backslashreplace"), file=sys.stderr, end="")


def _completed_review(terminal: object) -> CompletedReview:
    """Parse the pinned supplier's completed variant before comparing inventory."""
    match terminal:
        case {
            "type": "rrt_review_result",
            "schema": "research-repo-tools/review-result/v1",
            "status": "completed",
            "skipped": False,
            "findings": int() as findings,
            "reused": bool() as reused,
            "reviewed_files": list() as files,
        } if (
            type(findings) is int
            and findings >= 0
            and all(isinstance(path, str) and path for path in files)
            and terminal.get("unreviewed_files", []) == []
            and type(terminal.get("unreviewed_file_count", 0)) is int
            and terminal.get("unreviewed_file_count", 0) == 0
        ):
            return CompletedReview(findings, tuple(files), reused)
    msg = "terminal branch review lacks complete coverage of the staged inventory"
    raise ValueError(msg)


def reconcile_review(args: argparse.Namespace) -> dict[str, Any]:
    """Run just review once against the supplied base and verify its terminal result and coverage."""
    timeout = getattr(args, "review_timeout", DEFAULT_REVIEW_TIMEOUT)
    if type(timeout) is not int or timeout <= 0:
        msg = "review timeout must be a positive number of seconds"
        raise ValueError(msg)
    selection = _selection(args)
    try:
        result = run_command_bytes("just", ("review", args.base), cwd=args.review_tree, input=b"", check=False, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        _review_log(error.stderr, error.stdout)
        raise
    _review_log(result.stderr, result.stdout)
    lines = result.stdout.splitlines()
    if result.returncode or not lines:
        msg = f"local branch review requires successful terminal completion (exit {result.returncode})"
        raise ValueError(msg)
    terminal = json.loads(lines[-1])
    if sorted(_completed_review(terminal).reviewed_files) != sorted(selection["staged_paths"]):
        msg = "terminal branch review lacks complete coverage of the staged inventory"
        raise ValueError(msg)
    if _selection(args) != selection:
        msg = "benchmark preparation or review selection changed during the branch review"
        raise ValueError(msg)
    return {**selection, "review_exit_code": result.returncode, "review_stdout_sha256": sha256(result.stdout), "terminal_review": terminal}


def main() -> int:
    """Print one evidence record after successful reconciliation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-timeout", type=int, default=DEFAULT_REVIEW_TIMEOUT, help="time limit for the live review in seconds (default: %(default)s)")
    for option in ("checkout", "review-tree", "owner"):
        parser.add_argument("--" + option, required=True, type=Path)
    for option in ("base", "base-tip", "preparation", "acquisition-sha256", "publication-sha256"):
        parser.add_argument("--" + option, required=True)
    try:
        print(json.dumps(reconcile_review(parser.parse_args()), indent=2))
    except (ValueError, OSError, TypeError, KeyError, ExecutableNotFoundError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
