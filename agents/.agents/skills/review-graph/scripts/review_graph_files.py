"""Descriptor-safe reads and durable, create-only publication for graph files."""

import hashlib
import os
import stat
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if sys.platform != "win32":
    import fcntl

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from typing import IO, Any, BinaryIO


class UnsupportedCoordinatorHostError(OSError):
    """The host lacks the POSIX file guarantees required by the coordinator."""

    def __init__(self) -> None:
        """Name the supported coordinator hosts in CLI diagnostics."""
        super().__init__("the review graph coordinator requires macOS or Linux for POSIX file locks and durable publication")


def require_coordinator_host() -> None:
    """Reject an unsupported coordinator before creating run artifacts."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError


@contextmanager
def locked_file[Stream: IO[Any]](opener: Callable[[], Stream], *, shared: bool = False, distinct_from: os.stat_result | None = None) -> Generator[Stream]:
    """Keep the stream locked through its final flush, then release it and close the descriptor."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    with closing(opener()) as stream:
        if distinct_from is not None and os.path.samestat(os.fstat(stream.fileno()), distinct_from):
            msg = "journal lock must be distinct from the run admission lock"
            raise ValueError(msg)
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        try:
            yield stream
        finally:
            stream.flush()
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def open_regular_file(path: Path, *, requirement: str, wrap_open_error: bool = False, mode: Literal["rb", "a+b"] = "rb") -> BinaryIO:
    """Return an owned binary stream after checking the opened file without following links."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    flags = os.O_RDONLY if mode == "rb" else os.O_CREAT | os.O_RDWR | os.O_APPEND
    try:
        descriptor = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        if wrap_open_error:
            raise ValueError(f"{requirement}: {path}") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{requirement}: {path}")
        return os.fdopen(descriptor, mode)
    except BaseException:
        os.close(descriptor)
        raise


def fsync_directory(path: Path) -> None:
    """Flush directory entry changes to storage and always close the descriptor."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_artifact_tree(directory: Path) -> None:
    """Flush the private generation's files and directories before committing its receipt."""
    for path in directory.iterdir():
        if path.is_dir(follow_symlinks=False):
            sync_artifact_tree(path)
        else:
            with open_regular_file(path, requirement="expected a regular generation artifact") as stream:
                os.fsync(stream.fileno())
    fsync_directory(directory)


@contextmanager
def note_cleanup_failure(error: BaseException, operation: str) -> Generator[None]:
    """Preserve the original failure and allow independent rollback steps to continue."""
    try:
        yield
    except OSError as cleanup:
        error.add_note(f"{operation}: {cleanup}")


@contextmanager
def _publication_lock(parent: Path) -> Generator[None]:
    """Serialize publication and rollback of sibling files under one directory lock."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


def _stream_digest(stream: BinaryIO) -> bytes:
    """Fingerprint an archive without retaining a second copy in memory."""
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.digest()


def _unchanged_publication(saved: Path, identity: os.stat_result, expected: bytes) -> bool:
    """Check the published bytes, including writes through a previously open handle."""
    before = saved.lstat()
    if not os.path.samestat(identity, before) or before.st_size != identity.st_size or before.st_mode != identity.st_mode:
        return False
    with open_regular_file(saved, requirement="expected a regular publication") as stream:
        current = _stream_digest(stream)
        after = os.fstat(stream.fileno())
    return current == expected and os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns and before.st_mtime_ns == after.st_mtime_ns


def _detach(path: Path, parent: Path, failure: BaseException) -> Path:
    """Move the original inode to a private directory without copying its bytes."""
    directory = Path(tempfile.mkdtemp(prefix=".rollback-", dir=parent))
    saved = directory / path.name
    try:
        path.rename(saved)
    except BaseException as error:
        if saved.exists(follow_symlinks=False):
            # The rename took effect. Never retry against a newer occupant.
            if isinstance(error, OSError):
                failure.add_note(f"Move to {saved} completed with an error: {error}")
                return saved
            error.add_note(f"Rollback file retained at {saved}")
        else:
            with note_cleanup_failure(error, f"Could not remove empty directory {directory}"):
                directory.rmdir()
        raise
    return saved


def _undo_link(path: Path, identity: os.stat_result, expected: bytes, error: BaseException, recovery_root: Path | None) -> None:
    """Keep edits in place and retain the inode for writers that still have it open."""
    if not path.exists(follow_symlinks=False):
        return
    if not _unchanged_publication(path, identity, expected):
        error.add_note(f"Preserved changed file during rollback: {path}")
        return
    try:
        saved = _detach(path, recovery_root or path.parent, error)
    except OSError:
        # An external validation directory may be read-only or on another volume.
        if recovery_root is None or recovery_root == path.parent:
            raise
        if not _unchanged_publication(path, identity, expected):
            error.add_note(f"Preserved changed file during rollback: {path}")
            return
        saved = _detach(path, path.parent, error)
    try:
        if not _unchanged_publication(saved, identity, expected):
            os.link(saved, path, follow_symlinks=False)
            error.add_note(f"Preserved changed file during rollback: {path}")
        elif not identity.st_mode & 0o222:
            # Immutable markers are read-only before their public name exists.
            # Remove them so a failed transaction leaves no control state.
            saved.unlink()
            saved.parent.rmdir()
    finally:
        # An editor can save through an open writable file even after our last read.
        if saved.exists(follow_symlinks=False):
            error.add_note(f"Rollback file retained at {saved}")


@contextmanager
def _publish_locked(
    path: Path, content: bytes | Callable[[BinaryIO], None], *, mode: int, before_link: Callable[[], None] | None = None, recovery_root: Path | None = None
) -> Generator[bool]:
    """Keep the new link provisional while the caller holds the parent directory lock."""
    # Streamed log archives can be large. Let the caller verify an existing
    # archive under the same lock without allocating another temporary copy.
    if callable(content) and before_link is None and path.exists(follow_symlinks=False):
        yield False
        return
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    created = False
    publication = None
    try:
        # Only streamed archives need readback to fingerprint the staged bytes.
        with os.fdopen(descriptor, "wb" if isinstance(content, bytes) else "w+b") as stream:
            if isinstance(content, bytes):
                if stream.write(content) != len(content):
                    msg = f"short write publishing immutable artifact: {path}"
                    raise OSError(msg)
                expected = hashlib.sha256(content).digest()
            else:
                content(stream)
                stream.seek(0)
                expected = _stream_digest(stream)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            publication = os.fstat(stream.fileno()), expected
            os.fsync(stream.fileno())
        if before_link is not None:
            before_link()
        try:
            path.hardlink_to(temporary)
            created = True
        except FileExistsError:
            pass
        # Finish the private-name cleanup before the caller commits the link.
        temporary.unlink()
        yield created
    except BaseException as error:
        # A signal can arrive between link(2) succeeding and setting created.
        with note_cleanup_failure(error, f"Could not undo publication of {path}"):
            if publication is not None and (created or temporary.exists()):
                _undo_link(path, *publication, error, recovery_root)
        with note_cleanup_failure(error, f"Could not remove temporary file {temporary}"):
            temporary.unlink(missing_ok=True)
        raise


@contextmanager
def publish_bytes_once(path: Path, content: bytes | Callable[[BinaryIO], None], *, mode: int, before_link: Callable[[], None] | None = None) -> Generator[bool]:
    """Link complete bytes at an absent path and roll back a new link if the caller fails.

    A false result leaves the existing entry untouched for the caller to verify.
    The directory lock covers the caller's verification and sync through commit or rollback.
    An optional precondition runs after the temporary file is synced, immediately before the link.
    """
    with _publication_lock(path.parent), _publish_locked(path, content, mode=mode, before_link=before_link) as created:
        yield created


@contextmanager
def publish_siblings_once(outputs: dict[Path, bytes], *, mode: int, description: str, recovery_root: Path) -> Generator[None]:
    """Preflight the entire set and roll back only this attempt's new files together."""
    if len(parents := {path.parent for path in outputs}) != 1:
        msg = "publication requires sibling outputs in one directory"
        raise ValueError(msg)
    parent = parents.pop()

    def verify(path: Path, content: bytes) -> None:
        with open_regular_file(path, requirement=f"expected a regular {description}") as stream:
            if stream.read(len(content) + 1) != content:
                msg = f"refusing to overwrite non-identical {description}: {path}"
                raise ValueError(msg)

    with _publication_lock(parent), ExitStack() as transaction:
        missing: dict[Path, bytes] = {}
        for path, content in outputs.items():
            if path.exists(follow_symlinks=False):
                verify(path, content)
            else:
                missing[path] = content
        for path, content in missing.items():
            transaction.enter_context(_publish_locked(path, content, mode=mode, recovery_root=recovery_root))
        if missing:
            fsync_directory(parent)
            # An editor can replace an earlier file without taking the publisher lock.
            for path, content in outputs.items():
                verify(path, content)
        yield
