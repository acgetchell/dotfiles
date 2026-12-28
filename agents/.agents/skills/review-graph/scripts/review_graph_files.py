"""Descriptor-safe reads and durable, create-only publication for graph files."""

import hashlib
import io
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
    from collections.abc import Callable, Generator, Iterable
    from typing import IO, Any, BinaryIO


type Publications = list[tuple[Path, os.stat_result, bytes]]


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
        # A text ledger writes through the descriptor. Binary admission locks
        # only coordinate access and must retain their distinct-file diagnostics.
        if isinstance(stream, io.TextIOBase) and stream.writable():
            destination = os.fstat(stream.fileno())
            if not stat.S_ISREG(destination.st_mode) or destination.st_nlink != 1:
                msg = "writable lock requires a regular file with a single link"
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
def directory_lock(path: Path, *, probe: bool = False) -> Generator[None]:
    """Hold a directory inode across rename, or probe without waiting under the parent lock."""
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB if probe else fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


@contextmanager
def _publication_lock(parent: Path) -> Generator[None]:
    """Serialize publication and rollback of sibling files under one directory lock."""
    with directory_lock(parent):
        yield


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
) -> Generator[tuple[os.stat_result, bytes] | None]:
    """Keep the new link provisional while the caller holds the parent directory lock."""
    # Streamed log archives can be large. Let the caller verify an existing
    # archive under the same lock without allocating another temporary copy.
    if callable(content) and before_link is None and path.exists(follow_symlinks=False):
        yield None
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
        yield publication if created else None
    except BaseException as error:
        # A signal can arrive between link(2) succeeding and setting created.
        with note_cleanup_failure(error, f"Could not undo publication of {path}"):
            if publication is not None and (created or temporary.exists()):
                _undo_link(path, *publication, error, recovery_root)
        with note_cleanup_failure(error, f"Could not remove temporary file {temporary}"):
            temporary.unlink(missing_ok=True)
        raise


@contextmanager
def publish_bytes_once(
    path: Path, content: bytes | Callable[[BinaryIO], None], *, mode: int, before_link: Callable[[], None] | None = None, tracked: Publications | None = None
) -> Generator[bool]:
    """Link complete bytes at an absent path and roll back a new link if the caller fails.

    A false result leaves the existing entry untouched for the caller to verify.
    The directory lock covers the caller's verification and sync through commit or rollback.
    An optional precondition runs after the temporary file is synced, immediately before the link.
    """
    with _publication_lock(path.parent), _publish_locked(path, content, mode=mode, before_link=before_link) as publication:
        if publication is not None and tracked is not None:
            tracked.append((path, *publication))
        yield publication is not None


def rollback_store(store: Path, original: os.stat_result, files: Publications, error: BaseException) -> None:
    """Detach the failed store only if its original tree is still intact."""
    with _publication_lock(store.parent):
        rollback_locked_store(store, original, files, error)


def _remove_store_member(path: Path, identity: os.stat_result, expected: bytes, error: BaseException, recovery: Path) -> bool:
    """Remove a provisional member only after isolating it from writers holding the store directory open."""
    detached = _detach(path, recovery, error)
    if not _unchanged_publication(detached, identity, expected):
        error.add_note(f"Changed store member retained at {detached}")
        return False
    detached.unlink()
    detached.parent.rmdir()
    return True


def rollback_locked_store(store: Path, original: os.stat_result, files: Publications, error: BaseException) -> None:
    """Undo a provisional directory rename while the transaction holds the store parent lock."""
    members = {path.relative_to(store): (identity, digest) for path, identity, digest in files}
    directories = {parent for path in members for parent in path.parents if parent != Path()}

    def unchanged(root: Path) -> bool:
        return (
            stat.S_ISDIR(original.st_mode)
            and os.path.samestat(original, root.lstat())
            and {path.relative_to(root) for path in root.rglob("*")} == members.keys() | directories
            and all(_unchanged_publication(root / name, *binding) for name, binding in members.items())
        )

    if not unchanged(store):
        error.add_note(f"Preserved changed store during rollback: {store}")
        return
    saved = _detach(store, store.parent, error)
    try:
        if not unchanged(saved):
            if not store.exists(follow_symlinks=False):
                saved.rename(store)
            error.add_note(f"Preserved changed store during rollback: {store}")
            return
        # A writer can still replace a name through an open store descriptor.
        # Detach each member into a private sibling before its final check and removal.
        for name, binding in members.items():
            if not _remove_store_member(saved / name, *binding, error, saved.parent):
                return
        for folder in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            (saved / folder).rmdir()
        saved.rmdir()
        saved.parent.rmdir()
    finally:
        if saved.exists(follow_symlinks=False):
            error.add_note(f"Control store retained at {saved}")


def rollback_publications(tracked: Publications, error: BaseException) -> None:
    """Undo only the links still owned by this attempt, retaining the original failure."""
    for path, identity, expected in reversed(tracked):
        with note_cleanup_failure(error, f"Could not undo publication of {path}"), _publication_lock(path.parent):
            _undo_link(path, identity, expected, error, None)
            fsync_directory(path.parent)


@contextmanager
def publish_siblings_once(outputs: dict[Path, bytes], *, mode: int, description: str, recovery_root: Path) -> Generator[None]:
    """Preflight the entire set and roll back only this attempt's new files together."""
    if len({path.parent for path in outputs}) != 1:
        msg = "publication requires sibling outputs in one directory"
        raise ValueError(msg)
    with publish_files_once(outputs, mode=mode, description=description, recovery_root=recovery_root):
        yield


def _publication_directories(parents: Iterable[Path]) -> dict[tuple[int, int], Path]:
    """Identify aliases before acquiring locks in filesystem order."""
    directories = {}
    for parent in parents:
        info = parent.stat()
        directories[info.st_dev, info.st_ino] = parent
    return directories


def _verify_published_file(path: Path, content: bytes, description: str) -> None:
    """Check the public bytes without following a replaced symlink."""
    with open_regular_file(path, requirement=f"expected a regular {description}") as stream:
        if stream.read(len(content) + 1) != content:
            msg = f"refusing to overwrite non-identical {description}: {path}"
            raise ValueError(msg)


@contextmanager
def publish_files_once(
    outputs: dict[Path, bytes], *, mode: int, description: str, recovery_root: Path | None = None, lock_parents: tuple[Path, ...] = ()
) -> Generator[Publications]:
    """Lock each directory once in stable order and yield only this attempt's new links."""
    directories = _publication_directories(path.parent for path in outputs)
    locks = directories | _publication_directories(lock_parents)

    with ExitStack() as transaction:
        for key in sorted(locks):
            transaction.enter_context(_publication_lock(locks[key]))
        missing: dict[Path, bytes] = {}
        for path, content in outputs.items():
            if path.exists(follow_symlinks=False):
                _verify_published_file(path, content, description)
            else:
                missing[path] = content
        created: Publications = []
        for path, content in missing.items():
            publication = transaction.enter_context(_publish_locked(path, content, mode=mode, recovery_root=recovery_root))
            if publication is not None:
                created.append((path, *publication))
        if missing:
            for parent in directories.values():
                fsync_directory(parent)
            # An editor can replace an earlier file without taking the publisher lock.
            for path, content in outputs.items():
                _verify_published_file(path, content, description)
        yield created
