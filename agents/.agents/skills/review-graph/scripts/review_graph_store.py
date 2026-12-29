"""Lease a private RRT review run across separate coordinator invocations."""

import argparse
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from research_repo_tools import review_clean
from research_repo_tools.toolchain_config import home
from review_graph_commit import verify_live_commit
from review_graph_control import read_control_document
from review_graph_files import UnsupportedCoordinatorHostError, directory_lock, fsync_directory, publish_bytes_once, require_coordinator_host
from review_graph_integrity import canonical_json
from review_graph_reuse import CommitHandoffTransition, metadata_transition

_CACHE_NAMES = ("uv-cache", "xdg-cache")


def _private(path: Path) -> list[int]:
    """Bind each private directory to its physical identity without accepting aliases."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or path.resolve(strict=True) != path:
        msg = f"unsafe managed review directory: {path}"
        raise ValueError(msg)
    return [info.st_dev, info.st_ino]


def _publish(path: Path, record: dict[str, Any]) -> None:
    with publish_bytes_once(path, (canonical_json(record) + "\n").encode(), mode=0o400) as created:
        if not created and read_control_document(path) != record:
            msg = f"conflicting managed review identity: {path}"
            raise ValueError(msg)
        fsync_directory(path.parent)


def _identity(proof: Path, repository: Path) -> dict[str, Any]:
    info = repository.stat()
    validation = proof / "validation"
    return {
        "store": _private(proof.parents[1]),
        "run": _private(proof.parent),
        "proof": _private(proof),
        "validation": _private(validation),
        "caches": {name: _private(validation / name) for name in _CACHE_NAMES},
        "checkout": [str(repository), info.st_dev, info.st_ino],
    }


def _verified_handoff(path: Path, proof: Path, repository: Path, original: str, current: str) -> dict[str, Any]:
    """Replay the coordinator's immutable history and independently check the live child commit."""
    if not path.is_relative_to(proof) or path.resolve(strict=True) != path:
        msg = "expected a commit handoff lifecycle inside this proof"
        raise ValueError(msg)
    document = read_control_document(path)
    raw = document["plan"]["commit_handoffs"][-1]
    history = path.parent / "commit-history"
    if any(Path(item["path"]).parent != history for item in raw["commit_handoff"]["preserved_files"]):
        msg = "commit handoff history must belong to this continuation"
        raise ValueError(msg)
    transition = metadata_transition(raw)
    if (
        not isinstance(transition, CommitHandoffTransition)
        or transition.before.repository_root != str(repository)
        or transition.before.head != original
        or transition.after.head != current
        or raw not in document["external_metadata_transitions"]
    ):
        msg = "commit handoff differs from the managed checkout or HEAD"
        raise ValueError(msg)
    verify_live_commit(raw["before"], raw["after"])
    return {"from": original, "to": current, "verified": True}


def _owner_commit(proof: Path, identity: dict[str, Any]) -> str:
    """Verify the checkout and private storage independently of the current HEAD."""
    owner = read_control_document(proof / "owner.json")
    if owner["identity"] != identity:
        msg = "managed review identity changed"
        raise ValueError(msg)
    commit = owner["commit"]
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        msg = "invalid managed review commit"
        raise ValueError(msg)
    return commit


def _binding(proof: Path, repository: Path, handoff: Path | None, identity: dict[str, Any]) -> dict[str, Any]:
    """Retain the starting commit and allow only a proven transition to a direct child."""
    original = _owner_commit(proof, identity)
    current = review_clean._head(repository)  # noqa: SLF001 - match the pinned cleaner's Git boundary.
    saved = proof / "commit-handoff.json"
    if saved.exists(follow_symlinks=False):
        retained = Path(read_control_document(saved)["lifecycle"])
        if handoff is not None and handoff != retained:
            msg = "conflicting managed commit handoff"
            raise ValueError(msg)
        handoff = retained
    if original != current and handoff is None:
        msg = "checkout HEAD changed without a verified commit handoff"
        raise ValueError(msg)
    transition = None
    if handoff is not None:
        transition = _verified_handoff(handoff, proof, repository, original, current)
        _publish(saved, {"lifecycle": str(handoff)})
    return {
        "schema": "research-repo-tools/finished-review/v1",
        "run": proof.parent.name,
        "checkout": str(repository),
        "commit": original,
        "handoff": transition,
    }


def _acquire(proof: Path, repository: Path, *, start: bool, handoff: Path | None) -> Path:
    """Create a fresh receipt inside RRT's exclusive lease for this acquisition only."""
    run = proof.parent
    lease = run / "lease"
    if start:
        commit = review_clean._head(repository)  # noqa: SLF001 - reject an invalid checkout before allocating the run.
        run.mkdir(mode=0o700)
        proof.mkdir(mode=0o700)
        (proof / "validation").mkdir(mode=0o700)
        for name in _CACHE_NAMES:
            (proof / "validation" / name).mkdir(mode=0o700)
        _publish(proof / "owner.json", {"identity": _identity(proof, repository), "commit": commit})
        fsync_directory(run.parent)
    elif (run / "finished.json").exists(follow_symlinks=False):
        msg = "managed review already closed"
        raise ValueError(msg)
    # The store lock serializes acquisitions. An empty private lease in an
    # unfinished run has never issued a receipt, even after a hard stop.
    lease.mkdir(mode=0o700, exist_ok=not start)
    acquired = _private(lease)
    if any(lease.iterdir()):
        raise FileExistsError(f"managed review lease is busy: {lease}")
    receipt = lease / secrets.token_hex(16)
    try:
        if not start:
            _binding(proof, repository, handoff, _identity(proof, repository))
        # Prepare outside the lease so an interrupted write cannot leave a
        # temporary file that looks like an issued receipt on the next resume.
        pending = proof / f"pending-{receipt.name}"
        _publish(pending, {"lease": acquired, "token": receipt.name})
        pending.rename(receipt)
    except BaseException:
        if _private(lease) == acquired and not receipt.exists(follow_symlinks=False):
            lease.rmdir()
        raise
    try:
        fsync_directory(lease)
        fsync_directory(proof)
        fsync_directory(run)
    except OSError as error:
        recovery = shlex.join(["pause", "--lease", str(receipt), "--quiescent", "--repo", str(repository)])
        msg = (
            f"Lease issued but directory sync failed ({error}). Keep this receipt private. "
            f"After resolving the storage error and stopping all users, run the same helper with {recovery}"
        )
        raise OSError(msg) from error
    return receipt


def _open_directory(name: Path | str, parent: int | None = None) -> int:
    """Open a real directory on the coordinator host without following a final link."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    return os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def _empty_cache(directory: int, device: int) -> None:
    """Unlink only entries of the pinned cache, without following links or crossing devices."""
    for name in os.listdir(directory):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = _open_directory(name, directory)
            try:
                if info.st_dev != device or not os.path.samestat(info, os.fstat(child)):
                    msg = "managed cache directory changed or crossed a device boundary"
                    raise ValueError(msg)
                _empty_cache(child, device)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)


def _retire_caches(proof: Path, identity: dict[str, Any]) -> None:
    """Keep both cache roots and the CI log intact across interrupted completion."""
    for name in _CACHE_NAMES:
        directory = _open_directory(proof / "validation" / name)
        try:
            info = os.fstat(directory)
            if [info.st_dev, info.st_ino] != identity["caches"][name] or info.st_dev != identity["proof"][0]:
                msg = "managed cache identity changed"
                raise ValueError(msg)
            _empty_cache(directory, info.st_dev)
            os.fsync(directory)
        finally:
            os.close(directory)


def _release(receipt: Path, repository: Path, *, finish: bool, handoff: Path | None) -> Path:
    """Move the whole acquired lease into proof atomically, leaving an immutable receipt."""
    lease = receipt.parent
    run = lease.parent
    proof = run / "proof"
    marker = run / "finished.json"
    if not finish and marker.exists(follow_symlinks=False):
        msg = "managed review already closed"
        raise ValueError(msg)
    expected = {"lease": _private(lease), "token": receipt.name}
    if not receipt.exists(follow_symlinks=False) or read_control_document(receipt) != expected:
        msg = "stale or substituted managed review lease"
        raise ValueError(msg)
    identity = _identity(proof, repository)
    if finish:
        binding = _binding(proof, repository, handoff, identity)
        _retire_caches(proof, identity)
        _publish(marker, binding)
    elif handoff is None and (proof / "commit-handoff.json").exists(follow_symlinks=False):
        # A returning holder may relinquish the lease even after another
        # commit. Only resume and finish can use the retained handoff.
        _owner_commit(proof, identity)
    else:
        _binding(proof, repository, handoff, identity)
    lease.rename(proof / f"released-{receipt.name}")
    fsync_directory(proof)
    fsync_directory(run)
    return proof


def manage(action: str, repository: Path, handle: Path | None = None, *, handoff: Path | None = None) -> Path:
    """Return the fresh lease receipt on acquisition and the proof path on release."""
    require_coordinator_host()
    store = home() / "review-runs"
    if repository.resolve(strict=True) != repository or store.resolve() != store or store.is_relative_to(repository) or repository.is_relative_to(store):
        msg = "managed review storage requires a canonical checkout and a separate, unaliased RRT home"
        raise ValueError(msg)
    if action == "start" and handle is None and handoff is None:
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(store)
        with directory_lock(store):
            return _acquire(store / secrets.token_hex(16) / "proof", repository, start=True, handoff=None)
    if handle is None or not handle.is_relative_to(store):
        msg = "expected a managed proof or lease under the review-runs root"
        raise ValueError(msg)
    parts = handle.relative_to(store).parts
    if not parts or not re.fullmatch("[0-9a-f]{32}", parts[0]):
        msg = "invalid managed review run"
        raise ValueError(msg)
    _private(store)
    with directory_lock(store):
        _private(store / parts[0])
        if action == "resume" and parts[1:] == ("proof",):
            return _acquire(handle, repository, start=False, handoff=handoff)
        if action in {"pause", "finish"} and len(parts) == 3 and parts[1] == "lease" and re.fullmatch("[0-9a-f]{32}", parts[2]):
            return _release(handle, repository, finish=action == "finish", handoff=handoff)
        msg = "resume requires a managed proof and release requires the acquired lease receipt"
        raise ValueError(msg)


def main() -> int:
    """Print one lease or proof path for shell assignment and fail closed on ambiguous ownership."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "pause", "resume", "finish"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--proof", type=Path, help="saved proof directory for resume")
    parser.add_argument("--lease", type=Path, help="receipt printed by this start or resume")
    parser.add_argument("--handoff", type=Path, help="lifecycle.json returned by resume-after-authorized-commit")
    parser.add_argument("--quiescent", action="store_true", help="confirm workers, writers and evidence readers have stopped")
    args = parser.parse_args()
    if (args.action == "resume") != bool(args.proof):
        parser.error("only resume requires --proof")
    if (args.action in {"pause", "finish"}) != bool(args.lease):
        parser.error("pause and finish require --lease")
    if args.lease and not args.quiescent:
        parser.error("release requires --quiescent")
    try:
        print(manage(args.action, args.repo, args.lease or args.proof, handoff=args.handoff))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())
