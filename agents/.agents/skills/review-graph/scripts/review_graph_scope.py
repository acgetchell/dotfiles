"""Policy-backed, per-specialist exclusions remain distinct from missing reads."""

__lazy_modules__ = ("review_graph_citations",)

from pathlib import PurePosixPath
from typing import Any

from review_graph_citations import DoiPlan
from review_graph_coverage import reused_paths

CPP_SOURCE_SUFFIXES = (".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".ixx", ".cppm")


def specialist_inspections(records: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Group source inspection in accepted audit records by the specialist's language."""
    audits: dict[str, set[str]] = {}
    for record in records:
        if record.get("mode") == "audit" and record.get("status") in {"completed", "no-findings"}:
            language = {"rust": "Rust", "cpp": "C++", "python": "Python"}.get(record["skill_id"].partition("-")[0])
            if language is not None:
                audits.setdefault(language, set()).update([*record["files_inspected"], *reused_paths(record.get("coverage_reuse"))])
    return audits


def capture_summary(capture: dict[str, Any], audits: dict[str, set[str]] | None = None) -> dict[str, Any]:
    """Count source files under src directories separately from manifests and validation runs."""
    from capture_scope import selected_path_states  # noqa: PLC0415 - capture also loads the planner.

    selected = set(capture["captured_scope_paths"])
    states = selected_path_states(capture)
    languages = {"Rust": {".rs"}, "Python": {".py", ".pyi"}, "C++": {".h", *CPP_SOURCE_SUFFIXES}}
    present = {path for path, identity in dict(capture["repository_path_fingerprints"]).items() if identity != "absent"}
    inventory = selected | present
    counts: dict[str, dict[str, Any]] = {}
    for language, suffixes in languages.items():
        paths = {path for path in inventory if "src" in PurePosixPath(path).parts[:-1] and PurePosixPath(path).suffix in suffixes}
        if paths:
            counts[language] = {"selected": len(paths & selected), "outside_scope": len(paths - selected)}
            counts[language]["selected_by_state"] = {key: len(paths & group) for key, group in states.items()}
            if audits is not None:
                inspected = paths & selected & audits.get(language, set())
                counts[language]["inspected_by_language_specialist"] = len(inspected)
                counts[language]["inspected_by_state"] = {key: len(inspected & group) for key, group in states.items()}
    return {
        "capture_mode": capture["capture_mode"],
        "base_ref": capture.get("base_ref"),
        "merge_base": capture.get("merge_base"),
        "requested_paths": capture["requested_paths"],
        "selected_path_count": len(selected),
        "selected_by_state": {key: len(group) for key, group in states.items()},
        "src_directory_files": counts,
    }


def scope_exclusions(raw: object) -> tuple[dict[str, str], ...]:
    """Decode explicit classifications without guessing from directory names."""
    if not isinstance(raw, (list, tuple)):
        msg = "review_scope_exclusions must be an array"
        raise TypeError(msg)
    records: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item) != {"catalog_id", "path", "reason", "policy_source"}
            or any(not isinstance(value, str) or not value.strip() for value in item.values())
        ):
            msg = "scope exclusions require catalog_id, path, reason, and policy_source"
            raise ValueError(msg)
        path = PurePosixPath(item["path"])
        if path.is_absolute() or ".." in path.parts or "\\" in item["path"] or ":" in item["path"] or str(path) != item["path"] or str(path) == ".":
            msg = "scope exclusion path must be a concrete portable repository path"
            raise ValueError(msg)
        identity = (item["catalog_id"], item["path"])
        if identity in seen:
            msg = "scope exclusions must be unique per specialist and path"
            raise ValueError(msg)
        seen.add(identity)
        records.append(dict(item))
    return tuple(records)


def excluded_paths(records: tuple[dict[str, str], ...], catalog_ids: tuple[str, ...]) -> set[str]:
    """Select one specialist's exclusions without granting another lens coverage."""
    return {item["path"] for item in records if item["catalog_id"] in catalog_ids}


def _obligation(row: dict[str, Any]) -> dict[str, Any]:
    """Compare normalized requirements apart from identifiers allocated by each worker's planner."""
    if "doi_plan" in row:
        plan = row["doi_plan"]
        return {**row, "doi_plan": (plan if isinstance(plan, DoiPlan) else DoiPlan.from_document(plan)).snapshot}
    return {key: value for key, value in row.items() if key != "handoff_id"}


def validate_partial_obligations(
    context: dict[str, Any] | None, validations: tuple[tuple[str, dict[str, Any]], ...], handoffs: tuple[tuple[str, dict[str, Any]], ...]
) -> None:
    """An inspection continuation cannot silently revise inherited obligations."""
    if context is None or not context.get("partial_audit"):
        return
    for field, records in (("original_validation_requirements", validations), ("original_handoffs", handoffs)):
        current = [_obligation(row) for _, row in records]
        if any(_obligation(row) not in current for row in context[field]):
            msg = "partial audit must preserve original validation requirements and routing handoffs exactly"
            raise ValueError(msg)


def partial_coverage_units(record: dict[str, Any], owned: tuple[str, ...], excluded: set[str]) -> list[dict[str, Any]]:
    """Partition actual completed reads and remaining work on identical inputs."""
    completed = set(record["files_inspected"]) | set(reused_paths(record.get("coverage_reuse")))
    omitted = set(owned) - completed
    limitations = record["scope_limitations"]
    if len(limitations) != len({item["path"] for item in limitations}) or {item["path"] for item in limitations} != omitted:
        msg = "partial audit requires one scope limitation for every omitted owned path"
        raise ValueError(msg)
    if not omitted or not completed or not excluded <= omitted:
        msg = "partial audit requires completed inspection and only omitted paths may be excluded"
        raise ValueError(msg)
    if record["status"] not in {"blocked", "completed"} or record["limitations"] or record.get("unresolved_uncertainties"):
        msg = "partial continuation cannot clear unclassified limitations or unresolved uncertainties"
        raise ValueError(msg)
    dependencies = sorted(set(record["nearby_contract_owners"]))
    units = [
        {
            "unit_id": "completed-inspection",
            "owned_paths": sorted(completed),
            "dependency_paths": dependencies,
            "dependency_uncertainty": "",
            "finding_indices": list(range(1, len(record["findings"]) + 1)),
            "disposition": "reused",
            "reason": "Completed inspection retained on identical inputs.",
        }
    ]
    if remaining := sorted(omitted - excluded):
        units.append(
            {
                "unit_id": "remaining-inspection",
                "owned_paths": remaining,
                "dependency_paths": dependencies,
                "dependency_uncertainty": "",
                "finding_indices": [],
                "disposition": "recheck",
                "reason": "Fresh inspection required for every remaining applicable path.",
            }
        )
    return units
