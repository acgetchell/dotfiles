"""Descriptor-safe reads and durable, create-only publication for graph files."""

import os
import stat
import sys
import tempfile
from contextlib import closing, contextmanager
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
def publish_bytes_once(path: Path, content: bytes | Callable[[BinaryIO], None], *, mode: int, before_link: Callable[[], None] | None = None) -> Generator[bool]:
    """Link complete bytes at an absent path and roll back a new link if the caller fails.

    A false result leaves the existing entry untouched for the caller to verify.
    The directory lock covers the caller's verification and sync through commit or rollback.
    An optional precondition runs after the temporary file is synced, immediately before the link.
    """
    if sys.platform == "win32":
        raise UnsupportedCoordinatorHostError
    # The directory inode stays stable across link creation, identical replay, and rollback.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        # Streamed log archives can be large. Let the caller verify an existing
        # archive under the same lock without allocating another temporary copy.
        if callable(content) and before_link is None and path.exists(follow_symlinks=False):
            yield False
            return
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        created = False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                if isinstance(content, bytes):
                    if stream.write(content) != len(content):
                        msg = f"short write publishing immutable artifact: {path}"
                        raise OSError(msg)
                else:
                    content(stream)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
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
                if created or (temporary.exists() and path.exists() and not path.is_symlink() and temporary.samefile(path)):
                    path.unlink(missing_ok=True)
            with note_cleanup_failure(error, f"Could not remove temporary file {temporary}"):
                temporary.unlink(missing_ok=True)
            raise
    finally:
        os.close(directory)
