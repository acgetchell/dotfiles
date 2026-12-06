"""Bind one operator-selected AGENTS.md and its installation symlinks."""

import json
import os
from collections import deque
from functools import cache
from pathlib import Path
from typing import TypedDict

from review_graph_integrity import digest_bytes, digest_json
from review_graph_session import BINDING_FILE, verify_current_snapshot


class UserInstruction(TypedDict):
    """Frozen file content and installation provenance."""

    path: str
    resolved_path: str
    symlinks: list[list[str]]
    digest: str
    text: str


def capture_user_instruction(path: Path, *, expected: UserInstruction | None = None) -> UserInstruction:
    """Capture the installed name, every traversed link and the exact UTF-8 bytes."""
    if not path.is_absolute() or path.name != "AGENTS.md" or ".." in path.parts:
        msg = "--user-instruction requires one absolute AGENTS.md file"
        raise ValueError(msg)
    target = path.resolve(strict=True)
    if not target.is_file():
        msg = f"user instruction must resolve to a regular file: {path}"
        raise ValueError(msg)
    parts = deque(path.parts[1:])
    current = Path(path.anchor)
    links = []
    while parts:
        part = parts.popleft()
        current = current.parent if part == ".." else current / part
        if current.is_symlink() or current.is_junction():
            raw_target = os.readlink(current)  # noqa: PTH115 - Path normalizes the stored link spelling.
            link = Path(raw_target)
            links.append([str(current), raw_target])
            if len(links) > 64:
                msg = f"unstable or excessive user instruction symlink chain: {path}"
                raise ValueError(msg)
            current = Path(link.anchor) if link.is_absolute() else current.parent
            parts.extendleft(reversed(link.parts[1:] if link.is_absolute() else link.parts))
    if not current.samefile(target):
        msg = f"user instruction target changed during capture: {path}"
        raise ValueError(msg)
    if expected is not None and (str(path), str(target), links) != (expected["path"], expected["resolved_path"], expected["symlinks"]):
        msg = f"user instruction identity changed; capture a new review: {path}"
        raise ValueError(msg)
    content = target.read_bytes()
    return {"path": str(path), "resolved_path": str(target), "symlinks": links, "digest": digest_bytes(content), "text": content.decode("utf-8")}


@cache
def frozen_user_instruction() -> UserInstruction | None:
    """Load the binding only from the executing frozen runtime's verified inventory."""
    reference = verify_current_snapshot()
    if reference is None:
        return None
    manifest = Path(reference["path"])
    content = manifest.read_bytes()
    if digest_bytes(content) != reference["digest"]:
        msg = "frozen runtime manifest digest changed"
        raise ValueError(msg)
    expected = json.loads(content)["files"].get(BINDING_FILE)
    if expected is None:
        return None
    data = (manifest.parent / BINDING_FILE).read_bytes()
    if digest_bytes(data) != expected:
        msg = "frozen user instruction binding changed"
        raise ValueError(msg)
    return UserInstruction(**json.loads(data))


def verified_user_instruction(path: str) -> UserInstruction | None:
    """Verify the installed link chain and content for reads of either the installed name or its resolved target."""
    binding = frozen_user_instruction()
    if binding is None or path not in (binding["path"], binding["resolved_path"]):
        return None
    if capture_user_instruction(Path(binding["path"]), expected=binding) != binding:
        msg = f"user instruction identity changed; capture a new review: {path}"
        raise ValueError(msg)
    return binding


def user_read_identity(path: str) -> str | None:
    """Include the installed name and link chain in the evidence identity of a bound read."""
    binding = verified_user_instruction(path)
    if binding is None:
        return None
    return digest_json({key: value for key, value in binding.items() if key != "text"})
