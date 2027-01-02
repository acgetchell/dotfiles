"""Exercise the current planner and publication protocol on a shared benchmark fixture."""

import io
import json
import time
from contextlib import redirect_stdout
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import review_graph_runtime as runtime
from review_graph_independent import CHECK_LABELS
from review_graph_integrity import digest_bytes
from review_graph_plan import (
    DEFAULT_ROUTING_CATALOG,
    ValidationRequirement,
    expand_compact_routing,
    independent_nodes_from_routing,
    load_routing_catalog,
    plan_graph,
    review_requirements_from_routing,
    synthesis_nodes_from_routing,
    validate_routing_ledger,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from review_graph_plan import GraphPlan


def prepare_benchmark_fixture(root: Path, *, scale: int = 1) -> tuple[dict[str, Any], Callable[[], GraphPlan]]:
    """Write the fixture under root and return a dispatch request and a callable that reruns its planner.

    Reusing the callable measures planning without rewriting the source files.
    """
    if scale < 1:
        msg = "fixture scale must be positive"
        raise ValueError(msg)
    root = root.resolve()
    python_paths = [f"src/module_{index}.py" for index in range(6 * scale)] + ["scripts/check.py", "tests/test_check.py"]
    doc_paths = ["README.md", *(f"docs/topic_{index}.md" for index in range(7 * scale))]
    files = {path: f'"""Benchmark source {path}."""\n\ndef normalize(value):\n    return int(value)\n' for path in python_paths}
    files.update({path: f"# {path}\n\nScientific fixture contract: integer input, deterministic output.\n" for path in doc_paths})
    files.update({"justfile": "check:\n    uv run pytest\n", "pyproject.toml": '[project]\nname = "review-benchmark"\nversion = "0.1.0"\n'})
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    identity = digest_bytes(json.dumps(files, sort_keys=True).encode())
    state = [identity, identity, identity]
    surfaces = {
        "repo.tooling": ["justfile", "pyproject.toml", *doc_paths],
        "docs.repository": doc_paths,
        "docs.scientific-software": doc_paths,
        **{f"python.{lens}": python_paths for lens in ("build", "cli", "parse", "scientific", "support-scripts", "tests")},
    }
    validations = tuple(
        ValidationRequirement(
            requirement_id=name,
            captured_paths=tuple(files),
            source_state=(identity, identity, identity),
            commands=(command,) if command is not None else (),
            working_directories=(str(root),) if command is not None else (),
            environment="benchmark host",
            toolchain="fixture",
            features=(),
            platform="hosted matrix" if command is None else "current host",
            artifact_owner="repository",
            mutation_lock="serial",
            baseline=index == 0,
            canonical_recipe=command,
            planning_blocker="No hosted commit for staged bytes" if command is None else None,
        )
        for index, (name, command) in enumerate((("baseline", "just check"), ("policy", "just ci"), ("hosted", None)))
    )
    document = {
        "repository_root": str(root),
        "captured_paths": list(files),
        "captured_path_line_bounds": {path: len(content.splitlines()) for path, content in files.items()},
        "source_state": state,
        "concrete_change_target": True,
        "change_target": f"synthetic staged whole-repository {len(files)}-file change",
        "consulted_routers": ["review-graph", "python-review-orchestrator", "docs-review-orchestrator"],
        "execution_profile": "grouped",
        "scope_mode": "staged-only",
        "release_readiness": False,
        "routing_overrides": [
            {
                "catalog_id": catalog_id,
                "disposition": "selected",
                "reason": "fixture exercises this contract",
                "applicability_evidence": ["bounded Python/tooling/scientific docs fixture"],
                "review_surface": paths,
                "owners": [catalog_id.split(".")[0]],
            }
            for catalog_id, paths in surfaces.items()
        ],
    }
    document["routing_overrides"].append(
        {
            "catalog_id": "python.style",
            "disposition": "selected",
            "reason": "Review the names and callable documentation in the fixture's Python modules, script, and test",
            "applicability_evidence": ["Each Python file defines normalize(value) with an undocumented conversion to int"],
            "review_surface": python_paths,
            "owners": ["python"],
        }
    )
    document["routing_overrides"].extend(
        {"catalog_id": catalog_id, "disposition": "not-applicable", "reason": reason, "applicability_evidence": [reason]}
        for catalog_id, reason in (
            ("python.api-design", "Synthetic fixture helpers have no material public or cross-module caller contract"),
            ("python.errors", "The fixture delegates conversion to int without changing its errors or adding recovery"),
            ("python.runtime", "The parsing audit covers the entire normalize function, with no additional runtime behavior"),
            ("python.simplification", "Repeated modules are intentional benchmark scaling payload; no pruning or suite reduction is requested"),
            ("docs.citations", "Fixture contains no citations or bibliography"),
            ("docs.rust-api", "Fixture contains no Rust APIs"),
            ("docs.scientific-crate", "Fixture is a Python package with no Cargo/release metadata"),
        )
    )
    # The in-memory planner supports synthetic identities without creating a Git
    # fixture. Production capture and line-bound verification remain untouched.
    catalog = load_routing_catalog(DEFAULT_ROUTING_CATALOG)
    decisions = expand_compact_routing(
        catalog,
        consulted_routers=document["consulted_routers"],
        captured_paths=list(files),
        overrides=document["routing_overrides"],
        change_target=document["change_target"],
    )
    build_plan = partial(
        plan_graph,
        review_requirements_from_routing(catalog, decisions),
        validations,
        synthesis_nodes_from_routing(catalog, decisions),
        additional_nodes=independent_nodes_from_routing(catalog, decisions, change_target=document["change_target"]),
        routing_assessment=validate_routing_ledger(catalog, decisions, consulted_routers=document["consulted_routers"]),
        routing_decisions=decisions,
        captured_path_line_bounds=tuple(document["captured_path_line_bounds"].items()),
        repository_root=root,
        capture={"capture_mode": "staged"},
    )
    dispatch = {
        "plan": json.loads(json.dumps(asdict(build_plan()))),
        "source_state": state,
        "repository_root": str(root),
        "authorization": "review-only",
        "state_verification_command": "synthetic-fixture-identity",
        "concurrent_worker_limit": 4,
    }
    return dispatch, build_plan


def benchmark_fixture(root: Path, *, scale: int = 1) -> dict[str, Any]:
    """Write the mixed-language fixture and return the request accepted by materialize-dispatches."""
    dispatch, _build_plan = prepare_benchmark_fixture(root, scale=scale)
    return dispatch


def _payload(entry: dict[str, Any], ordinal: int) -> dict[str, Any]:
    """Build a completed audit payload for a seeded finding or a no-findings payload for the remaining workers."""
    findings = (
        [
            {
                "severity": "P2",
                "location": entry["dispatch"]["owned_paths"][0] + ":1",
                "summary": f"Seeded regression {ordinal}",
                "evidence": "Synthetic transcript for publication preservation, not a model-discovered defect.",
                "remediation": "Preserve this finding verbatim.",
            }
        ]
        if ordinal < 4
        else []
    )
    return {
        "changes": [],
        "command_policy_attested": True,
        "commands_executed": [],
        "files_inspected": entry["dispatch"]["owned_paths"],
        "findings": findings,
        "handoffs": [],
        "limitations": [],
        "nearby_contract_owners": list(entry["dispatch"].get("required_read_paths", [])),
        "scope_limitations": [],
        "status": "completed" if findings else "no-findings",
        "validation_requirements": [],
    }


def _read_worker_sources(entries: list[dict[str, Any]], repository: Path) -> dict[str, int]:
    """Read the assigned sources and count repeated reads, packet bytes, and navigation overhead across audit workers."""
    reads: list[str] = []
    source_bytes = packet_bytes = navigation_read_bytes = 0
    for entry in entries:
        dispatch = entry["dispatch"]
        if dispatch.get("mode") not in {"audit", "independent-review"}:
            continue
        packet: dict[str, Any] = {}
        shared = dispatch.get("shared_inspection_evidence", {})
        if "source_packet_path" in shared:
            content = Path(shared["source_packet_path"]).read_bytes()
            if digest_bytes(content) != shared["source_packet_digest"]:
                msg = "source packet digest mismatch"
                raise ValueError(msg)
            packet_bytes += len(content)
            document = json.loads(content)
            navigation_read_bytes += document.get("budget", {}).get("navigation_bytes", 0)
            packet = {item["path"]: item for item in document["excerpts"]}
        for path in dispatch["owned_paths"]:
            excerpt = packet.get(path)
            if excerpt and excerpt["complete"] and digest_bytes(excerpt["text"].encode()) == excerpt["content_digest"]:
                continue
            content = (repository / path).read_bytes()
            reads.append(path)
            source_bytes += len(content)
    return {
        "source_file_reads": len(reads),
        "repeated_source_file_reads": len(reads) - len(set(reads)),
        "source_bytes_read": source_bytes,
        "packet_bytes_read": packet_bytes,
        "navigation_bytes_read": navigation_read_bytes,
    }


def _independent_replay(entry: dict[str, Any], state: list[str]) -> dict[str, int]:
    """Publish and compile the independent review payload."""
    dispatch = {**entry["dispatch"], "before_state": state, "after_state": state}
    payload = {
        "status": "no-findings",
        "files_inspected": dispatch["planned_paths"],
        "nearby_contract_owners": list(dispatch.get("required_read_paths", [])),
        "branches": "Synthetic whole-repository staged fixture.",
        "boundary_cases": "Static integer conversion, recipe and documentation inspection only.",
        "tests": "Scripted fixture transcript; no tests executed.",
        "findings": [],
        "no_finding_evidence": [],
        "handoffs": [],
        "before_state": state,
        "after_state": state,
        "source_mutated": False,
        "git_mutated": False,
        "command_policy_attested": True,
        "commands_executed": [],
        "limitations": [],
        "adversarial_checks": [
            {
                "check_id": key,
                "evidence": "Fixture contains only integer conversion, static recipes and prose; no fallback or asynchronous branches.",
                "inspected_paths": dispatch["planned_paths"],
            }
            for key, label in CHECK_LABELS.items()
            if label in dispatch["adversarial_checks"]
        ],
    }
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(payload).encode()
    receipt = runtime.publish_worker_payload_bytes(contract, content)
    _verify_publication(receipt, entry, content)
    native, metadata = runtime.compile_independent_payload({"dispatch": dispatch, "payload": payload})
    Path(entry["artifact_path"]).write_bytes(native)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
    return {"publication_attempts": 1, "formatting_only_retries": 0, "coordinator_api_operations": 2}


def _verify_publication(receipt: dict[str, Any], entry: dict[str, Any], content: bytes) -> None:
    """Check that the receipt identifies the dispatch destination and the exact bytes that reached disk."""
    path = Path(entry["worker_payload_path"])
    if receipt.get("worker_payload_digest") != digest_bytes(content) or receipt.get("worker_payload_path") != str(path.resolve()):
        msg = "benchmark publication receipt does not match the payload digest or dispatch path"
        raise ValueError(msg)
    if path.read_bytes() != content:
        msg = "benchmark publication changed payload bytes"
        raise ValueError(msg)


def _validation_identity_metrics(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Count inline execution identities by occurrence and shared identity files by distinct path."""
    embedded: list[bytes] = []
    sidecars: dict[str, int] = {}
    for entry in entries:
        for record in entry["dispatch"].get("command_policy", {}).get("planned_validation_units", []):
            if "execution_identity" in record:
                embedded.append(json.dumps(record["execution_identity"], sort_keys=True, separators=(",", ":")).encode())
            path = record["execution_identity_reference"]["path"]
            sidecars[path] = Path(path).stat().st_size
    return {
        "embedded_validation_identity_bytes": sum(map(len, embedded)),
        "repeated_validation_identity_bytes": sum(map(len, embedded)) - sum(map(len, set(embedded))),
        "shared_validation_identity_bytes": sum(sidecars.values()),
    }


def _partition_payload(entry: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Replay the optional shape only when the runtime exposes it to workers."""
    if "coverage_units" not in entry["dispatch"]["payload_schema"].get("optional_shapes", {}):
        return False
    payload["coverage_units"] = [
        {
            "unit_id": "scripted-contract",
            "owned_paths": payload["files_inspected"],
            "dependency_paths": payload["nearby_contract_owners"],
            "dependency_uncertainty": "",
            "finding_indices": list(range(1, len(payload["findings"]) + 1)),
        }
    ]
    return True


def _verified_findings(metadata: dict[str, Any], content: bytes) -> list[dict[str, Any]]:
    """Compare each compiled field against the unmodified seed bytes."""
    compiled = metadata["normalized_record"]["findings"]
    seeds = json.loads(content)["findings"]
    if len(compiled) != len(seeds) or any(any(finding.get(key) != value for key, value in seed.items()) for finding, seed in zip(compiled, seeds, strict=True)):
        msg = "benchmark changed the seeded findings during compilation"
        raise ValueError(msg)
    return compiled


def replay_trial(document: dict[str, Any], store: Path) -> dict[str, Any]:
    """Replay the fixture with the current runtime and return the benchmark manifest.

    Use a fresh store for each trial. Dispatch input and output JSON go beside
    it, while worker artifacts and benchmark-manifest.json go inside it.
    """
    started = time.perf_counter()
    input_path = store.with_name(store.name + ".input.json")
    output_path = store.with_name(store.name + ".output.json")
    input_path.write_text(json.dumps({**document, "artifact_store": str(store)}), encoding="utf-8")
    with redirect_stdout(io.StringIO()) as stdout:
        result = runtime.main(["materialize-dispatches", "--input", str(input_path), "--output", str(output_path)])
    if result != 0:
        msg = "benchmark materialization CLI failed"
        raise ValueError(msg)
    dispatches = json.loads(output_path.read_bytes())
    cli_bytes = len(stdout.getvalue().encode())
    materialize_seconds = time.perf_counter() - started
    entries = dispatches["dispatches"]
    read_started = time.perf_counter()
    reads = _read_worker_sources(entries, Path(document["repository_root"]))
    read_seconds = time.perf_counter() - read_started
    findings: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    partitioned_workers = 0
    operations = 1  # Materialization, followed by actual review/persist/compile API calls.
    publish_started = time.perf_counter()
    for ordinal, entry in enumerate(item for item in entries if item["dispatch"].get("mode") == "audit"):
        payload = _payload(entry, ordinal)
        partitioned_workers += _partition_payload(entry, payload)
        content = json.dumps(payload).encode()
        contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
        receipt = runtime.publish_worker_payload_bytes(contract, content)
        operations += 1
        _verify_publication(receipt, entry, content)
        receipts.append(receipt)
        dispatch = {**entry["dispatch"], "before_state": document["source_state"], "after_state": document["source_state"]}
        native, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
        if Path(entry["worker_payload_path"]).read_bytes() != content or metadata["evidence"]["status"] != payload["status"]:
            msg = "benchmark publication changed payload bytes or status"
            raise ValueError(msg)
        Path(entry["artifact_path"]).write_bytes(native)
        Path(entry["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
        findings.extend(_verified_findings(metadata, content))
        operations += 1
    independent = [item for item in entries if item["dispatch"].get("mode") == "independent-review"]
    if len(independent) != 1 or "shared_inspection_evidence" in independent[0]["dispatch"]:
        msg = "benchmark must preserve one conclusion-blind independent dispatch"
        raise ValueError(msg)
    independent_replay = _independent_replay(independent[0], document["source_state"])
    manifest = {
        "dispatches": dispatches,
        "receipts": receipts,
        "findings": findings,
        "metrics": {
            "default_cli_output_bytes": cli_bytes,
            "full_result_bytes": output_path.stat().st_size,
            "coordinator_result_bytes": cli_bytes,
            "per_worker_input_bytes": {item["node_id"]: Path(item["worker_input_path"]).stat().st_size for item in entries},
            **_validation_identity_metrics(entries),
            "independent_protocol_replay": independent_replay,
            "optional_coverage_protocol_replay": {
                "partitioned_workers": partitioned_workers,
                "publication_attempts": len(receipts),
                "formatting_only_retries": 0,
            },
            "worker_input_bytes": sum(Path(item["worker_input_path"]).stat().st_size for item in entries),
            "worker_execution_bytes": sum(Path(item["worker_execution_path"]).stat().st_size for item in entries),
            "execution_instruction_bytes": sum(len(json.loads(Path(item["worker_execution_path"]).read_bytes())["instructions"].encode()) for item in entries),
            "worker_prompt_bytes": sum(len(item["worker_prompt"].encode()) for item in entries),
            "scripted_reads": reads,
            "coordinator_api_operations": operations + independent_replay["coordinator_api_operations"],
            "projected_publication_cli_invocations": len(entries),
            "materialize_seconds": materialize_seconds,
            "scripted_read_seconds": read_seconds,
            "publication_and_compile_seconds": time.perf_counter() - publish_started,
            "total_seconds": time.perf_counter() - started,
            "model_review_seconds": None,
            "model_assisted_publication_steps": None,
            "model_assisted_recovery_steps": None,
            "provider_tokens": None,
            "provider_cost": None,
        },
    }
    (store / "benchmark-manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest
