"""Account for captured files separately from semantic specialist routing closure."""

import re
from pathlib import PurePosixPath
from typing import Any, cast

from review_graph_integrity import digest_json


def normalize_repository_path(value: str, *, label: str) -> str:
    """Normalize a concrete repository-relative POSIX path and reject absolute paths or traversal."""
    if not value.strip() or "\\" in value:
        msg = f"{label} must contain portable repository-relative paths"
        raise ValueError(msg)
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        msg = f"{label} must contain portable repository-relative paths"
        raise ValueError(msg)
    normalized = str(path)
    if normalized in {"", "."}:
        msg = f"{label} must contain concrete repository paths"
        raise ValueError(msg)
    return normalized


def _disposition(item: Any, selected_catalog_ids: set[str]) -> dict[str, Any]:
    """Validate a captured-path disposition and return its owning audit IDs in sorted order."""
    if not isinstance(item, dict) or set(item) != {"paths", "disposition", "reason", "catalog_ids"}:
        msg = "captured_path_dispositions entries require paths, disposition, reason, and catalog_ids"
        raise ValueError(msg)
    if item["disposition"] not in ("dependency", "historical", "archive", "user-excluded"):
        msg = "captured_path_dispositions disposition must be dependency, historical, archive, or user-excluded"
        raise ValueError(msg)
    if not isinstance(item["reason"], str) or not item["reason"].strip():
        msg = "captured_path_dispositions require a nonblank semantic reason"
        raise ValueError(msg)
    owners = item["catalog_ids"]
    if not isinstance(owners, list) or any(not isinstance(owner, str) or owner not in selected_catalog_ids for owner in owners):
        msg = "captured_path_dispositions catalog_ids must identify selected audit leaves (including exactly reused leaves)"
        raise ValueError(msg)
    if len(owners) != len(set(owners)) or (item["disposition"] == "dependency" and not owners):
        msg = "dependency dispositions require distinct selected audit catalog_ids"
        raise ValueError(msg)
    if item["disposition"] != "dependency" and owners:
        msg = "only dependency dispositions may name audit catalog_ids"
        raise ValueError(msg)
    return {**item, "catalog_ids": sorted(owners)}


def captured_path_inventory(
    captured_paths: tuple[str, ...], owned_paths: dict[str, tuple[str, ...]], selected_catalog_ids: set[str], dispositions: Any
) -> dict[str, Any]:
    """Require explicit assessments for files outside selected or exactly reused audits.

    Ownership comes only from leaf review surfaces. Instructions, dependency reads,
    validators, routers, and synthesis do not establish owned coverage.
    """
    captured = set(captured_paths)
    assigned = {path for paths in owned_paths.values() for path in paths}
    unassigned = captured - assigned
    if not isinstance(dispositions, list):
        msg = "captured_path_dispositions must be an array"
        raise TypeError(msg)
    assessed: set[str] = set()
    records = []
    for raw in dispositions:
        item = _disposition(raw, selected_catalog_ids)
        paths = item["paths"]
        if (
            not isinstance(paths, list)
            or not paths
            or any(not isinstance(path, str) or not path or PurePosixPath(path).as_posix() != path or path not in captured for path in paths)
        ):
            msg = "captured_path_dispositions paths must be nonempty exact captured repository paths"
            raise ValueError(msg)
        if len(paths) != len(set(paths)) or set(paths) & assessed:
            msg = "captured_path_dispositions cannot assess a path more than once"
            raise ValueError(msg)
        if set(paths) & assigned:
            msg = "captured_path_dispositions cannot replace or duplicate audit ownership"
            raise ValueError(msg)
        assessed.update(paths)
        records.append({**item, "paths": sorted(paths)})
    return {
        "captured_path_count": len(captured),
        "captured_paths_digest": digest_json(sorted(captured)),
        "assigned_captured_path_count": len(captured & assigned),
        "unassigned_captured_paths": sorted(unassigned),
        "unassessed_captured_paths": sorted(unassigned - assessed),
        "dispositions": sorted(records, key=lambda item: item["paths"]),
    }


def restore_path_inventory(raw: object, ownership: dict[str, tuple[str, ...]], *, dispatch_allowed: bool) -> dict[str, Any]:
    """Rebuild the saved inventory from routed ownership and its remaining captured paths."""
    if not isinstance(raw, dict):
        msg = "captured_path_inventory must be an object"
        raise TypeError(msg)
    if not raw:
        return {}
    unassigned = raw.get("unassigned_captured_paths")
    if not isinstance(unassigned, list) or any(
        not isinstance(path, str) or normalize_repository_path(path, label="captured_path_inventory") != path for path in unassigned
    ):
        msg = "captured_path_inventory requires exact unassigned repository paths"
        raise ValueError(msg)
    owned = {path for paths in ownership.values() for path in paths}
    inventory = captured_path_inventory(tuple(owned.union(unassigned)), ownership, set(ownership), raw.get("dispositions"))
    count, assigned = raw.get("captured_path_count"), raw.get("assigned_captured_path_count")
    if type(count) is not int or type(assigned) is not int or not 0 <= assigned <= len(owned) or count != assigned + len(unassigned):
        msg = "captured_path_inventory has inconsistent captured path counts"
        raise ValueError(msg)
    if not dispatch_allowed and assigned < len(owned):
        # Blocked routing can include review surfaces outside the capture. Their
        # names cannot be recovered from the inventory's count and digest.
        digest = raw.get("captured_paths_digest")
        if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
            msg = "captured_path_inventory requires a captured paths SHA-256 digest"
            raise ValueError(msg)
        inventory.update(captured_path_count=count, assigned_captured_path_count=assigned, captured_paths_digest=digest)
    if inventory != raw or (dispatch_allowed and inventory["unassessed_captured_paths"]):
        msg = "captured_path_inventory differs from the routed assignments and path dispositions"
        raise ValueError(msg)
    return inventory


def dependency_paths(inventory: dict[str, Any], catalog_ids: set[str]) -> tuple[str, ...]:
    """Return required context reads without promoting them to owned coverage."""
    return tuple(
        sorted({cast("str", path) for item in inventory.get("dispositions", []) if catalog_ids.intersection(item["catalog_ids"]) for path in item["paths"]})
    )
