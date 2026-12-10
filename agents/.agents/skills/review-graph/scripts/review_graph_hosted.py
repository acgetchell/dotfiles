"""Report hosted results separately from coverage of the delivered source."""

import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from capture_scope import _run_git, committed_path_identities
from research_repo_tools.process import ExecutableNotFoundError
from review_graph_integrity import GIT_OBJECT_ID_RE

if TYPE_CHECKING:
    from review_graph_reuse import ReviewSourceSnapshot


@dataclass(frozen=True, slots=True)
class _TestedTree:
    """A hosted commit paired with its verified Git tree identity."""

    head_sha: str
    git_tree_id: str

    @classmethod
    def resolve(cls, git: str, repository: Path, head: str) -> _TestedTree | None:
        """Look up the commit's tree locally, returning None when its identity cannot be established."""
        if GIT_OBJECT_ID_RE.fullmatch(head) is None:
            return None
        try:
            output = _run_git(git, repository, ("rev-parse", "--verify", head + "^{tree}"))
            tree = output.removesuffix(b"\r\n") if output.endswith(b"\r\n") else output.removesuffix(b"\n")
            oid = tree.decode("ascii")
        except ExecutableNotFoundError, OSError, RuntimeError, UnicodeDecodeError:
            return None
        if len(oid) != len(head) or GIT_OBJECT_ID_RE.fullmatch(oid) is None:
            return None
        algorithm = "sha1" if len(head) == 40 else "sha256"
        return cls(head, f"git:{algorithm}:tree:{oid}")


def _matches_committed_source(git: str, snapshot: ReviewSourceSnapshot, tree_id: str) -> bool:
    """Compare opaque gitlinks against clean committed identities when needed."""
    if (captured_tree_id := snapshot.git_tree_id) is not None:
        return captured_tree_id == tree_id
    committed = committed_path_identities(git, Path(snapshot.repository_root), snapshot.head)
    return committed == {path: identity for path, identity in snapshot.repository_path_fingerprints if identity != "absent"}


def hosted_coverage(record: dict[str, Any], snapshot: ReviewSourceSnapshot | None) -> dict[str, Any]:
    """Bind observed commits to immutable trees, never to an observer's host."""
    results = record.get("native_ci", [])
    heads = sorted({item["head_sha"] for item in results})
    identities = []
    covers_current = False
    if snapshot is not None:
        snapshot.verify()
        git = shutil.which("git")
        if git is not None:
            identities = [tree for head in heads if (tree := _TestedTree.resolve(git, Path(snapshot.repository_root), head)) is not None]
            if heads == [snapshot.head] and len(identities) == 1:
                try:
                    covers_current = _matches_committed_source(git, snapshot, identities[0].git_tree_id)
                except ExecutableNotFoundError, OSError, RuntimeError:
                    covers_current = False  # Unavailable committed identities cannot establish coverage.
    succeeded = all(item["conclusion"] == "success" for item in results) and record.get("status") in {"passed", "reused"}
    next_action = None if succeeded else "Diagnose the failed hosted results for the current source."
    if not covers_current:
        next_action = "Obtain matching hosted results; dirty repairs require an authorized commit handoff."
    return {
        "observed_head_shas": heads,
        "tested_targets": sorted({item["target"] for item in results}),
        "results": results,
        "limitations": record.get("limitations", []),
        "covered_source_identity": [asdict(tree) for tree in identities],
        "delivered_source_state": list(snapshot.source_state) if snapshot is not None else None,
        "coverage_status": "current-source" if covers_current else "committed-baseline-only" if identities else "unverified",
        "delivered_source_status": ("passed" if succeeded else "failed") if covers_current else "pending",
        "next_action": next_action,
    }
