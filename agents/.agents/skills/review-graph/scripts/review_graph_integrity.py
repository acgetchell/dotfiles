"""Graph-specific identities over the shared package's exact-byte hashing API."""

import json
import re
from typing import TYPE_CHECKING

from research_repo_tools.evidence import sha256

if TYPE_CHECKING:
    from collections.abc import Mapping

MAX_NATIVE_IDENTIFIER_LENGTH = 4_096
SHA256_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
GIT_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def parse_sha256_digest(value: object, label: str) -> str:
    """Require the canonical algorithm-prefixed identity produced by digest_bytes."""
    if not isinstance(value, str) or SHA256_DIGEST_RE.fullmatch(value) is None:
        msg = f"{label} must be a SHA-256 digest"
        raise ValueError(msg)
    return value


def canonical_json(value: object, *, allow_nan: bool = True) -> str:
    """Preserve the graph's existing compact, ASCII-escaped JSON identities."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=allow_nan)


def digest_bytes(value: bytes) -> str:
    """Retain the graph's algorithm prefix over exact original bytes."""
    return "sha256:" + sha256(value)


def digest_json(value: object, *, allow_nan: bool = True) -> str:
    """Hash graph JSON without adopting a different serialization convention."""
    return digest_bytes(canonical_json(value, allow_nan=allow_nan).encode("utf-8"))


def changed_identity_keys(before: Mapping[str, object], after: Mapping[str, object]) -> set[str]:
    """Identify additions, removals, and changes between two recorded mappings."""
    return (before.keys() ^ after.keys()) | {key for key in before.keys() & after.keys() if before[key] != after[key]}
