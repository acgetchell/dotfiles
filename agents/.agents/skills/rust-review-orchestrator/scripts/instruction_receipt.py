"""Deliver and acknowledge bounded instruction chunks in a live review context."""

import argparse
import json
import re
import secrets
import sys
import tempfile
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict, TypeIs

if TYPE_CHECKING:
    from collections.abc import Sequence

VERSION = 3
MAX_CHUNK_BYTES = 8192

type FileStatus = Literal["pending", "loaded", "reused"]


def _file_status(value: object) -> TypeIs[FileStatus]:
    """Narrow a stored status to one of the current wire values."""
    return isinstance(value, str) and value in ("pending", "loaded", "reused")


class InstructionFile(TypedDict):
    """Identify a required file and its delivery status in this pass."""

    path: str
    sha256: str
    bytes: int
    status: FileStatus
    reread: bool


class Receipt(TypedDict):
    """Record delivery for one ordered view under the ledger's scope and context."""

    skill_id: str
    signature: str
    invalidated: bool
    files: list[InstructionFile]


@dataclass(frozen=True, slots=True)
class FileProgress:
    """Immutable identity and delivery status of one instruction file."""

    path: str
    sha256: str
    size: int
    status: FileStatus = "pending"
    reread: bool = False

    def __post_init__(self) -> None:
        """Apply the persisted file constraints on creation and replacement."""
        if (
            not isinstance(self.path, str)
            or not self.path
            or not isinstance(self.sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.sha256)
            or type(self.size) is not int
            or self.size < 0
            or not _file_status(self.status)
            or type(self.reread) is not bool
        ):
            raise ValueError("Invalid instruction ledger file")  # noqa: EM101

    @classmethod
    def from_raw(cls, raw: object) -> FileProgress:
        """Read the complete current wire record without retaining its mapping."""
        match raw:
            case {"path": str(path), "sha256": str(sha), "bytes": int(size), "status": status, "reread": bool() as reread} if len(raw) == 5 and _file_status(
                status
            ):
                return cls(path, sha, size, status, reread)
            case _:
                raise ValueError("Invalid instruction ledger file")  # noqa: EM101

    def to_document(self) -> InstructionFile:
        """Create a separately owned file row."""
        return {"path": self.path, "sha256": self.sha256, "bytes": self.size, "status": self.status, "reread": self.reread}


@dataclass(frozen=True, slots=True)
class PassReceipt:
    """An ordered, immutable delivery inventory with a derived signature."""

    skill_id: str
    invalidated: bool
    files: tuple[FileProgress, ...]
    signature: str = field(init=False)

    def __post_init__(self) -> None:
        """Bind the inventory, enforcing unique files and ordered acknowledgements."""
        if not isinstance(self.skill_id, str) or not self.skill_id.strip() or type(self.invalidated) is not bool or not _valid_inventory(self.files):
            raise ValueError("Invalid instruction ledger pass")  # noqa: EM101
        if len({item.path for item in self.files}) != len(self.files):
            raise ValueError("Invalid instruction ledger file inventory")  # noqa: EM101
        pending = False
        for item in self.files:
            if item.status == "pending":
                pending = True
            elif pending and item.status == "loaded":
                raise ValueError("Invalid instruction ledger delivery order")  # noqa: EM101
        object.__setattr__(self, "signature", view_signature(self.files))

    @property
    def pending(self) -> FileProgress | None:
        """Return the first outstanding instruction file."""
        return next((item for item in self.files if item.status == "pending"), None)

    def to_document(self) -> Receipt:
        """Serialize without exposing mutable aliases to a ledger or caller."""
        return {"skill_id": self.skill_id, "signature": self.signature, "invalidated": self.invalidated, "files": [item.to_document() for item in self.files]}


def _valid_inventory(raw: object) -> bool:
    """Recognize a nonempty tuple of parsed files, including for untyped callers."""
    return isinstance(raw, tuple) and bool(raw) and all(isinstance(item, FileProgress) for item in raw)


@dataclass(frozen=True, slots=True)
class _PendingPass:
    """Offset of the next unread byte in the receipt's first pending file."""

    receipt: PassReceipt
    offset: int

    def __post_init__(self) -> None:
        """Bind the next offset to an existing file, including empty instructions."""
        size = self.file.size
        if type(self.offset) is not int or not (0 <= self.offset < size or self.offset == size == 0):
            raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101

    @property
    def file(self) -> FileProgress:
        """Derive the cursor's file from the receipt to avoid conflicting identities."""
        if not isinstance(self.receipt, PassReceipt) or (pending := self.receipt.pending) is None:
            raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101
        return pending


@dataclass(frozen=True, slots=True)
class ReadyToOffer(_PendingPass):
    """The next chunk is ready to send."""


@dataclass(frozen=True, slots=True)
class AwaitingAcknowledgement(_PendingPass):
    """An outstanding offer binds one token to one file and byte range."""

    offered_end: int
    token: str

    def __post_init__(self) -> None:
        """Require a contiguous in-range chunk and a valid acknowledgement token."""
        _PendingPass.__post_init__(self)
        if (
            not isinstance(self.token, str)
            or type(self.offered_end) is not int
            or not valid_saved_offer(self.token, self.offset, self.offered_end, self.file.size)
        ):
            raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101


@dataclass(frozen=True, slots=True)
class CompletePass:
    """All files have been loaded or reused."""

    receipt: PassReceipt

    def __post_init__(self) -> None:
        """Require a complete receipt even for direct construction and replacement."""
        if not isinstance(self.receipt, PassReceipt) or self.receipt.pending is not None:
            raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101


type PassState = ReadyToOffer | AwaitingAcknowledgement | CompletePass


def next_file(receipt: PassReceipt) -> ReadyToOffer | CompletePass:
    """Advance to the first remaining file or complete the pass."""
    return CompletePass(receipt) if receipt.pending is None else ReadyToOffer(receipt, 0)


@dataclass(frozen=True)
class Delivery:
    """One UTF-8 chunk ending with a token the recipient can acknowledge."""

    path: str
    sha256: str
    start: int
    end: int
    total_bytes: int
    content: bytes
    token: str

    def render(self) -> bytes:
        """Frame exact instruction bytes with byte offsets and an end marker."""
        header = {"path": self.path, "sha256": self.sha256, "start": self.start, "end": self.end, "bytes": self.total_bytes}
        return json.dumps(header).encode("ascii") + b"\n" + self.content + f"\n<!-- ACK {self.token} -->\n".encode("ascii")


def digest(content: bytes) -> str:
    """Return the lowercase SHA-256 hex digest used in instruction receipts."""
    return sha256(content).hexdigest()


def read_view(root: Path, paths: Sequence[str]) -> dict[str, bytes]:
    """Read unique UTF-8 files under the resolved skills root in request order.

    Keys are canonical root-relative paths. Values retain the original bytes.
    """
    if isinstance(paths, str):
        paths = (paths,)
    if not paths:
        raise ValueError("At least one instruction path is required")  # noqa: EM101
    contents: dict[str, bytes] = {}
    for name in paths:
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError("Instruction paths must remain inside the skills root")  # noqa: EM101
        canonical = path.relative_to(root).as_posix()
        if canonical in contents:
            raise ValueError("Instruction paths resolve to the same file")  # noqa: EM101
        content = path.read_bytes()
        content.decode("utf-8")  # Fail before offering part of an invalid view.
        contents[canonical] = content
    return contents


def view_signature(files: tuple[FileProgress, ...]) -> str:
    """Bind the receipt to the ordered canonical paths and their complete contents."""
    return digest(json.dumps([(item.path, item.sha256) for item in files]).encode("ascii"))


def start_pass(
    skill_id: str, signature: str, files: tuple[FileProgress, ...], loaded: dict[str, str], previous: PassState | None
) -> ReadyToOffer | CompletePass:
    """Allow discovery to extend a completed, byte-identical ordered prefix."""
    invalidated = previous is not None and previous.receipt.signature != signature
    reload_all = invalidated
    if isinstance(previous, CompletePass) and invalidated:
        prefix_length = len(previous.receipt.files)
        reload_all = prefix_length >= len(files) or view_signature(files[:prefix_length]) != previous.receipt.signature
    rows = []
    for item in files:
        if loaded.get(item.path) == item.sha256:
            item = replace(item, reread=True) if reload_all else replace(item, status="reused")
        rows.append(item)
    return next_file(PassReceipt(skill_id, invalidated, tuple(rows)))


def utf8_boundary(content: bytes, offset: int) -> bool:
    """Check an in-range offset in validated UTF-8, including the end of the file."""
    return offset == len(content) or content[offset] & 0xC0 != 0x80


def valid_saved_offer(token: str, offset: int, end: int, size: int) -> bool:
    """Check the token and range before retrying or acknowledging a persisted offer."""
    if re.fullmatch(r"[0-9a-f]{32}", token) is None:
        return False
    return 0 <= offset <= end <= size and (offset < end or size == 0) and end - offset <= MAX_CHUNK_BYTES


def restore_pass(
    raw: object, skill_id: str, signature: str | None, files: tuple[FileProgress, ...], contents: dict[str, bytes]
) -> AwaitingAcknowledgement | CompletePass:
    """Check saved progress before using it to resume or acknowledge a delivery."""
    match raw:
        case {
            "receipt": {"skill_id": owner, "signature": str(saved_signature), "invalidated": bool() as invalidated, "files": list(rows)} as saved_receipt,
            "state": str(),
        } if owner == skill_id and len(saved_receipt) == 4 and rows:
            pass
        case _:
            raise ValueError("Invalid instruction ledger pass")  # noqa: EM101

    receipt = PassReceipt(skill_id, invalidated, tuple(FileProgress.from_raw(row) for row in rows))
    current_sizes = {(item.path, item.sha256): item.size for item in files}
    if saved_signature != receipt.signature or any(current_sizes.get((item.path, item.sha256), item.size) != item.size for item in receipt.files):
        raise ValueError("Invalid instruction ledger file inventory")  # noqa: EM101
    match raw:
        case {"state": "complete", "receipt": _} if len(raw) == 2:
            return CompletePass(receipt)
        case {"state": "offered", "offset": int(offset), "offered_end": int(end), "token": str(token)} if len(raw) == 5:
            offered = AwaitingAcknowledgement(receipt, offset, end, token)
            if saved_signature == signature:
                content = contents[offered.file.path]
                if not utf8_boundary(content, offered.offset) or not utf8_boundary(content, offered.offered_end):
                    raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101
            return offered
        case _:
            raise ValueError("Invalid instruction ledger chunk progress")  # noqa: EM101


def acknowledge(state: AwaitingAcknowledgement, token: str, signature: str, loaded: dict[str, str]) -> ReadyToOffer | CompletePass:
    """Accept the current offer and admit a file only after its last chunk."""
    if state.receipt.signature != signature or state.token != token:
        raise ValueError("Acknowledgement does not match the current instruction delivery")  # noqa: EM101
    file = state.file
    if state.offered_end == file.size:
        updated = replace(state.receipt, files=tuple(replace(item, status="loaded") if item.path == file.path else item for item in state.receipt.files))
        result = next_file(updated)
        loaded[file.path] = file.sha256
        return result
    return ReadyToOffer(state.receipt, state.offered_end)


def offer_chunk(state: ReadyToOffer | AwaitingAcknowledgement, contents: dict[str, bytes], chunk_bytes: int) -> tuple[Delivery, AwaitingAcknowledgement]:
    """Offer the next contiguous chunk, reusing its token on an unchanged retry."""
    file = state.file
    content = contents[file.path]
    start = state.offset
    end = min(start + chunk_bytes, len(content))
    # A UTF-8 continuation byte belongs in the next chunk with its leading byte.
    while not utf8_boundary(content, end):
        end -= 1
    token = state.token if isinstance(state, AwaitingAcknowledgement) and state.offered_end == end else secrets.token_hex(16)
    return Delivery(file.path, file.sha256, start, end, file.size, content[start:end], token), AwaitingAcknowledgement(state.receipt, start, end, token)


@dataclass(frozen=True, slots=True)
class LedgerIdentity:
    """Bind instruction receipts to an absolute skills root and a live review scope."""

    root: str
    context: str
    scope: str

    def __post_init__(self) -> None:
        """Check the same root and review identifiers on construction and replacement."""
        if not all(isinstance(value, str) and value.strip() for value in (self.root, self.context, self.scope)):
            raise ValueError("Invalid instruction ledger identity")  # noqa: EM101
        if not (PurePosixPath(self.root).is_absolute() or PureWindowsPath(self.root).is_absolute()):
            raise ValueError("Invalid instruction ledger identity root")  # noqa: EM101

    def empty_ledger(self) -> dict[str, Any]:
        """Create the current wire document for a new review scope."""
        return {"version": VERSION, **asdict(self), "passes": {}, "loaded": {}}


def parse_ledger(ledger: dict[str, Any]) -> LedgerIdentity:
    """Parse all stored passes before accepting their identity or publishing an edit."""
    if not isinstance(ledger, dict):
        raise ValueError("Invalid instruction ledger")  # noqa: EM101, TRY004 - invalid JSON document value
    if type(ledger.get("version")) is not int or ledger["version"] != VERSION:
        raise ValueError(f"Unsupported instruction ledger version; start a new version {VERSION} ledger")
    match ledger:
        case {"root": root, "scope": scope, "context": context}:
            saved = LedgerIdentity(root, context, scope)
        case _:
            raise ValueError("Invalid instruction ledger identity")  # noqa: EM101
    passes, loaded = ledger.get("passes"), ledger.get("loaded")
    if len(ledger) != 6 or not isinstance(passes, dict) or not isinstance(loaded, dict):
        raise ValueError("Invalid instruction ledger cache")  # noqa: EM101
    if loaded and not passes:
        raise ValueError("Invalid instruction ledger cache: loaded files require a recorded pass")  # noqa: EM101
    if not all(isinstance(path, str) and path and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) for path, sha in loaded.items()):
        raise ValueError("Invalid instruction ledger cache")  # noqa: EM101
    for owner, state in passes.items():
        if not isinstance(owner, str) or not owner:
            raise ValueError("Invalid instruction ledger pass")  # noqa: EM101
        restore_pass(state, owner, None, (), {})
    return saved


class DeliveryResult(NamedTuple):
    """Next chunk, independently editable ledger, and presentation receipt."""

    delivery: Delivery | None
    ledger: dict[str, Any]
    receipt: Receipt


def deliver_instructions(  # noqa: PLR0913 - explicit receipt identities and delivery inputs
    root: Path,
    paths: Sequence[str],
    ledger: dict[str, Any] | None,
    *,
    context: str,
    scope: str,
    skill_id: str,
    ack: str | None = None,
    chunk_bytes: int = MAX_CHUNK_BYTES,
) -> DeliveryResult:
    """Optionally acknowledge the previous chunk and offer the next one.

    Scope identifies the authorized review boundary. Source fingerprints
    belong to findings and validation evidence, outside this ledger.
    """
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError("Pass ID is required")  # noqa: EM101
    if type(chunk_bytes) is not int or not 4 <= chunk_bytes <= MAX_CHUNK_BYTES:
        raise ValueError(f"Chunk size must be between 4 and {MAX_CHUNK_BYTES} bytes")
    root = root.resolve()
    contents = read_view(root, paths)
    identity = LedgerIdentity(str(root), context, scope)
    ledger = identity.empty_ledger() if ledger is None or parse_ledger(ledger) != identity else deepcopy(ledger)
    files = tuple(FileProgress(name, digest(content), len(content)) for name, content in contents.items())
    signature = view_signature(files)
    passes, loaded = ledger["passes"], ledger["loaded"]
    previous = restore_pass(passes[skill_id], skill_id, signature, files, contents) if skill_id in passes else None
    if ack is not None:
        if previous is None:
            raise ValueError("No instruction delivery to acknowledge in this scope and context")  # noqa: EM101
        if not isinstance(previous, AwaitingAcknowledgement):
            raise ValueError("Acknowledgement does not match the current instruction delivery")  # noqa: EM101
        state = acknowledge(previous, ack, signature, loaded)
    elif isinstance(previous, AwaitingAcknowledgement) and previous.receipt.signature == signature:
        state = previous
    else:
        state = start_pass(skill_id, signature, files, loaded, previous)
    if isinstance(state, CompletePass):
        passes[skill_id] = {"state": "complete", "receipt": state.receipt.to_document()}
        return DeliveryResult(None, ledger, state.receipt.to_document())
    delivery, offered = offer_chunk(state, contents, chunk_bytes)
    passes[skill_id] = {
        "state": "offered",
        "receipt": offered.receipt.to_document(),
        "offset": offered.offset,
        "offered_end": offered.offered_end,
        "token": offered.token,
    }
    return DeliveryResult(delivery, ledger, offered.receipt.to_document())


def _ledger_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous fields before restoring any instruction receipt."""
    result = dict(pairs)
    if len(result) != len(pairs):
        msg = "Duplicate field in instruction ledger"
        raise ValueError(msg)
    return result


def read_ledger(path: Path) -> dict[str, Any] | None:
    """Distinguish a new ledger from an existing malformed document."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    raw = json.loads(content.decode("utf-8"), object_pairs_hook=_ledger_object)
    if not isinstance(raw, dict):
        raise ValueError("Invalid instruction ledger")  # noqa: EM101, TRY004 - invalid JSON document value
    return raw


def save_ledger(path: Path, ledger: dict[str, Any]) -> None:
    """Validate the complete candidate and replace the ledger atomically."""
    parse_ledger(ledger)
    with ExitStack() as cleanup:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            cleanup.callback(temporary.unlink, missing_ok=True)
            output.write(json.dumps(ledger, indent=2) + "\n")
        temporary.replace(path)


def main() -> None:
    """Print one offer or a compact completion receipt for a serial caller."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--scope", required=True, help="Stable authorized review scope ID, independent of source contents")
    parser.add_argument("--skill-id", required=True)
    parser.add_argument("--ack", help="Token at the end of the previous fully received chunk")
    parser.add_argument("--chunk-bytes", type=int, default=MAX_CHUNK_BYTES)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    try:
        delivery, ledger, receipt = deliver_instructions(
            args.root,
            args.paths,
            read_ledger(args.ledger),
            context=args.context,
            scope=args.scope,
            skill_id=args.skill_id,
            ack=args.ack,
            chunk_bytes=args.chunk_bytes,
        )
    except ValueError as error:
        parser.error(str(error))

    save_ledger(args.ledger, ledger)
    if delivery is None:
        print(json.dumps({"skill_id": receipt["skill_id"], "signature": receipt["signature"], "complete": True}))
    else:
        sys.stdout.buffer.write(delivery.render())


if __name__ == "__main__":
    main()
