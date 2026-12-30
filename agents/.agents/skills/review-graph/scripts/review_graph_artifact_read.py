"""Inspect captured files, removed comparison blobs and locked Cargo manifests."""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zlib
from contextlib import redirect_stdout, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeIs, cast, get_args, override

from research_repo_tools import notebook_inspect, notebooks
from research_repo_tools.archives import ArchiveLimits
from research_repo_tools.evidence import sha256
from research_repo_tools.process import format_exception_diagnostics
from research_repo_tools.release_tags import validate_semver
from review_graph_control import open_control_file, read_control_file
from review_graph_discovery import reader_state
from review_graph_git_objects import GitPathIdentity, git_object_id
from review_graph_handoffs import literal_command_words
from review_graph_integrity import GIT_OBJECT_ID_RE, SHA256_DIGEST_RE, digest_bytes, digest_json
from review_graph_results import parse_json_object
from review_graph_session import runtime_command, verify_current_snapshot
from review_graph_zip import zip_inventory

if TYPE_CHECKING:
    from bz2 import BZ2Decompressor
    from collections.abc import Callable, Iterator, Mapping
    from lzma import LZMADecompressor
    from typing import IO, ClassVar

    from review_graph_reuse import ReviewSourceSnapshot, StagedIndexSnapshot

ArtifactOperation = Literal["archive-list", "removed-blob", "cargo-manifest", "inventory", "notebook-inspect"]
OPERATIONS = get_args(ArtifactOperation)
INVENTORY_BYTES = 32 * 1024 * 1024
ARCHIVE_LIMITS = ArchiveLimits()
REMOVED_DISPLAY_BYTES = 64 * 1024
XZ_SIGNATURE = b"\xfd7zXZ\0"

_codec_errors: list[type[Exception]] = []
_strict_decoders: dict[type, Callable[[], BZ2Decompressor | LZMADecompressor]] = {}
with suppress(ImportError):
    import bz2

    _strict_decoders[bz2.BZ2File] = bz2.BZ2Decompressor
with suppress(ImportError):
    from compression import zstd

    _codec_errors.append(zstd.ZstdError)
try:
    import lzma
except ImportError:
    lzma = None
else:
    _codec_errors.append(lzma.LZMAError)

    def _bounded_lzma_decoder(decoder: type[LZMADecompressor] = lzma.LZMADecompressor) -> LZMADecompressor:
        """Give liblzma the same memory budget used for expanded archive content."""
        return decoder(memlimit=ARCHIVE_LIMITS.content_bytes)

    _strict_decoders[lzma.LZMAFile] = _bounded_lzma_decoder

_ARTIFACT_ERRORS = (
    ValueError,
    OSError,
    RuntimeError,
    KeyError,
    IndexError,
    TypeError,
    EOFError,
    zlib.error,
    *_codec_errors,
    tarfile.TarError,
    subprocess.SubprocessError,
)


class _ExpandedTarInput:
    """Bound TAR reads and seeks in the decoder's uncompressed coordinates."""

    def __init__(self, source: IO[bytes]) -> None:
        self.source = source

    def read(self, size: int = -1) -> bytes:
        """Read within the remaining expanded-byte budget and reject oversized input."""
        remaining = ARCHIVE_LIMITS.content_bytes - self.tell()
        amount = remaining + 1 if size < 0 else min(size, remaining + 1)
        data = self.source.read(amount)
        if len(data) > remaining:
            msg = f"TAR exceeds the expanded byte limit of {ARCHIVE_LIMITS.content_bytes}"
            raise ValueError(msg)
        return data

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """Seek from the start or current position within the expanded-byte budget."""
        if whence == os.SEEK_CUR:
            offset += self.tell()
        elif whence != os.SEEK_SET:
            msg = "TAR inspection requires absolute or relative seeks"
            raise ValueError(msg)
        if not 0 <= offset <= ARCHIVE_LIMITS.content_bytes:
            msg = f"TAR seek exceeds the expanded byte limit of {ARCHIVE_LIMITS.content_bytes}"
            raise ValueError(msg)
        return self.source.seek(offset)

    def tell(self) -> int:
        return self.source.tell()

    def close(self) -> None:
        self.source.close()


class _InspectionTarFile(tarfile.TarFile):
    """Install the expansion bound before tarfile parses its first member."""

    # LZMAFile cannot limit decoder memory. Probe XZ and legacy LZMA separately.
    OPEN_METH: ClassVar[Mapping[str, str]] = {codec: method for codec, method in tarfile.TarFile.OPEN_METH.items() if codec != "xz"}

    def __init__(self, name: str | None, mode: Literal["r"], fileobj: IO[bytes], **kwargs: Any) -> None:
        self.strict_decoder = _strict_decoders.get(type(fileobj))
        super().__init__(name, mode, cast("IO[bytes]", _ExpandedTarInput(fileobj)), stream=True, **kwargs)


def _after_xz_padding(source: IO[bytes], pending: bytes) -> bytes:
    """Consume the optional groups of four zero bytes between or after XZ streams."""
    padding = 0
    while pending.startswith(b"\0"):
        following = pending.lstrip(b"\0")
        padding += len(pending) - len(following)
        pending = following or source.read(64 * 1024)
    if padding % 4:
        msg = "invalid XZ stream padding"
        raise ValueError(msg)
    return pending


def _expand_streams(source: IO[bytes], target: IO[bytes], factory: Callable[[], BZ2Decompressor | LZMADecompressor]) -> None:
    """Verify every BZ2 or LZMA stream, including the stored suffix that file readers can ignore."""
    source.seek(0)
    pending = source.read(64 * 1024)
    xz = pending.startswith(XZ_SIGNATURE)
    while pending:
        decoder = factory()
        while not decoder.eof:
            if decoder.needs_input and not pending:
                pending = source.read(64 * 1024)
                if not pending:
                    msg = "incomplete compressed TAR stream"
                    raise ValueError(msg)
            remaining = ARCHIVE_LIMITS.content_bytes - target.tell()
            data = decoder.decompress(pending, max_length=min(remaining + 1, 64 * 1024))
            if len(data) > remaining:
                msg = f"TAR exceeds the expanded byte limit of {ARCHIVE_LIMITS.content_bytes}"
                raise ValueError(msg)
            target.write(data)
            pending = b""
        pending = decoder.unused_data or source.read(64 * 1024)
        if xz:
            pending = _after_xz_padding(source, pending)


def _list_verified_archive(stored: IO[bytes]) -> list[str]:
    """List ZIP or TAR members after accounting for every compressed stream."""
    signature = stored.read(len(XZ_SIGNATURE))
    stored.seek(0)
    if signature.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return zip_inventory(stored, ARCHIVE_LIMITS)
    if signature == XZ_SIGNATURE and lzma is not None:
        # XZ padding can occur between streams even inside the first TAR header.
        factory = _strict_decoders[lzma.LZMAFile]
    else:
        try:
            normal = _InspectionTarFile.open(fileobj=stored, mode="r:*")
        except tarfile.ReadError:
            if lzma is None:
                raise
            # Legacy LZMA-Alone has no fixed signature. Try the bounded decoder last.
            factory = _strict_decoders[lzma.LZMAFile]
        else:
            with normal as archive:
                if archive.strict_decoder is None:
                    return [member.name for member in _archive_members(archive)]
                factory = archive.strict_decoder
    with tempfile.TemporaryFile() as expanded:
        _expand_streams(stored, expanded, factory)
        expanded.seek(0)
        with _InspectionTarFile.open(fileobj=expanded, mode="r:") as archive:
            return [member.name for member in _archive_members(archive)]


def _archive_members(archive: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    """Require iteration to finish at a zero block or physical end of file."""
    previous_offset = -1
    content_size = 0
    for number, member in enumerate(archive, start=1):
        if member.size < 0 or member.offset <= previous_offset:
            msg = "invalid TAR member size or header offset"
            raise tarfile.ReadError(msg)
        previous_offset = member.offset
        content_size += member.size
        if number > ARCHIVE_LIMITS.members:
            msg = f"TAR exceeds the member count limit of {ARCHIVE_LIMITS.members}"
            raise ValueError(msg)
        if content_size > ARCHIVE_LIMITS.content_bytes:
            msg = f"TAR members exceed the expanded byte limit of {ARCHIVE_LIMITS.content_bytes}"
            raise ValueError(msg)
        yield member
    # tarfile can silently stop at a damaged header after the first member.
    archive.fileobj.seek(archive.offset)
    if archive.fileobj.read(tarfile.BLOCKSIZE) not in (b"", bytes(tarfile.BLOCKSIZE)):
        msg = "invalid TAR header after the last readable member"
        raise tarfile.ReadError(msg)
    # A compressed trailer can follow many blocks of TAR padding.
    while chunk := archive.fileobj.read(64 * 1024):
        if chunk.strip(b"\0"):
            msg = "unexpected nonzero data after the TAR end marker"
            raise tarfile.ReadError(msg)


def _is_operation(value: str) -> TypeIs[ArtifactOperation]:
    """Narrow saved and command-line operation names to the same set."""
    return value in OPERATIONS


@dataclass(frozen=True)
class ArtifactRead:
    """Compiler-derived identity of one inspection and its captured source dependency."""

    operation: ArtifactOperation
    path: str
    identity: str
    comparison: str | None = None

    @classmethod
    def parse(cls, value: object) -> ArtifactRead:
        """Decode a saved proof and verify that its fields match its operation."""
        msg = "invalid artifact read proof"
        match value:
            case {"operation": str() as operation, "path": str() as path, "identity": str() as identity} if (
                set(value) <= {"operation", "path", "identity", "comparison", *({"offset", "length"} if operation == "removed-blob" else set())}
                and _is_operation(operation)
                and all(part not in {"", ".", ".."} for part in path.split("/"))
                and "\x00" not in path
            ):
                entry = GitPathIdentity.parse(identity)
                comparison = value.get("comparison")
            case _:
                raise ValueError(msg)
        if entry.mode not in {"100644", "100755"}:
            raise ValueError(msg)
        match operation, comparison:
            case "removed-blob", str(blob) if re.fullmatch(rf"[0-9a-f]{{{len(entry.object_id)}}}", blob):
                if "offset" in value or "length" in value:
                    return RemovedBlobRead.from_range(path, identity, blob, value.get("offset"), value.get("length"))
                return cls(operation, path, identity, blob)
            case "notebook-inspect", str(digest) if path.endswith(".ipynb") and SHA256_DIGEST_RE.fullmatch(digest):
                return cls(operation, path, identity, digest)
            case (("archive-list" | "inventory"), None):
                return cls(operation, path, identity)
            case "cargo-manifest", None if path == "Cargo.lock":
                return cls(operation, path, identity)
            case _:
                raise ValueError(msg)

    def verify_source(self, snapshot: ReviewSourceSnapshot) -> None:
        """Check the captured path and comparison again before transferring evidence."""
        identity = _source_identity(snapshot, self.operation, self.path, live_index=False)
        if self.operation == "removed-blob":
            try:
                unchanged = identity == "absent" and _comparison_blob(snapshot, self.path) == (self.comparison, GitPathIdentity.parse(self.identity))
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                msg = f"could not verify removed file {self.path}: {error}"
                raise ValueError(msg) from error
            if not unchanged:
                msg = "removed file or its comparison changed"
                raise ValueError(msg)
        elif self.operation == "notebook-inspect" and self.comparison != _notebook_tool():
            msg = "notebook inspection tool changed"
            raise ValueError(msg)
        elif identity != self.identity:
            msg = "artifact read differs from captured source"
            raise ValueError(msg)


@dataclass(frozen=True, kw_only=True)
class RemovedBlobRead(ArtifactRead):
    """A bounded slice of the verified comparison object, in bytes."""

    offset: int
    length: int

    @classmethod
    def from_range(cls, path: str, identity: str, comparison: str, offset: object, length: object) -> RemovedBlobRead:
        """Reject incomplete, negative and oversized ranges in saved proofs."""
        if type(offset) is not int or type(length) is not int or offset < 0 or not 0 <= length <= REMOVED_DISPLAY_BYTES:
            msg = "invalid artifact read proof range"
            raise ValueError(msg)
        return cls("removed-blob", path, identity, comparison, offset=offset, length=length)

    @override
    def verify_source(self, snapshot: ReviewSourceSnapshot) -> None:
        """Check the range against the immutable object's size on transfer."""
        super().verify_source(snapshot)
        try:
            size = int(_git_bytes(Path(snapshot.repository_root), "cat-file", "-s", GitPathIdentity.parse(self.identity).object_id))
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            msg = f"could not verify removed file range: {error}"
            raise ValueError(msg) from error
        if self.length != _range_length(size, self.offset):
            msg = "removed file range differs from captured object"
            raise ValueError(msg)


def _git_bytes(root: Path, *args: str) -> bytes:
    """Inspect literal metadata or immutable objects without replacement refs."""
    from capture_scope import _run_git  # noqa: PLC0415 - capture and evidence modules initialize each other.

    git = shutil.which("git")
    if git is None:
        msg = "artifact inspection requires Git"
        raise ValueError(msg)
    return _run_git(git, root, args)


def _source_identity(snapshot: ReviewSourceSnapshot, operation: str, path: str, *, live_index: bool = True) -> str:
    """Resolve the selected side of the capture, including an absent index entry."""
    if operation not in OPERATIONS:
        msg = "unsupported artifact operation"
        raise ValueError(msg)
    paths = dict(snapshot.repository_path_fingerprints)
    if path not in paths or (operation != "cargo-manifest" and path not in snapshot.captured_scope_paths):
        msg = "artifact read requires a captured path in scope"
        raise ValueError(msg)
    from review_graph_reuse import StagedIndexSnapshot  # noqa: PLC0415 - staged snapshots carry artifact reads.

    if isinstance(snapshot, StagedIndexSnapshot):
        return staged_path_identity(snapshot, path, live_index=live_index)
    if path in snapshot.repository_symlink_paths:
        msg = "artifact read requires a captured path without symlink traversal"
        raise ValueError(msg)
    return paths[path]


def staged_path_identity(snapshot: StagedIndexSnapshot, path: str, *, live_index: bool) -> str:
    """Replay the retained index or verify the live index for a new read."""
    if live_index:
        try:
            index = _git_bytes(Path(snapshot.repository_root), "ls-files", "--stage", "-z")
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            msg = f"could not verify staged index for {path}: {error}"
            raise ValueError(msg) from error
        if sha256(index) != snapshot.index_fingerprint:
            msg = "index no longer matches the staged capture"
            raise ValueError(msg)
    else:
        index = snapshot.retained_index
    for record in index.split(b"\0"):
        metadata, _, filename = record.partition(b"\t")
        if filename == os.fsencode(path):
            mode, oid, stage = metadata.decode("ascii").split()
            if stage != "0":
                msg = "artifact read requires a resolved index entry"
                raise ValueError(msg)
            return GitPathIdentity("sha1" if len(oid) == 40 else "sha256", mode, oid).serialize()
    return "absent"


def staged_inspection_bytes(snapshot: StagedIndexSnapshot, path: str) -> bytes | None:
    """Load only regular files from the verified stage-zero index, never the worktree."""
    identity = staged_path_identity(snapshot, path, live_index=False)
    if identity == "absent":
        return None
    entry = GitPathIdentity.parse(identity)
    if entry.mode not in {"100644", "100755"}:
        return None
    data = _git_bytes(Path(snapshot.repository_root), "cat-file", "blob", entry.object_id)
    if git_object_id("blob", data, entry.algorithm) != entry.object_id:
        msg = "staged source differs from the captured blob"
        raise ValueError(msg)
    return data


def _check_archive_size(size: int) -> None:
    """Reject an archive whose stored size exceeds the input byte budget."""
    if size > ARCHIVE_LIMITS.archive_bytes:
        msg = f"archive exceeds the stored byte limit of {ARCHIVE_LIMITS.archive_bytes}"
        raise ValueError(msg)


def _regular_artifact(
    snapshot: ReviewSourceSnapshot, operation: ArtifactOperation, path: str, *, live_index: bool = True
) -> tuple[ArtifactRead, GitPathIdentity]:
    """Require a captured regular Git blob before choosing how to read it."""
    proof = ArtifactRead(operation, path, _source_identity(snapshot, operation, path, live_index=live_index))
    entry = GitPathIdentity.parse(proof.identity)
    if entry.mode not in {"100644", "100755"}:
        msg = "artifact read requires a captured regular file"
        raise ValueError(msg)
    return proof, entry


def _captured_bytes(snapshot: ReviewSourceSnapshot, operation: ArtifactOperation, path: str, *, live_index: bool = True) -> tuple[ArtifactRead, bytes]:
    """Check the same bytes used by the reader against the captured Git object."""
    proof, entry = _regular_artifact(snapshot, operation, path, live_index=live_index)
    root = Path(snapshot.repository_root)
    limit = None if operation == "cargo-manifest" else INVENTORY_BYTES
    if snapshot.capture_mode == "staged":
        if limit and int(_git_bytes(root, "cat-file", "-s", entry.object_id)) > limit:
            msg = "inventory input exceeds byte limit"
            raise ValueError(msg)
        data = _git_bytes(root, "cat-file", "blob", entry.object_id)
    else:
        with open_control_file(root / path) as source:
            data = source.read(limit + 1 if limit else -1)
        if limit and len(data) > limit:
            msg = "inventory input exceeds byte limit"
            raise ValueError(msg)
    if git_object_id("blob", data, entry.algorithm) != entry.object_id:
        msg = "artifact bytes differ from captured regular file"
        raise ValueError(msg)
    return proof, data


def _write_git_blob(root: Path, entry: GitPathIdentity, spool: IO[bytes]) -> None:
    """Stream an immutable object to disk under the capture's Git selection and deadline."""
    from capture_scope import capture_git_environment  # noqa: PLC0415 - use the same Git selection that created the capture.

    git = shutil.which("git")
    if git is None:
        msg = "artifact inspection requires Git"
        raise ValueError(msg)
    subprocess.run(  # noqa: S603 - resolved executable and immutable object ID, without a shell.
        [git, "--no-replace-objects", "-C", str(root), "cat-file", "blob", entry.object_id],
        stdin=subprocess.DEVNULL,
        stdout=spool,
        env=capture_git_environment(),
        stderr=subprocess.PIPE,
        check=True,
        timeout=30,
    )


def _verify_blob(spool: IO[bytes], entry: GitPathIdentity, size: int) -> None:
    """Verify the full Git object in bounded blocks, then rewind for display."""
    spool.seek(0)
    digest = hashlib.new(entry.algorithm, f"blob {size}\0".encode(), usedforsecurity=False)
    while chunk := spool.read(1024 * 1024):
        digest.update(chunk)
    if digest.hexdigest() != entry.object_id:
        msg = "artifact bytes differ from captured regular file"
        raise ValueError(msg)
    spool.seek(0)


def _archive_listing(snapshot: ReviewSourceSnapshot, path: str, *, live_index: bool) -> tuple[ArtifactRead, list[str]]:
    """Verify the compressed input on disk before reading any archive metadata."""
    root = Path(snapshot.repository_root)
    proof, entry = _regular_artifact(snapshot, "archive-list", path, live_index=live_index)
    with tempfile.TemporaryFile() as spool:
        if snapshot.capture_mode == "staged":
            _check_archive_size(int(_git_bytes(root, "cat-file", "-s", entry.object_id)))
            _write_git_blob(root, entry, spool)
        else:
            with open_control_file(root / path) as source:
                remaining = os.fstat(source.fileno()).st_size
                _check_archive_size(remaining)
                while remaining and (chunk := source.read(min(remaining, 1024 * 1024))):
                    spool.write(chunk)
                    remaining -= len(chunk)
                if remaining or source.read(1):
                    msg = "archive size changed during inspection"
                    raise ValueError(msg)
        size = spool.seek(0, os.SEEK_END)
        _check_archive_size(size)
        _verify_blob(spool, entry, size)
        return proof, _list_verified_archive(spool)


def _cargo_manifest(lock: bytes, path: Path) -> tuple[bytes, dict[str, str]]:
    """Match the installed manifest byte-for-byte with its checksum-verified crate member."""
    if path.name != "Cargo.toml" or path.parents[2].name != "src":
        msg = "expected a Cargo registry src manifest"
        raise ValueError(msg)
    manifest = read_control_file(path)
    package = tomllib.loads(manifest.decode())["package"]
    match package:
        case {"name": str() as name, "version": str() as version} if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            try:
                validate_semver(f"v{version}")
            except ValueError as error:
                msg = "expected a crates.io SemVer version"
                raise ValueError(msg) from error
        case _:
            msg = "expected a crates.io package name and SemVer version"
            raise ValueError(msg)
    directory = f"{name}-{version}"
    if path.parent.name != directory:
        msg = "registry directory differs from manifest package"
        raise ValueError(msg)
    entries = tomllib.loads(lock.decode()).get("package")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        msg = "Cargo.lock requires an array of package tables"
        raise ValueError(msg)
    crates = [
        item
        for item in entries
        if item.get("name") == name and item.get("version") == version and item.get("source") == "registry+https://github.com/rust-lang/crates.io-index"
    ]
    archive = path.parents[3] / "cache" / path.parents[1].name / (directory + ".crate")
    with open_control_file(archive) as source:
        size = os.fstat(source.fileno()).st_size
        _check_archive_size(size)
        data = source.read(size + 1)
        if len(data) != size:
            msg = "crate archive size changed during inspection"
            raise ValueError(msg)
    digest = digest_bytes(data)
    if len(crates) != 1 or digest != "sha256:" + str(crates[0].get("checksum")):
        msg = "crate archive differs from captured crates.io lock entry"
        raise ValueError(msg)
    with _InspectionTarFile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = [member for member in _archive_members(tar) if member.name == directory + "/Cargo.toml"]
        if len(members) != 1 or not members[0].isreg() or members[0].size != len(manifest):
            msg = "crate requires one matching regular Cargo.toml"
            raise ValueError(msg)
        reader = tar.extractfile(members[0])
        if reader is None or reader.read() != manifest:
            msg = "installed manifest differs from the verified archive member"
            raise ValueError(msg)
    return manifest, {str(archive): digest, str(path): digest_bytes(manifest)}


def _comparison_blob(snapshot: ReviewSourceSnapshot, path: str) -> tuple[str, GitPathIdentity]:
    """Use the first regular blob at this path in the merge base or captured HEAD."""
    root = Path(snapshot.repository_root)
    for comparison in dict.fromkeys((snapshot.merge_base or snapshot.head, snapshot.head)):
        if GIT_OBJECT_ID_RE.fullmatch(comparison) is None:
            msg = "comparison requires Git and a full immutable commit ID"
            raise ValueError(msg)
        record = _git_bytes(root, "ls-tree", "-z", comparison, "--", path)
        if record:
            metadata, _, filename = record.partition(b"\t")
            entry = re.fullmatch(rb"(?:(100644|100755) blob|120000 blob|040000 tree|160000 commit) ([0-9a-f]+)", metadata)
            if filename != os.fsencode(path) + b"\0" or entry is None or len(entry[2]) != len(comparison):
                msg = "unexpected Git tree record for the comparison path"
                raise ValueError(msg)
            if (mode := entry[1]) is not None:
                return comparison, GitPathIdentity("sha1" if len(comparison) == 40 else "sha256", mode.decode(), entry[2].decode())
    msg = "comparison path must identify one regular blob in the captured commits"
    raise ValueError(msg)


def _range_length(size: int, offset: int) -> int:
    if offset < 0 or (offset and offset >= size):
        msg = "removed-blob offset is outside the comparison file"
        raise ValueError(msg)
    return min(size - offset, REMOVED_DISPLAY_BYTES)


def _removed(snapshot: ReviewSourceSnapshot, path: str, *, offset: int, replay: bool) -> tuple[ArtifactRead, str | dict[str, Any] | None]:
    """Read comparison bytes only after observing absence in the selected source."""
    if _source_identity(snapshot, "removed-blob", path, live_index=not replay) != "absent":
        msg = "removed file or its comparison changed"
        raise ValueError(msg)
    comparison, entry = _comparison_blob(snapshot, path)
    with tempfile.TemporaryFile() as spool:
        _write_git_blob(Path(snapshot.repository_root), entry, spool)
        size = spool.seek(0, os.SEEK_END)
        _verify_blob(spool, entry, size)
        length = _range_length(size, offset)
        proof = RemovedBlobRead("removed-blob", path, entry.serialize(), comparison, offset=offset, length=length)
        if replay:
            return proof, None
        spool.seek(offset)
        content = spool.read(length)
    if offset or size > length:
        end = offset + length
        return proof, {
            "encoding": "base64",
            "data": base64.b64encode(content).decode("ascii"),
            "total_bytes": size,
            "offset": offset,
            "truncated": end < size,
            **({"next_offset": end} if end < size else {}),
        }
    try:
        return proof, content.decode("utf-8")
    except UnicodeDecodeError:
        return proof, {"encoding": "base64", "data": base64.b64encode(content).decode("ascii")}


def _notebook_tool() -> str:
    """Bind the shared inspector and its notebook parser, including local tool environments."""
    return digest_json([digest_bytes(Path(module.__file__).read_bytes()) for module in (notebook_inspect, notebooks)])


def _inventory(path: str, data: bytes) -> dict[str, Any]:
    """Show file identity and header or top-level object keys without dumping contents."""
    result: dict[str, Any] = {"bytes": len(data), "sha256": sha256(data)}
    signatures = {b"\x89PNG\r\n\x1a\n": "PNG", b"\xff\xd8\xff": "JPEG", b"GIF87a": "GIF", b"GIF89a": "GIF"}
    result["image_header"] = next((name for prefix, name in signatures.items() if data.startswith(prefix)), None)
    if path.lower().endswith(".json"):
        keys = sorted(parse_json_object(data))
        result.update(keys=keys[:256], key_count=len(keys))
    return result


_RULE_DIRECTIVE = re.compile(r"^\s*(?:#|//)\s*(?P<directive>ruleid|ok|todoruleid|todook):\s*(?P<rules>\S.{0,255})\s*$")


def _rule_fixture(path: str, data: bytes) -> dict[str, Any] | None:
    """Only a leading test directive under Semgrep ownership selects raw-text inspection."""
    if not path.startswith("tests/semgrep/") or not data.lstrip().startswith((b"#", b"//")):
        return None
    annotations = []
    count = 0
    for number, line in enumerate(io.BytesIO(data), 1):
        if match := _RULE_DIRECTIVE.fullmatch(line.decode("utf-8").strip()):
            count += 1
            if count <= 128:
                annotations.append({"line": number, **match.groupdict()})
        elif not count and line.strip() and not line.lstrip().startswith((b"#", b"//")):
            return None
    if not count:
        return None
    return {
        "kind": "semgrep-rule-fixture",
        "path": path,
        "annotations": annotations,
        "annotation_count": count,
        "inspection": "Read the raw text and verify the named rules and expected matches. Do not execute this fixture.",
    }


def _notebook_inventory(path: str, data: bytes) -> dict[str, Any]:
    """Run the shared no-preview inspector on the selected bytes, including staged blobs."""
    if not path.endswith(".ipynb"):
        msg = "notebook-inspect requires an explicit .ipynb path"
        raise ValueError(msg)
    if (fixture := _rule_fixture(path, data)) is not None:
        return fixture
    with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
        target = Path(directory) / "input.ipynb"
        target.write_bytes(data)
        notebook_inspect.inspect([target], preview=False, as_json=True)
    report = parse_json_object(output.getvalue())
    report["notebooks"][0]["path"] = path
    return report


type Inspection = tuple[ArtifactRead, dict[str, str], str | list[str] | dict[str, Any] | None]


@dataclass(frozen=True)
class ArtifactQuery:
    """Share the exact same operation, path and optional byte selection across the CLI and compiler."""

    operation: str
    path: str
    offset: int | None = None


def inspect_artifact(capture: str, state: str, operation: str, path: str, *, replay: bool = False) -> Inspection:
    """Inspect a captured artifact using the default display range."""
    return _inspect_query(capture, state, ArtifactQuery(operation, path), replay=replay)


def _inspect_query(capture: str, state: str, query: ArtifactQuery, *, replay: bool) -> Inspection:
    """Use a verified capture for both display and compiler-side reconstruction."""
    from review_graph_reuse import source_snapshot  # noqa: PLC0415 - source identities carry these proofs.

    data = read_control_file(Path(capture))
    snapshot = source_snapshot(parse_json_object(data))
    if ",".join(snapshot.source_state) != state:
        msg = "artifact reader capture differs from dispatch"
        raise ValueError(msg)
    bindings = {capture: digest_bytes(data)}
    operation, path, offset = query.operation, query.path, query.offset
    if offset is not None and operation != "removed-blob":
        msg = "--offset applies only to removed-blob"
        raise ValueError(msg)
    if not _is_operation(operation):
        msg = "unsupported artifact operation"
        raise ValueError(msg)
    match operation:
        case "removed-blob":
            proof, display = _removed(snapshot, path, replay=replay, offset=offset or 0)
            return proof, bindings, display
        case "inventory" | "notebook-inspect":
            proof, data = _captured_bytes(snapshot, operation, path, live_index=not replay)
            if operation == "inventory":
                return proof, bindings, _inventory(path, data)
            return ArtifactRead(operation, path, proof.identity, _notebook_tool()), bindings, _notebook_inventory(path, data)
        case "cargo-manifest":
            proof, lock = _captured_bytes(snapshot, operation, "Cargo.lock")
            content, external = _cargo_manifest(lock, Path(path))
            bindings.update(external)
            return proof, bindings, content.decode("utf-8")
        case "archive-list":
            proof, listing = _archive_listing(snapshot, path, live_index=not replay)
            return proof, bindings, listing


def artifact_command(dispatch: dict[str, Any]) -> list[str]:
    """Use the same dispatch-owned before observation as path discovery."""
    if discovery := dispatch.get("source_discovery"):
        # Preserve the frozen runner, script directory and capture arguments.
        prefix = discovery["command"]
        return [*prefix[:-5], str(Path(prefix[-5]).with_name("review_graph_artifact_read.py")), *prefix[-4:]]
    path = dispatch["audit_observations"]["before"]["capture_path"]
    return runtime_command(Path(__file__), "--capture", path, "--source-state", ",".join(dispatch["source_state"]))


def _add_operands(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument("--offset", type=int, help="start a removed-blob read at this byte offset (up to 64 KiB per read)")
    parser.add_argument("path")


def bind_artifact_read(command: str, dispatch: dict[str, Any]) -> tuple[ArtifactRead, dict[str, str]] | None:
    """Unknown or unverifiable inspection attempts remain conservative ledger entries."""
    if "review_graph_artifact_read.py" not in command or not dispatch.get("artifact_read_command"):
        return None
    try:
        words = literal_command_words(command)
        prefix = artifact_command(dispatch)
        if prefix != dispatch["artifact_read_command"] or words[: len(prefix)] != prefix:
            return None
        reader_state(dispatch, prefix[-1])
        parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
        _add_operands(parser)
        try:
            operands = parser.parse_intermixed_args(words[len(prefix) :])
        except argparse.ArgumentError:
            return None
        query = ArtifactQuery(operands.operation, operands.path, operands.offset)
        proof, inputs, _ = _inspect_query(prefix[-3], prefix[-1], query, replay=True)
    except _ARTIFACT_ERRORS:
        return None
    return proof, inputs


def main() -> int:
    """Print the verified identity alongside exactly what the specialist reads."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--capture", required=True)
    parser.add_argument("--source-state", required=True)
    _add_operands(parser)
    args = parser.parse_intermixed_args()
    try:
        verify_current_snapshot()
        proof, inputs, output = _inspect_query(args.capture, args.source_state, ArtifactQuery(args.operation, args.path, args.offset), replay=False)
        print(json.dumps({"proof": asdict(proof), "inputs": inputs, "result": output}, ensure_ascii=True))
    except _ARTIFACT_ERRORS as error:
        print(format_exception_diagnostics(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
