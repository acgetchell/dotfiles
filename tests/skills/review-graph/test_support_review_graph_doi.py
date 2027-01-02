"""Citation captures and DOI verification fixtures for review-graph tests."""

import base64
import json
from copy import deepcopy
from typing import TYPE_CHECKING, Any
lazy from pathlib import Path

from review_graph_citations import DoiPlan, DoiRequest
from review_graph_doi import _bound_plan, accepted_doi_inputs
from review_graph_reuse import SNAPSHOT_FORMAT, regular_file_fingerprint, snapshot_fingerprint, source_snapshot
from review_graph_runtime import JournalEventRequest, append_journal_event, compile_validation
from test_support_review_graph import _fixture_receipts, _sparse_plan_document
from test_support_review_graph_integrity import fixture_digest

from validate_reference_dois import SoftwareCitation, extract_entries, validate_entry

if TYPE_CHECKING:
    from review_graph_doi import AcceptedDoiInputs

CFF_CONTENT = b"""title: 'Project: Scientific software'
doi: 10.5281/zenodo.123
date-released: 2026-01-01
authors:
  - family-names: Getchell
"""


README_CONTENT = b"Project documentation\n\nDOI: https://doi.org/10.5281/zenodo.123\n"


def _validator_document(entry: dict[str, Any], lifecycle: dict[str, Any], record: dict[str, Any], *, capture: dict[str, Any] | None = None) -> dict[str, Any]:
    """Describe the observed report independently of the timer receipt."""
    dispatch: dict[str, Any] = {
        **entry["dispatch"],
        "before_state": lifecycle["source_state"],
        "after_state": lifecycle["source_state"],
        "source_capture": capture if capture is not None else _source_capture(Path(record["executions"][0]["working_directory"])),
        "workspace_before": [],
        "workspace_after": [
            {"path": artifact["path"], "digest": artifact["artifact_digest"], "snapshot_mode": "content-sha256-v1", "status": "outside-repository"}
            for artifact in record["artifacts"]
        ],
    }
    for artifact in dispatch["validation_unit"]["allowed_artifacts"]:
        if not Path(artifact["path"]).exists():
            dispatch["workspace_after"].append(
                {"path": artifact["path"], "digest": fixture_digest(b"absent"), "snapshot_mode": "absent-v1", "exists": False, "status": "outside-repository"}
            )
    payload = {key: record[key] for key in ("status", "executions", "artifacts", "failure_kind") if key in record}
    return {"dispatch": dispatch, "payload": {**payload, "schema_version": 4, "limitations": []}}


def _compile_validator(
    entry: dict[str, Any], lifecycle: dict[str, Any], journal: Path, record: dict[str, Any], *, capture: dict[str, Any] | None = None
) -> dict[str, str]:
    """Compile the worker result and register its evidence as accepted in the journal."""
    document = _validator_document(entry, lifecycle, record, capture=capture)
    dispatch = document["dispatch"]
    _fixture_receipts(entry, record)
    content, metadata = compile_validation(document)
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    source: dict[str, str] = {key: entry[key] for key in ("artifact_path", "metadata_path")}
    append_journal_event(journal, lifecycle, JournalEventRequest(entry["node_id"], "accepted", source=source))
    if capture is not None and record["artifacts"]:
        assert "captured_doi_inputs" in metadata["normalized_record"]
    assert metadata["source_capture"] == dispatch["source_capture"]
    return source


def _source_capture(root: Path, cff: bytes = CFF_CONTENT) -> dict[str, Any]:
    """Build a source capture whose stored fingerprint matches its fixture contents."""
    capture = {
        "repository_state_format": SNAPSHOT_FORMAT,
        "repository_root": str(root),
        "capture_mode": "baseline",
        "head": "fixture",
        "branch": "main",
        "base_ref": None,
        "merge_base": None,
        "requested_paths": [],
        "captured_scope_paths": ["CITATION.cff"],
        "scope_fingerprint": "a" * 64,
        "captured_worktree_fingerprint": "b" * 64,
        "repository_state_fingerprint": "pending",
        "index_fingerprint": "c" * 64,
        "repository_path_fingerprints": {
            "CITATION.cff": regular_file_fingerprint("CITATION.cff", cff),
            "README.md": regular_file_fingerprint("README.md", README_CONTENT),
        },
        "repository_symlink_paths": [],
        "repository_selection_paths": ["CITATION.cff", "README.md"],
    }
    capture["repository_state_fingerprint"] = snapshot_fingerprint(capture)
    return capture


def _observed_row(source: dict[str, Any], line: int, metadata: dict[str, Any] | OSError) -> dict[str, Any]:
    """Obtain the actual checker outcome for one offline observation on the given source line."""

    def resolve(*_: object) -> dict[str, Any]:
        if isinstance(metadata, OSError):
            raise metadata
        return metadata

    (entry,) = (entry for entry in extract_entries(base64.b64decode(source["content_base64"]).decode()) if entry.line == line)
    return {**validate_entry(entry, 1, resolve).to_json_object(), "source": source}


def _report_fixture_rows(path: Path) -> list[dict[str, Any]]:
    """Unpack the current report so tests can vary one observed occurrence."""
    document = json.loads(path.read_bytes())
    for row in document["results"]:
        for name in ("source", "canonical_software"):
            ref = row.get(name)
            if isinstance(ref, dict) and ref.get("digest") in document["captures"]:
                ref["content_base64"] = document["captures"][ref["digest"]]
    return document["results"]


def _save_report(path: Path, document: list[dict[str, Any]] | dict[str, Any]) -> dict[str, Any]:
    """Write the DOI report and return an artifact declaration bound to its exact bytes."""
    if isinstance(document, list):
        captures = {}
        rows = deepcopy(document)
        for row in rows:
            for name in ("source", "canonical_software"):
                ref = row.get(name)
                if isinstance(ref, dict) and "content_base64" in ref and "digest" in ref:
                    captures[ref["digest"]] = ref.pop("content_base64")
        document = {"format": "doi-report-v2", "captures": captures, "results": rows}
    content = json.dumps(document).encode()
    path.write_bytes(content)
    return {
        "path": str(path),
        "kind": "report",
        "repository_status": "outside-repository",
        "artifact_digest_mode": "content-sha256-v1",
        "artifact_digest": fixture_digest(content),
    }


def _bind_plan(record: dict[str, Any], source: dict[str, Any], report: Path, *, cff: bytes | None = None, index: int = 0) -> None:
    """Derive expected occurrences from source bytes before exercising report verification."""
    entries = extract_entries(base64.b64decode(source["content_base64"]).decode())
    if not entries:
        # A deliberately broken reference no longer resolves. Preserve its original plan.
        return
    request = DoiRequest(source["path"], str(Path(source["path"]).with_name("CITATION.cff")) if cff is not None else None, str(report))
    plan = DoiPlan(request, source["digest"], fixture_digest(cff) if cff is not None else None, tuple((e.doi.identity, e.line) for e in entries))
    execution = record["executions"][index]
    plans = record.setdefault("doi_plans", {})
    plans.pop(execution.get("command"), None)
    plans[plan.operation_id] = plan.to_document()
    execution["command"] = plan.operation_id


def _accept_report(record: dict[str, Any], capture: dict[str, Any], index: int = 0) -> AcceptedDoiInputs:
    """Use one fixture execution and its original receipt as the production acceptance input."""
    execution = record["executions"][index]
    plan = _bound_plan(record, execution)
    single = {**record, "executions": [execution], "status": execution["result"]}
    return accepted_doi_inputs(single, source_snapshot(capture), plan, record["artifacts"][index]["artifact_digest"])


def _validation_record(path: Path, rows: list[dict[str, Any]], capture: dict[str, Any], *, status: str = "failed", cff: bytes | None = None) -> dict[str, Any]:
    """Write the requested report once and bind its execution to the actual captured source."""
    name = path.stem
    source = rows[0]["source"]
    artifact = _save_report(path, rows)
    record: dict[str, Any] = {
        "record_type": "validation",
        "evidence_id": f"validation:{name}",
        "node_id": name,
        "status": status,
        "requirement_ids": [name],
        "observed_source_state": list(source_snapshot(capture).source_state),
        "captured_doi_inputs": {source["path"]: source["digest"]},
        "artifacts": [artifact],
        "executions": [
            {
                "working_directory": str(path.parent),
                "result": status,
                "exit_code": 0 if status == "passed" else 1,
                "elapsed": "0.1s",
                "executor": "fixture",
                "evidence": "DOI metadata report",
                "artifact_paths": [artifact["path"]],
            }
        ],
    }
    _bind_plan(record, source, path, cff=cff)
    return record


def _software_row(root: Path, source: dict[str, Any], *, verified: bool) -> dict[str, Any]:
    """Resolve the software entry with the optional CFF file only when the case calls for it."""
    (entry,) = extract_entries(README_CONTENT.decode())
    metadata = {"DOI": "10.5281/zenodo.123", "title": "Project: Scientific software", "author": [{"family": "Getchell"}], "issued": {"date-parts": [[2026]]}}
    citation = SoftwareCitation.from_bytes(root / "CITATION.cff", CFF_CONTENT) if verified else None
    result = validate_entry(entry, 1, lambda *_: metadata, citation=citation)
    row: dict[str, Any] = {**result.to_json_object(), "source": source}
    if citation is not None:
        row["canonical_software"]["content_base64"] = base64.b64encode(citation.content).decode("ascii")
    return row


def _fixture(tmp_path: Path, *, store: Path | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Create the original and verification records plus the resolution that links their reports."""
    store = store or tmp_path
    content = README_CONTENT
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode("ascii")}
    capture = _source_capture(tmp_path)
    original = _validation_record(store / "original.json", [_software_row(tmp_path, source, verified=False)], capture)
    verified = _validation_record(store / "verified.json", [_software_row(tmp_path, source, verified=True)], capture, status="passed", cff=CFF_CONTENT)
    verified.update(_accept_report(verified, capture))
    resolution = {
        "reason": "Canonical software identity independently checked on the same source.",
        "checks": [
            {
                "execution_index": 0,
                "original_report": str(store / "original.json"),
                "verification_evidence_id": verified["evidence_id"],
                "verification_execution_index": 0,
                "verification_report": str(store / "verified.json"),
            }
        ],
    }
    return original, verified, resolution


def _requirement(record: dict[str, Any], *, baseline: bool) -> dict[str, Any]:
    """Translate a DOI execution record into a validation requirement with declared report paths."""
    execution = record["executions"][0]
    plan = record.get("doi_plans", {}).get(execution["command"])
    requirement = {
        **_sparse_plan_document()["validation_requirements"][0],
        "baseline": baseline,
        "canonical_recipe": None,
        "requirement_id": record["requirement_ids"][0],
        "source_state": record["observed_source_state"],
        "commands": [] if plan else [execution["command"]],
        "working_directories": [execution["working_directory"]],
        "requires_isolation": True,
        "isolation_root": execution["working_directory"],
        "expected_workspace_effects": [],
        "allowed_artifacts": [
            {"path": artifact["path"], "kind": artifact["kind"], "repository_status": "outside-repository"} for artifact in record["artifacts"]
        ],
    }
    if plan:
        requirement["doi_plan"] = DoiPlan.from_document(plan)
    return requirement
