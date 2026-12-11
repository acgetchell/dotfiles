"""Deterministic dispatch cost projections, separate from observed worker work."""

from collections import Counter
from typing import TYPE_CHECKING, Any

from review_graph_scheduling import PARALLEL_MODES

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path


def projected_waves(nodes: Iterable[Mapping[str, Any]], concurrent_worker_limit: int, *, early_validation: Sequence[str] = ()) -> list[list[str]]:
    """Schedule unit-duration waves without dropping dependencies or serial validators."""
    if isinstance(concurrent_worker_limit, bool) or not isinstance(concurrent_worker_limit, int) or concurrent_worker_limit < 1:
        msg = "concurrent_worker_limit must be a positive integer"
        raise ValueError(msg)
    remaining = {}
    for node in nodes:
        node_id = node["node_id"]
        if node_id in remaining:
            msg = f"duplicate node_id in wave projection: {node_id}"
            raise ValueError(msg)
        remaining[node_id] = node
    if len(set(early_validation)) != len(early_validation) or set(early_validation).difference(remaining):
        msg = "early_validation must contain distinct node IDs present in the projection"
        raise ValueError(msg)
    completed: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        ready = [
            node
            for node in remaining.values()
            if set(node["predecessors"]) <= completed
            and set(early_validation[: early_validation.index(node["node_id"])] if node["node_id"] in early_validation else early_validation) <= completed
        ]
        serial = next((node for node in ready if node["mode"] not in PARALLEL_MODES), None)
        wave = [serial["node_id"]] if serial is not None else [node["node_id"] for node in ready[:concurrent_worker_limit]]
        if not wave:
            msg = "cannot project waves with missing or cyclic dependencies"
            raise ValueError(msg)
        waves.append(wave)
        completed.update(wave)
        for node_id in wave:
            del remaining[node_id]
    return waves


def source_demand(nodes: Iterable[Mapping[str, Any]], repository_root: Path) -> dict[str, Any]:
    """Count planned audit/independent reads; never describe them as observed reads."""
    repository_root = repository_root.resolve()
    counts = Counter(path for node in nodes if node["mode"] in {"audit", "independent-review"} for path in node["coverage"])
    sizes: dict[str, int] = {}
    unavailable: list[str] = []
    for path in counts:
        try:
            candidate = (repository_root / path).resolve()
            if not candidate.is_relative_to(repository_root) or not candidate.is_file():
                unavailable.append(path)
                continue
            sizes[path] = candidate.stat().st_size
        except OSError:
            unavailable.append(path)
    return {
        "planned_file_reads": sum(counts.values()),
        "distinct_paths": len(counts),
        "repeated_file_reads": sum(counts.values()) - len(counts),
        "planned_source_bytes": sum(counts[path] * size for path, size in sizes.items()),
        "distinct_source_bytes": sum(sizes.values()),
        "overlapping_paths": {path: count for path, count in sorted(counts.items()) if count > 1},
        "unavailable_paths": sorted(unavailable),
    }
