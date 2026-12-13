"""Citation captures and DOI verification fixtures for review-graph tests."""

import base64
import json
from copy import deepcopy
from typing import Any
lazy from pathlib import Path

from review_graph_doi import captured_software_inputs
from review_graph_reuse import SNAPSHOT_FORMAT, regular_file_fingerprint, snapshot_fingerprint, source_snapshot
from review_graph_runtime import JournalEventRequest, append_journal_event, compile_validation
from test_support_review_graph import _sparse_plan_document
from test_support_review_graph_integrity import fixture_digest

CFF_CONTENT = b"""title: 'Project: Scientific software'
doi: 10.5281/zenodo.123
date-released: 2026-01-01
authors:
  - family-names: Getchell
"""


README_CONTENT = b"Project documentation\n\nDOI: https://doi.org/10.5281/zenodo.123\n"


def _compile_validator(
    entry: dict[str, Any], lifecycle: dict[str, Any], journal: Path, record: dict[str, Any], *, capture: dict[str, Any] | None = None
) -> dict[str, str]:
    """Compile the validator's result and register its evidence as accepted in the journal."""
    dispatch = {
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
    content, metadata = compile_validation(
        {"dispatch": dispatch, "payload": {key: record[key] for key in ("status", "executions", "artifacts")} | {"schema_version": 4, "limitations": []}}
    )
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


def _fixture(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Create the original and verification records plus the resolution that links their reports."""
    content = README_CONTENT
    source = {"path": str(tmp_path / "README.md"), "digest": fixture_digest(content), "content_base64": base64.b64encode(content).decode("ascii")}
    row = {
        "doi": "10.5281/zenodo.123",
        "line": 3,
        "status": "INSUFFICIENT_CONTEXT",
        "resolved_title": "Project: Scientific software",
        "resolved_year": "2026",
        "resolved_authors": ["Getchell"],
        "resolved_container": None,
        "source": source,
    }
    canonical = {
        "path": str(tmp_path / "CITATION.cff"),
        "digest": fixture_digest(CFF_CONTENT),
        "content_base64": base64.b64encode(CFF_CONTENT).decode("ascii"),
        "doi": row["doi"],
        "title": row["resolved_title"],
        "authors": row["resolved_authors"],
        "year": row["resolved_year"],
    }
    records: list[dict[str, Any]] = []
    for name, status, report_row in (
        ("original", "failed", row),
        ("verified", "passed", {**row, "status": "OK", "local_status": "INSUFFICIENT_CONTEXT", "canonical_software": canonical}),
    ):
        artifact = _save_report(tmp_path / f"{name}.json", [report_row])
        command = "uv run validate_reference_dois.py README.md --json"
        if name == "verified":
            command += " --citation-cff CITATION.cff"
        records.append(
            {
                "record_type": "validation",
                "evidence_id": f"validation:{name}",
                "node_id": name,
                "status": status,
                "requirement_ids": [name],
                "observed_source_state": list(source_snapshot(_source_capture(tmp_path)).source_state),
                "captured_doi_inputs": {source["path"]: source["digest"]},
                "artifacts": [artifact],
                "executions": [
                    {
                        "command": command,
                        "working_directory": str(tmp_path),
                        "result": status,
                        "exit_code": 1 if name == "original" else 0,
                        "elapsed": "0.1s",
                        "executor": "fixture",
                        "evidence": "DOI metadata report",
                        "artifact_paths": [artifact["path"]],
                    }
                ],
            }
        )
    records[1]["captured_software_inputs"] = captured_software_inputs(records[1], _source_capture(tmp_path))
    resolution = {
        "reason": "Canonical software identity independently checked on the same source.",
        "checks": [
            {
                "execution_index": 0,
                "original_report": str(tmp_path / "original.json"),
                "verification_evidence_id": records[1]["evidence_id"],
                "verification_execution_index": 0,
                "verification_report": str(tmp_path / "verified.json"),
            }
        ],
    }
    return records[0], records[1], resolution


def _requirement(record: dict[str, Any], *, baseline: bool) -> dict[str, Any]:
    """Translate a DOI execution record into a validation requirement with declared report paths."""
    requirement = deepcopy(_sparse_plan_document()["validation_requirements"][0])
    requirement.update(
        {
            "baseline": baseline,
            "canonical_recipe": None,
            "requirement_id": record["requirement_ids"][0],
            "source_state": record["observed_source_state"],
            "commands": [record["executions"][0]["command"]],
            "working_directories": [record["executions"][0]["working_directory"]],
            "requires_isolation": True,
            "isolation_root": record["executions"][0]["working_directory"],
            "expected_workspace_effects": [],
            "allowed_artifacts": [
                {"path": artifact["path"], "kind": artifact["kind"], "repository_status": "outside-repository"} for artifact in record["artifacts"]
            ],
        }
    )
    return requirement
