"""Run offline benchmark preflight, then launch a live just review and verify its coverage against the staged inventory."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from itertools import batched
from pathlib import Path
from typing import Any

from research_repo_tools._calibration_process import capture as capture_process_tree
from research_repo_tools.candidate_reuse import parse_candidate_policy, preflight_candidate_release
from research_repo_tools.evidence import parse_evidence, sha256
from research_repo_tools.git_inspect import git_diff_paths_bytes
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, resolve_executable, run_git_bytes
from research_repo_tools.review_protocol import CompletedReview

DEFAULT_REVIEW_TIMEOUT = 30 * 60
GIT_LOCATION_VARIABLES = frozenset(
    {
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
)

# Keep both streams on disk so a killed review still has diagnostics. The pinned
# RRT supervisor contains this isolated launcher and all descendants as one job.
_LOGGED_COMMAND = """\
import subprocess
import sys
with open(sys.argv[1], "wb") as stdout, open(sys.argv[2], "wb") as stderr:
    result = subprocess.run(sys.argv[3:], stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
    if result.returncode < 0:
        stderr.write(f"Review process terminated by signal {-result.returncode}.\\n".encode())
raise SystemExit(result.returncode)
"""


def _review_environment() -> dict[str, str]:
    """Use the selected checkout for all Git operations, including those in the review recipe."""
    return {**{key: value for key, value in os.environ.items() if key.upper() not in GIT_LOCATION_VARIABLES}, "GIT_NO_REPLACE_OBJECTS": "1"}


def _run_review(base: str, tree: Path, timeout: int) -> subprocess.CompletedProcess[bytes]:
    """Run the live recipe under RRT's bounded POSIX group or Windows job."""
    command = (str(resolve_executable("just", cwd=tree)), "review", base)
    with tempfile.TemporaryDirectory(prefix="benchmark-review-") as directory:
        stdout, stderr = (Path(directory) / name for name in ("stdout", "stderr"))
        stdout.touch()
        stderr.touch()
        launcher = (sys.executable, "-I", "-S", "-c", _LOGGED_COMMAND, str(stdout), str(stderr), *command)
        try:
            capture_process_tree(tree, launcher, _review_environment(), timeout)
        except subprocess.TimeoutExpired as error:
            raise subprocess.TimeoutExpired(command, timeout, output=stdout.read_bytes(), stderr=stderr.read_bytes()) from error
        except subprocess.CalledProcessError as error:
            return subprocess.CompletedProcess(command, error.returncode, stdout.read_bytes(), stderr.read_bytes() + (error.stderr or b""))
        except BaseException:
            # Keep the logs before the temporary directory closes, including on Ctrl-C.
            _review_log(stderr.read_bytes(), stdout.read_bytes())
            raise
        return subprocess.CompletedProcess(command, 0, stdout.read_bytes(), stderr.read_bytes())


def _git(repo: Path, *args: str) -> bytes:
    """Run read-only Git inspection without refreshing the repository index."""
    try:
        return run_git_bytes(("--no-replace-objects", "--no-optional-locks", "-C", str(repo), *args), env=_review_environment(), timeout=120).stdout
    except ExecutableNotFoundError as error:
        msg = "Git is required"
        raise ValueError(msg) from error


def _paths(repo: Path, *args: str) -> list[str]:
    """Read complete literal pathnames, including deletes and both sides of renames."""
    paths = _git(repo, "diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", *args, "--")
    return [os.fsdecode(path) for path in paths.split(b"\0") if path]


def _staged_siblings(tree: Path, base: str) -> list[str]:
    """Check the base and index modes even for deleted and replaced links."""
    records = _git(tree, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-ext-diff", "--ignore-submodules=none", base, "--")
    paths = []
    for header, path in batched(records.split(b"\0")[:-1], 2, strict=True):
        old_mode, new_mode, *_ = header.removeprefix(b":").split()
        if b"120000" in (old_mode, new_mode):
            msg = f"use full local review for changed symbolic link: {os.fsdecode(path)}"
            raise ValueError(msg)
        paths.append(os.fsdecode(path))
    return paths


def _case_alias(tree: Path, deleted: str, verified: str) -> bool:
    """Distinguish one case-insensitive directory entry from two hard links."""
    if deleted.casefold() != verified.casefold() or not (tree / deleted).samefile(tree / verified):
        return False
    parent = tree
    for old, new in zip(deleted.split("/"), verified.split("/"), strict=True):
        if old != new:
            names = {entry.name for entry in parent.iterdir()}
            if old in names or new not in names:
                return False
        parent /= new
    return True


def _verify_deleted_siblings(tree: Path, deleted: set[str], verified: set[str]) -> None:
    """Allow a removed file to be absent or replaced by a directory."""
    for name in deleted:
        try:
            mode = (tree / name).lstat().st_mode
        except FileNotFoundError, NotADirectoryError:
            continue
        if not stat.S_ISDIR(mode) and not (stat.S_ISREG(mode) and any(_case_alias(tree, name, other) for other in verified)):
            msg = f"deleted sibling remains in the review worktree: {name}"
            raise ValueError(msg)


def _verify_worktree(tree: Path, staged: list[str]) -> None:
    """Check ordinary Git dirtiness and the unfiltered identity of materialized siblings."""
    unstaged = git_diff_paths_bytes(tree, env=_review_environment(), timeout=120).stdout
    if unstaged or _git(tree, "ls-files", "--others", "--exclude-standard", "-z"):
        msg = "review tree contains unstaged or untracked changes"
        raise ValueError(msg)
    selected = set(staged)
    for record in _git(tree, "ls-files", "-v", "--stage", "-z").split(b"\0")[:-1]:
        metadata, path_bytes = record.split(b"\t", 1)
        flag, mode, object_id, stage = metadata.split()
        if flag.islower() or flag == b"S" or stage != b"0":
            msg = "review tree has index flags or stages that can hide worktree changes"
            raise ValueError(msg)
        name = os.fsdecode(path_bytes)
        if name not in selected:
            continue
        selected.remove(name)
        file_mode = (tree / name).lstat().st_mode
        executable = bool(file_mode & stat.S_IXUSR)
        if (
            mode not in {b"100644", b"100755"}
            or not stat.S_ISREG(file_mode)
            or (os.name != "nt" and executable != (mode == b"100755"))
            or _git(tree, "hash-object", "--no-filters", "--", name).strip() != object_id
        ):
            msg = f"review worktree bytes or mode differ from the staged sibling: {name}"
            raise ValueError(msg)
    _verify_deleted_siblings(tree, selected, set(staged) - selected)


def _review_stamps(tree: Path, staged: list[str]) -> str:
    """Detect edits to materialized inputs, independently of index stat-cache refreshes."""
    stamps = []
    for name in staged:
        selected = tree / name
        path = selected
        while True:
            try:
                stat = path.lstat()
            except FileNotFoundError, NotADirectoryError:
                if path in (tree, path.parent):
                    raise
                path = path.parent
            else:
                break
        stamps.append((str(selected), str(path), stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns))
    return sha256(json.dumps(stamps, ensure_ascii=True).encode("ascii"))


def _base_history(checkout: Path, tree: Path, base: str, tip: str) -> tuple[str, dict[str, str]]:
    """Verify the same comparison ref in both checkouts and preserve its history."""
    ref_history = {}
    resolved_refs = set()
    for role, repository in (("preparation", checkout), ("review", tree)):
        ref = os.fsdecode(_git(repository, "rev-parse", "--verify", "--symbolic-full-name", "--end-of-options", base)).rstrip("\n")
        if not ref.startswith(("refs/heads/", "refs/remotes/")):
            msg = "the live review requires a named comparison branch"
            raise ValueError(msg)
        resolved_refs.add(ref)
        if _git(repository, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip() != tip:
            msg = f"comparison base tip changed in {repository}"
            raise ValueError(msg)
        ref_history[role] = sha256(_git(repository, "reflog", "show", "--format=%H", "--no-patch", ref))
    # Confirm freshness before and after review, including during terminal reconciliation.
    if len(resolved_refs) != 1:
        msg = "comparison branch resolves to different references across the two checkouts"
        raise ValueError(msg)
    if "refs/remotes/origin/main" in resolved_refs and _git(tree, "ls-remote", "--exit-code", "origin", "refs/heads/main").split() != [
        tip.encode(),
        b"refs/heads/main",
    ]:
        msg = "origin/main differs from the remote main branch"
        raise ValueError(msg)
    return resolved_refs.pop(), ref_history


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
    staged = _staged_siblings(tree, base)
    if raw not in outgoing or set(staged) != set(outgoing) - {raw} or _paths(tree, "--cached", preflight.commit) != [raw]:
        msg = "staged review must contain every sibling at its exact preparation identity and omit only the verified payload"
        raise ValueError(msg)
    _verify_worktree(tree, staged)
    canonical_ref, ref_history = _base_history(args.checkout, tree, args.base, args.base_tip)
    return {
        "preparation": preflight.commit,
        "base_ref": args.base,
        "base_tip": args.base_tip,
        "base_reflog_sha256": ref_history,
        "canonical_base_ref": canonical_ref,
        "review_head_ref": os.fsdecode(_git(tree, "rev-parse", "--symbolic-full-name", "HEAD")).rstrip("\r\n"),
        "merge_base": base,
        "payload": raw,
        "publication_sha256": sha256(publication),
        "acquisition_sha256": args.acquisition_sha256,
        "preflight": {"identity": preflight.identity, "changed_paths": preflight.changed_paths},
        "staged_paths": staged,
        "review_input_stamps_sha256": _review_stamps(tree, staged),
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
            "reused": False,
            "reviewed_files": list() as files,
        } if (
            type(findings) is int
            and findings >= 0
            and all(isinstance(path, str) and path for path in files)
            and terminal.get("unreviewed_files", []) == []
            and type(terminal.get("unreviewed_file_count", 0)) is int
            and terminal.get("unreviewed_file_count", 0) == 0
        ):
            return CompletedReview(findings, tuple(files), reused=False)
        case _:
            msg = "terminal branch review lacks complete coverage of the staged inventory"
            raise ValueError(msg)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject JSON records with ambiguous member values."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        msg = "duplicate field in branch review output"
        raise ValueError(msg)
    return fields


def _terminal_record(stdout: bytes) -> dict[str, Any]:
    """Find one RRT outcome, allowing the recipe to print a plain-text footer."""
    terminal = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line, object_pairs_hook=_unique_fields)
        except json.JSONDecodeError, UnicodeDecodeError:
            continue
        if terminal is not None:
            msg = "structured output after the terminal branch review is ambiguous"
            raise ValueError(msg)
        if isinstance(event, dict) and event.get("type") == "rrt_review_result":
            terminal = event
    if terminal is None:
        msg = "terminal branch review lacks complete coverage of the staged inventory"
        raise ValueError(msg)
    return terminal


def reconcile_review(args: argparse.Namespace) -> dict[str, Any]:
    """Run just review once against the supplied base and verify its terminal result and coverage."""
    timeout = getattr(args, "review_timeout", DEFAULT_REVIEW_TIMEOUT)
    if type(timeout) is not int or timeout <= 0:
        msg = "review timeout must be a positive number of seconds"
        raise ValueError(msg)
    try:
        selection = _selection(args)
        result = _run_review(args.base, args.review_tree, timeout)
        _review_log(result.stderr, result.stdout)
        if result.returncode or not result.stdout.strip():
            msg = f"local branch review requires successful terminal completion (exit {result.returncode})"
            raise ValueError(msg)
        terminal = _terminal_record(result.stdout)
        if sorted(_completed_review(terminal).reviewed_files) != sorted(selection["staged_paths"]):
            msg = "terminal branch review lacks complete coverage of the staged inventory"
            raise ValueError(msg)
        if _selection(args) != selection:
            msg = "benchmark preparation or review selection changed during the branch review"
            raise ValueError(msg)
    except subprocess.TimeoutExpired as error:
        _review_log(error.stderr, error.stdout)
        raise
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
    except subprocess.CalledProcessError as error:
        print(format_exception_diagnostics(error), file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, ExecutableNotFoundError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
