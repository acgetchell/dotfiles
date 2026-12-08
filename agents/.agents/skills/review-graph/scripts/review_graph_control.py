"""Issue immutable run control identities and share terminal authority across journals."""

import fcntl
import json
import os
import stat
import tempfile
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from review_graph_files import fsync_directory, open_regular_file, publish_bytes_once
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_lifecycle import ControlReference, RunControlBinding
from review_graph_results import parse_json_object

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import BinaryIO


_PREPARING_GENERATION: ContextVar[RunControlBinding | None] = ContextVar("preparing_review_generation", default=None)


@contextmanager
def preparing_generation(binding: RunControlBinding) -> Generator[None]:
    """Materialize a child under its parent's admission lock before committing its marker."""
    verify_run_control(binding, pending_generation=True)
    token = _PREPARING_GENERATION.set(binding)
    try:
        yield
    finally:
        _PREPARING_GENERATION.reset(token)


@contextmanager
def open_control_file(path: Path) -> Generator[BinaryIO]:
    """Open a canonical regular path, including its ancestor boundary."""
    if not path.is_absolute() or path.resolve() != path:
        msg = f"run control path must not traverse symlinks: {path}"
        raise ValueError(msg)
    with open_regular_file(path, requirement="run control path must be a regular file") as stream:
        yield stream


def read_control_file(path: Path) -> bytes:
    """Read the complete contents of a canonical regular path."""
    with open_control_file(path) as stream:
        return stream.read()


def read_control_document(path: Path) -> dict[str, Any]:
    """Parse strict JSON from a canonical regular control file."""
    return parse_json_object(read_control_file(path))


def _write_control_file(path: Path, document: dict[str, Any]) -> ControlReference:
    """Publish canonical JSON at the control path and return its digest-bound reference.

    Reuse an identical existing file. Raise ValueError if the path holds different content.
    """
    content = (canonical_json(document) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with publish_bytes_once(path, content, mode=0o444) as created:
        if not created and read_control_file(path) != content:
            msg = f"refusing to overwrite non-identical run control identity: {path}"
            raise ValueError(msg)
        fsync_directory(path.parent)
    return ControlReference(str(path), digest_bytes(content))


def _reference_document(reference: ControlReference) -> dict[str, Any]:
    """Read the referenced control object and verify its digest and schema version."""
    content = read_control_file(Path(reference.path))
    if digest_bytes(content) != reference.digest:
        msg = "run control artifact differs from its immutable reference"
        raise ValueError(msg)
    document = parse_json_object(content)
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        msg = "run control artifact requires a versioned object"
        raise ValueError(msg)
    return document


def issue_run_control(origin: dict[str, Any], *, repository: Path, root: Path | None = None) -> RunControlBinding:
    """Initialize authority before a new plan is copied; replay a supplied root identically."""
    root = root.absolute() if root is not None else Path(tempfile.mkdtemp(prefix="review-graph-control-")).resolve()
    if root.resolve() != root:
        msg = "run control root must not traverse symlinks"
        raise ValueError(msg)
    repository = repository.resolve()
    if not repository.is_dir() or root.is_relative_to(repository) or repository.is_relative_to(root):
        msg = "run control initialization requires a real repository and an external control store"
        raise ValueError(msg)
    identity = _write_control_file(root / "identity.json", {"schema_version": 1, "origin_digest": digest_json(origin), "repository_root": str(repository)})
    generation = _write_control_file(
        root / "generation-000.json",
        {
            "schema_version": 1,
            "identity": asdict(identity),
            "ordinal": 0,
            "parent": None,
            "policy": {key: value for key, value in origin["review_lifecycle"].items() if key != "run_control"},
        },
    )
    return RunControlBinding(identity, generation)


def require_run_control(binding: RunControlBinding | None) -> RunControlBinding:
    """Keep historical unbound transport readable without granting admission."""
    if binding is None:
        msg = "unbound review lifecycle cannot execute; initialize a current-format plan"
        raise ValueError(msg)
    return binding


def run_control_repository(binding: RunControlBinding) -> Path:
    """Read the canonical reviewed checkout from its immutable run identity."""
    recorded_repository = _reference_document(binding.identity).get("repository_root")
    if (
        not isinstance(recorded_repository, str)
        or not Path(recorded_repository).is_absolute()
        or Path(recorded_repository).resolve() != Path(recorded_repository)
    ):
        msg = "run control identity requires its initialized repository_root"
        raise ValueError(msg)
    return Path(recorded_repository)


def verify_run_control(
    binding: RunControlBinding | None, *, repository: Path | None = None, policy: dict[str, Any] | None = None, pending_generation: bool = False
) -> dict[str, Any]:
    """Verify shared authority without creating it for historical transport."""
    binding = require_run_control(binding)
    recorded_repository = run_control_repository(binding)
    generation = _reference_document(binding.generation)
    root = Path(binding.identity.path).parent
    if (
        Path(binding.identity.path).name != "identity.json"
        or Path(binding.generation.path).parent != root
        or generation.get("identity") != asdict(binding.identity)
    ):
        msg = "run control generation differs from its shared identity"
        raise ValueError(msg)
    if type(generation.get("ordinal")) is not int or generation["ordinal"] < 0:
        msg = "run control generation requires a nonnegative ordinal"
        raise ValueError(msg)
    if "parent" not in generation or (generation["parent"] is None) != (generation["ordinal"] == 0):
        msg = "run control generation requires a parent exactly when its ordinal is positive"
        raise ValueError(msg)
    parent = ControlReference.from_document(generation["parent"]) if generation["parent"] is not None else None
    if parent is not None and not pending_generation and binding != _PREPARING_GENERATION.get():
        prior = _reference_document(parent)
        marker = Path(parent.path).with_suffix(".extension.json")
        transition = read_control_document(marker)
        if (
            prior.get("identity") != asdict(binding.identity)
            or type(prior.get("ordinal")) is not int
            or prior["ordinal"] != generation["ordinal"] - 1
            or transition.get("next_generation") != asdict(binding.generation)
        ):
            msg = "run control generation lacks its committed parent extension"
            raise ValueError(msg)
    if policy is not None:
        policy = json.loads(canonical_json(policy))
        authority = generation.get("policy")
        if (
            not isinstance(authority, dict)
            or any(policy.get(key) != authority.get(key) for key in ("repair_budget", "budget_extensions"))
            or policy.get("repairs_completed", -1) < authority.get("repairs_completed", 0)
            or policy.get("comprehensive_restarts", [])[: len(authority.get("comprehensive_restarts", []))] != authority.get("comprehensive_restarts", [])
        ):
            msg = "review lifecycle differs from its authoritative control generation counters or history"
            raise ValueError(msg)
    if repository is not None and recorded_repository != repository.resolve():
        msg = "run control identity repository_root differs from the signed repository"
        raise ValueError(msg)
    if root.is_relative_to(recorded_repository) or recorded_repository.is_relative_to(root):
        msg = "run control store must be outside the reviewed repository"
        raise ValueError(msg)
    return generation


def control_marker_paths(binding: RunControlBinding) -> tuple[Path, Path]:
    """Resolve run-wide user stopping before generation-specific budget exhaustion."""
    return Path(binding.identity.path).with_name("user-stop.json"), Path(binding.generation.path).with_suffix(".stop.json")


def extend_run_control(
    binding: RunControlBinding, policy: dict[str, Any], *, parent_result: str | None, verification_request: str | None = None
) -> RunControlBinding:
    """Issue an explicitly extended generation while retaining root stop authority."""
    original = verify_run_control(binding)
    generation = {
        "schema_version": 1,
        "identity": asdict(binding.identity),
        "ordinal": original["ordinal"] + 1,
        "parent": asdict(binding.generation),
        "parent_result": parent_result,
        **({"verification_request": verification_request} if verification_request is not None else {}),
        "policy": {key: value for key, value in policy.items() if key != "run_control"},
    }
    name = "generation-" + digest_json(generation)[7:23] + ".json"
    reference = _write_control_file(Path(binding.identity.path).with_name(name), generation)
    return RunControlBinding(binding.identity, reference)


def journal_lock_path(journal: Path) -> Path:
    """Derive the sibling lock from the resolved journal path."""
    canonical = journal.resolve()
    return canonical.with_name(canonical.name + ".lock")


@contextmanager
def run_control_lock(binding: RunControlBinding | None, *, journal: Path | None = None) -> Generator[None]:
    """Order admission across the run and optionally freeze one journal while changing control."""
    verify_run_control(binding)
    binding = require_run_control(binding)
    admission = Path(binding.identity.path).with_name("admission.lock")
    with _exclusive_regular_lock(admission) as admission_stat:
        journal_lock = _exclusive_regular_lock(journal_lock_path(journal), distinct_from=admission_stat) if journal is not None else nullcontext()
        with journal_lock:
            yield


@contextmanager
def _exclusive_regular_lock(path: Path, *, distinct_from: os.stat_result | None = None) -> Generator[os.stat_result]:
    """Lock at a stable file identity without following symlinks or blocking on special files."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    lock_stat = os.fstat(descriptor)
    if not stat.S_ISREG(lock_stat.st_mode):
        os.close(descriptor)
        msg = "run control admission lock must be a regular non-symlink file"
        raise ValueError(msg)
    with os.fdopen(descriptor, "a+b") as stream:
        if distinct_from is not None and os.path.samestat(lock_stat, distinct_from):
            msg = "journal lock must be distinct from the run admission lock"
            raise ValueError(msg)
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield lock_stat
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
