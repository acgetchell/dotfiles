"""One evidence-bound final correction within a repair's affected verification."""

import re
from pathlib import Path
from typing import Any

from review_graph_control import read_control_document
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_results import parse_json_value


def repair_origin(result: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    """Bind repair issuance to the run's existing external, immutable control store."""
    root = Path(result["new_plan"]["review_lifecycle"]["run_control"]["identity"]["path"]).parent
    epoch = result["repair_epoch"]
    plan_digest = digest_json(result["new_plan"])
    suffix = ".verification" if epoch.get("verification_followup") else "-" + plan_digest[7:23]
    return root / f"repair-{epoch['ordinal']:03d}{suffix}.json", {
        "plan_digest": plan_digest,
        "capture_digest": digest_json(result["capture"]),
        "repair_epoch": epoch,
    }


def verify_followup_origin(document: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Bind the current plan and footprint to an immutable, ordinary repair result."""
    reference = request["previous_repair"]
    path = Path(reference["path"])
    repository = Path(document["previous_capture"]["repository_root"])
    if not path.is_absolute() or path.resolve() != path or path.is_relative_to(repository) or not path.is_file():
        msg = "verification_followup.previous_repair requires an external regular immutable repair result"
        raise ValueError(msg)
    content = path.read_bytes()
    if digest_bytes(content) != reference["digest"]:
        msg = "verification_followup.previous_repair digest differs from retained bytes"
        raise ValueError(msg)
    previous = parse_json_value(content)
    if not isinstance(previous, dict) or not isinstance(previous.get("repair_epoch"), dict):
        msg = "verification_followup.previous_repair must contain a complete repair result object"
        raise TypeError(msg)
    epoch = previous["repair_epoch"]
    if (
        previous.get("status") != "advanced"
        or previous.get("new_plan") != document["plan"]
        or previous.get("capture") != document["previous_capture"]
        or epoch.get("verification_followup")
        or type(epoch.get("ordinal")) is not int
        or epoch["ordinal"] != document["plan"]["review_lifecycle"]["repairs_completed"]
    ):
        msg = "verification_followup requires the immediately prior ordinary repair; one follow-up is permitted per batch"
        raise ValueError(msg)
    origin_path, expected = repair_origin(previous)
    if canonical_json(read_control_document(origin_path)) != canonical_json(expected):
        msg = "verification_followup.previous_repair differs from its runtime-issued repair origin"
        raise ValueError(msg)
    if not request["reason"].strip():
        msg = "verification_followup.reason must explain the confirmed affected-verification defect"
        raise ValueError(msg)
    return previous


def _source_diagnostic(previous: dict[str, Any], record: dict[str, Any]) -> list[str]:
    """An early unit stops on its first failure, so only one execution can supply a diagnostic."""
    if record["node_id"] not in previous["new_plan"]["pre_review_validation_nodes"] or record.get("failure_kind") != "source" or record["status"] != "failed":
        return []
    bounds = previous["capture"]["captured_path_line_bounds"]
    for execution in record["executions"]:
        if execution["result"] != "failed":
            continue
        match = re.fullmatch(r"([^:\r\n]+):([1-9]\d{0,8})(?::[1-9]\d*)?: \S.*", execution["evidence"])
        if not match or not execution.get("working_directory"):
            continue
        root = Path(previous["capture"]["repository_root"])
        path = (root / execution["working_directory"] / match[1]).resolve()
        if not path.is_relative_to(root):
            continue
        relative = path.relative_to(root).as_posix()
        if relative in previous["repair_epoch"]["changed_paths"] and int(match[2]) <= bounds.get(relative, 0):
            return [relative]
    return []


def verify_followup_finding(previous: dict[str, Any], request: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    """Require a new finding in an already repaired path; historical findings cannot reopen work."""
    record = next((item for item in records if item["evidence_id"] == request["finding_evidence_id"]), None)
    footprint = set(previous["repair_epoch"]["changed_paths"])
    state = [previous["capture"][key] for key in ("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint")]
    if record is not None and record.get("observed_source_state") == state:
        if record["mode"] == "validation" and (paths := _source_diagnostic(previous, record)):
            return paths
        if (
            record["mode"] in {"audit", "independent-review"}
            and record["status"] == "completed"
            and any(finding["location"].split(":", 1)[0] in footprint and not finding.get("source_findings") for finding in record.get("findings", []))
        ):
            return list(previous["repair_epoch"]["changed_paths"])
    msg = "verification_followup.finding_evidence_id requires current completed review evidence or an early source diagnostic in an already repaired path"
    raise ValueError(msg)
