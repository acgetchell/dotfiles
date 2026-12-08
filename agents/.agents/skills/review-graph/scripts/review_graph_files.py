"""Descriptor-safe reads and durable, create-only publication for graph files."""

import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import BinaryIO


def open_regular_file(path: Path, *, requirement: str, wrap_open_error: bool = False) -> BinaryIO:
    """Return an owned binary stream after checking the opened file without following links."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as error:
        if wrap_open_error:
            raise ValueError(f"{requirement}: {path}") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{requirement}: {path}")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def fsync_directory(path: Path) -> None:
    """Flush directory entry changes to storage and always close the descriptor."""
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
def publish_bytes_once(path: Path, content: bytes, *, mode: int) -> Generator[bool]:
    """Link complete bytes at an absent path and roll back a new link if the caller fails.

    A false result leaves the existing entry untouched for the caller to verify.
    The caller syncs the directory according to its replay contract.
    """
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    created = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        try:
            path.hardlink_to(temporary)
            created = True
        except FileExistsError:
            pass
        # Finish the private-name cleanup before the caller commits the link.
        temporary.unlink()
        yield created
    except BaseException:
        # A signal can arrive between link(2) succeeding and setting created.
        if created or (temporary.exists() and path.exists() and not path.is_symlink() and temporary.samefile(path)):
            path.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        raise
