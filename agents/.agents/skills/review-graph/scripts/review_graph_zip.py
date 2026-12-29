"""Inventory ordinary single-disk ZIPs without creating member files."""

import os
import stat
import struct
import zipfile
import zlib
from typing import TYPE_CHECKING

from research_repo_tools._archive_paths import ArchivePaths

if TYPE_CHECKING:
    from typing import IO

    from research_repo_tools.archives import ArchiveLimits


def _directory(source: IO[bytes], limits: ArchiveLimits) -> tuple[int, int]:
    """Bound the real record count before ZipFile allocates its in-memory index."""
    size = source.seek(0, os.SEEK_END)
    source.seek(max(0, size - 65557))
    tail = source.read()
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or offset + 22 > len(tail):
        msg = "missing or truncated end record"
        raise ValueError(msg)
    _, disk, first, here, count, length, start, comment = struct.unpack_from("<4s4H2IH", tail, offset)
    if disk or first or here != count or start + length + 22 + comment != size or offset + 22 + comment != len(tail):
        msg = "invalid or unsupported end record"
        raise ValueError(msg)
    if count > limits.members:
        msg = f"member count limit of {limits.members} exceeded"
        raise ValueError(msg)
    # ZipFile would follow a locator even when the ordinary end record looks valid.
    if start + length >= 20:
        source.seek(start + length - 20)
        if source.read(4) == b"PK\x06\x07":
            msg = "unsupported ZIP64 locator"
            raise ValueError(msg)
    source.seek(start)
    for _ in range(count):
        header = source.read(46)
        if len(header) != 46 or not header.startswith(b"PK\x01\x02"):
            msg = "invalid central directory"
            raise ValueError(msg)
        name, extra, note, volume = struct.unpack_from("<4H", header, 28)
        if volume or name > 4096:
            msg = "unsupported volume or oversized member name"
            raise ValueError(msg)
        source.seek(name + extra + note, os.SEEK_CUR)
    if source.tell() != start + length:
        msg = "inconsistent central directory length"
        raise ValueError(msg)
    return start, count


def _check_extra(data: bytes) -> None:
    """Do not let an alternate Unicode filename or ZIP64 override the parsed identity."""
    offset = 0
    while offset < len(data):
        tag, length = struct.unpack_from("<HH", data, offset)
        offset += 4 + length
        if tag in {1, 0x7075} or offset > len(data):
            msg = "unsupported ZIP64, alternate name or malformed extra field"
            raise ValueError(msg)


def _check_content(source: IO[bytes], member: zipfile.ZipInfo) -> None:
    """Verify actual expansion, end of stream and CRC without trusting a truncated declared size."""
    decoder = zlib.decompressobj(-15) if member.compress_type == zipfile.ZIP_DEFLATED else None
    remaining = member.compress_size
    pending = b""
    size = checksum = 0
    # A capped decode can consume the last input byte while retaining output.
    while remaining or pending or (decoder and not decoder.eof):
        if remaining and not pending:
            pending = source.read(min(remaining, 65536))
            if not pending:
                msg = "truncated member"
                raise ValueError(msg)
            remaining -= len(pending)
        block = decoder.decompress(pending, 65536) if decoder else pending
        pending = decoder.unconsumed_tail if decoder else b""
        size += len(block)
        if size > member.file_size or (decoder and decoder.unused_data):
            msg = "unexpected member expansion or trailing compressed content"
            raise ValueError(msg)
        checksum = zlib.crc32(block, checksum)
        if not block and not remaining and not pending:
            break
    if size != member.file_size or checksum != member.CRC or (decoder and not decoder.eof):
        msg = "invalid member size, checksum or truncated stream"
        raise ValueError(msg)


def _local_member(source: IO[bytes], member: zipfile.ZipInfo) -> None:
    """Require one consistent local header per entry, with no hidden or overlapping data."""
    if member.header_offset != source.tell():
        msg = "ambiguous local member offset"
        raise ValueError(msg)
    magic, _, flags, method, _, _, crc, stored, size, name, extra = struct.unpack("<4s5H3I2H", source.read(30))
    encoding = "utf-8" if flags & 0x800 else "cp437"
    if (
        magic != b"PK\x03\x04"
        or (flags, method) != (member.flag_bits, member.compress_type)
        or (crc, stored, size) != (member.CRC, member.compress_size, member.file_size)
        or source.read(name).decode(encoding) != member.orig_filename
    ):
        msg = "local header differs from directory"
        raise ValueError(msg)
    _check_extra(source.read(extra))
    _check_content(source, member)


def _inventory(source: IO[bytes], limits: ArchiveLimits) -> list[str]:
    start, count = _directory(source, limits)
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
    if len(members) != count:
        msg = "inconsistent member count"
        raise ValueError(msg)
    paths = ArchivePaths()
    total = 0
    for member in members:
        name = member.orig_filename
        kind = stat.S_IFMT(member.external_attr >> 16)
        if (
            name != member.filename
            or name.startswith("./")
            or member.flag_bits & ~0x806
            or member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
            or kind not in {0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG}
            or (member.is_dir() and member.file_size)
        ):
            msg = "unsupported member name, type, flags or compression"
            raise ValueError(msg)
        _check_extra(member.extra)
        paths.add(name, directory=member.is_dir())
        total += member.file_size
        if total > limits.content_bytes:
            msg = f"expanded byte limit of {limits.content_bytes} exceeded"
            raise ValueError(msg)
    source.seek(0)
    for member in sorted(members, key=lambda item: item.header_offset):
        _local_member(source, member)
    if source.tell() != start:
        msg = "unaccounted data before central directory"
        raise ValueError(msg)
    return [member.filename for member in members]


def zip_inventory(source: IO[bytes], limits: ArchiveLimits) -> list[str]:
    """Read verified stored or deflated members under the same budgets as TAR."""
    try:
        return _inventory(source, limits)
    except (ValueError, struct.error, zipfile.BadZipFile, NotImplementedError, zlib.error) as error:
        msg = f"invalid or unsupported ZIP: {error}"
        raise ValueError(msg) from error
