"""Capacity-aware lane selection without creating workers or changing coverage."""

from typing import Any, cast

from review_graph_plan import WorkerSlots

PARALLEL_MODES = frozenset({"audit", "independent-review", "synthesis"})


def _capacity_state(capacity: dict[str, Any] | None, occupied_workers: int) -> tuple[str, int]:
    """Return the capacity state and free worker count, allowing one provisional slot for unknown capacity."""
    if capacity is None:
        return "unknown", 1
    slots = WorkerSlots.from_document(capacity)
    if slots.active_workers < occupied_workers:
        msg = "worker capacity understates journal-bound in-flight workers"
        raise ValueError(msg)
    return ("known-exhausted" if slots.free_slots == 0 else "known-available"), slots.free_slots


def _failure_action(failure: dict[str, Any] | None, capacity_state: str) -> str | None:
    """Allow one retry for a capacity failure while capacity may remain, then hand recovery to the coordinator."""
    if failure is None:
        return None
    if failure["failure_kind"] == "capacity" and failure["attempts"] == 1 and not failure.get("retry_ineligible") and capacity_state != "known-exhausted":
        return "bounded-retry"
    return "coordinator-fallback"


def _preflight_blocked_nodes(document: dict[str, Any], modes: dict[str, str], ready: dict[str, Any]) -> list[dict[str, str]]:
    """Keep unstarted validator execution holds separate from slot reservations."""
    # The operation schema checks field types; enforce graph semantics here.
    holds = cast("list[dict[str, str]]", document.get("preflight_blocked_nodes", []))
    held_ids = [item["node_id"] for item in holds]
    unavailable = {
        node_id
        for key in ("accepted_node_ids", "in_flight_node_ids", "blocked_node_ids", "awaiting_replan_node_ids")
        for node_id in ready["lifecycle"].get(key, [])
    }
    if (
        len(held_ids) != len(set(held_ids))
        or any(modes.get(node_id) != "validation" or node_id in unavailable for node_id in held_ids)
        or any(not item["reason"].strip() for item in holds)
    ):
        msg = "preflight_blocked_nodes requires unique unstarted planned validators and concrete reasons"
        raise ValueError(msg)
    if set(held_ids) & set(document.get("reserved_node_ids", [])):
        msg = "preflight-blocked validators must not occupy reserved_node_ids"
        raise ValueError(msg)
    # Persist newly unsafe outputs in the continuation just like operator-supplied holds.
    return holds + [
        {"node_id": item["node_id"], "reason": item["preflight_blocker"]}
        for item in ready.get("waiting", [])
        if "preflight_blocker" in item and item["node_id"] not in held_ids
    ]


def _worker_requirements(document: dict[str, Any], entries: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Keep explicit worker/model preferences out of the adaptive coordinator lane."""
    requirements = cast("list[dict[str, str]]", document.get("worker_requirements", []))
    ids = [item["node_id"] for item in requirements]
    if len(ids) != len(set(ids)) or any(
        item["node_id"] not in entries
        or entries[item["node_id"]]["dispatch"]["execution_location"] != "worker"
        or not item["reason"].strip()
        or not item["model"].strip()
        for item in requirements
    ):
        msg = "worker_requirements must uniquely name planned worker nodes with an explicit model and reason; set requirements before coordinator reservation"
        raise ValueError(msg)
    return requirements


def needs_fresh_judgment(dispatch: dict[str, Any]) -> bool:
    """Only fresh workers can reconcile changed instructions or reassess validation."""
    context = dispatch.get("coverage_reuse", {})
    return bool(context.get("validation_reassessment")) or any(unit["disposition"] == "instruction-review" for unit in context.get("units", ()))


def select_execution_lanes(  # noqa: C901, PLR0912, PLR0915 - selection preserves reservations, capacity, freshness and serialization together.
    document: dict[str, Any], *, modes: dict[str, str], entries: dict[str, dict[str, Any]], ready: dict[str, Any]
) -> dict[str, Any]:
    """Reserve one adaptive coordinator lane and only available worker lanes."""
    ready_ids = ready["ready_node_ids"]
    worker_requirements = _worker_requirements(document, entries)
    required_workers = {item["node_id"] for item in worker_requirements}
    preflight_blocked = _preflight_blocked_nodes(document, modes, ready)
    held_ids = {item["node_id"] for item in preflight_blocked}
    in_flight = ready["lifecycle"]["in_flight_node_ids"]
    occupied_workers = sum(entries[node_id]["dispatch"]["execution_location"] == "worker" for node_id in in_flight)
    capacity_state, free_workers = _capacity_state(document.get("worker_capacity"), occupied_workers)
    declared = document.get("reserved_node_ids", [])
    if len(declared) != len(set(declared)) or set(declared) - set(entries):
        msg = "reserved_node_ids must contain unique planned nodes"
        raise ValueError(msg)
    # Started/accepted reservations are now accounted for by the journal. Keep
    # unstarted reservations distinct from actual creation and execution.
    reserved = [node_id for node_id in declared if node_id in ready_ids]
    failure = document.get("creation_failure")
    action = _failure_action(failure, capacity_state)
    failed_id = failure["node_id"] if failure else None
    if failed_id is not None:
        if (
            failed_id not in ready_ids
            or entries[failed_id]["dispatch"]["execution_location"] != "worker"
            or modes[failed_id] not in {"audit", "independent-review"}
        ):
            msg = "creation_failure requires an unstarted dependency-ready audit or independent review worker dispatch"
            raise ValueError(msg)
        if failed_id in reserved:
            reserved.remove(failed_id)
    reserved_workers = sum(entries[node_id]["dispatch"]["execution_location"] == "worker" for node_id in reserved)
    free_workers = max(0, free_workers - reserved_workers)
    coordinator_busy = any(entries[node_id]["dispatch"]["execution_location"] == "coordinator" for node_id in (*in_flight, *reserved))
    serial_busy = any(modes[node_id] not in PARALLEL_MODES for node_id in (*in_flight, *reserved))
    candidates = [node_id for node_id in ready_ids if node_id not in reserved and node_id not in held_ids]
    fresh_required = required_workers | {
        node_id for node_id in candidates if modes[node_id] == "independent-review" or needs_fresh_judgment(entries[node_id]["dispatch"])
    }
    creation_blockers = []
    if failure is not None and failed_id in fresh_required and action == "coordinator-fallback":
        action = "fresh-worker-blocked"
        creation_blockers.append(
            f"{failed_id} requires a fresh worker. {failure['reason']} "
            "No automatic retries remain. Coordinator fallback cannot satisfy this requirement. "
            "Retain this continuation and report the blocked node. Resume only after an explicit executor-recovery decision "
            "with a new authoritative capacity observation. Preserve the failure history and any explicit model requirement."
        )
    coordinator_id = None
    workers: list[str] = []
    if not coordinator_busy and not serial_busy:
        if action == "coordinator-fallback" and failed_id is not None and modes[failed_id] == "audit" and failed_id not in fresh_required:
            coordinator_id = failed_id
        else:
            coordinator_id = next(
                (node_id for node_id in candidates if modes[node_id] == "audit" and node_id != failed_id and node_id not in fresh_required), None
            )
    if coordinator_id is not None:
        candidates.remove(coordinator_id)
    if not serial_busy:
        if action == "bounded-retry" and failed_id is not None and free_workers:
            # This is the same immutable dispatch after a bounded progress wait,
            # not a new creation receipt. Do not exceed known free capacity.
            workers.append(failed_id)
            free_workers -= 1
        parallel = [
            node_id
            for node_id in candidates
            if modes[node_id] in PARALLEL_MODES and entries[node_id]["dispatch"]["execution_location"] == "worker" and node_id != failed_id
        ]
        workers.extend(parallel[:free_workers])
        if not workers and coordinator_id is None and not in_flight and not reserved:
            serial = next(
                (
                    node_id
                    for node_id in candidates
                    if modes[node_id] != "independent-review"
                    and node_id != failed_id
                    and (node_id not in fresh_required or (free_workers > 0 and entries[node_id]["dispatch"]["execution_location"] == "worker"))
                ),
                None,
            )
            if serial is not None:
                if entries[serial]["dispatch"]["execution_location"] == "coordinator" or capacity_state == "known-exhausted":
                    coordinator_id = serial
                elif free_workers:
                    workers.append(serial)
    selected = [*workers, *([coordinator_id] if coordinator_id is not None else [])]
    reservations = [*reserved, *selected]
    capacity_blockers = [
        f"{node_id} requires a fresh worker. Resume with an updated capacity observation when a worker slot is available."
        for node_id in candidates
        if node_id in fresh_required and node_id != failed_id and node_id not in workers and not free_workers
    ]
    return {
        "capacity_state": capacity_state,
        "capacity_blockers": capacity_blockers,
        "coordinator_node_id": coordinator_id,
        "worker_node_ids": workers,
        "worker_requirements": worker_requirements,
        "reserved_node_ids": reservations,
        "deferred_node_ids": [node_id for node_id in ready_ids if node_id not in selected],
        "preflight_blocked_nodes": preflight_blocked,
        "creation_failure": failure,
        "creation_failure_action": action,
        "creation_failure_blockers": creation_blockers,
        "retry_after_seconds": 30 if action == "bounded-retry" else 0,
    }
