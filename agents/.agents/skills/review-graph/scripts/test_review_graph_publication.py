"""Worker-visible shapes and publication bindings agree with native compilation."""

import io
import json
import os
import shlex
import shutil
import sys
from argparse import Namespace
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, get_args

import pytest
import review_graph_runtime as runtime
from review_graph_citations import DoiInputs, DoiRequest, ParsedBibliography
from review_graph_integrity import digest_bytes
from review_graph_plan import GraphPlan, ValidationArtifact, plan_from_document
from review_graph_replay import benchmark_fixture
from test_support_review_graph import (
    ROUTING_CATALOG,
    SKILL_ROOT,
    STATE_FIXTURE,
    _compile_timed_fixture,
    _fixture_launches,
    _fixture_receipts,
    _json_plan,
    _late_handoff_replan,
    _publish,
    _run_fixture_launch,
    _run_test_git,
    _sparse_plan_document,
    _worker_input_document,
    _worker_input_fixture,
)
from test_support_review_graph_doi import CFF_CONTENT
from test_support_review_graph_evidence import (
    _accept,
    _compact_audit_payload,
    _compile_materialized_evidence,
    _execution_payload,
    _source_by_node,
    _synthesis_payload,
)
from test_support_review_graph_lifecycle import _compile_repair_fixture_entry, _continuation_fixture, _late_validation_plan, _late_validation_requirement


@pytest.fixture
def dispatch_set(tmp_path: Path) -> dict[str, Any]:
    """Materialize benchmark workers and their publication contracts in a temporary proof directory."""
    document = benchmark_fixture(tmp_path / "repository")
    return runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})


@pytest.mark.parametrize("stage", ["review", "publish", "approved", "lock"])
def test_payload_redirect_preserves_link_and_destination(tmp_path: Path, stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject a substituted output before writing either the review or the submission."""
    _document, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["result_contract"] == "compact-review")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(_compact_audit_payload(entry)).encode()
    target = Path(entry["worker_payload_path"])
    unrelated = target.with_name("unrelated")
    unrelated.write_bytes(b"preserve")
    original = unrelated.stat()
    inventory = set(target.parent.iterdir())
    approval = runtime.review_worker_payload_write(contract, content)["approval_identity"] if stage == "approved" else None
    spelling = "./unrelated"
    lock = runtime._submission_lock

    def redirect_before_lock(worker_input: Path) -> Any:
        target.symlink_to(spelling)
        return lock(worker_input)

    if stage == "lock":
        monkeypatch.setattr(runtime, "_submission_lock", redirect_before_lock)
    else:
        target.symlink_to(spelling)
    if stage == "review":
        with pytest.raises(ValueError, match=r"worker payload.*symlink"):
            runtime.review_worker_payload_write(contract, content)
    else:
        with pytest.raises(ValueError, match=r"worker payload.*symlink"):
            runtime.publish_worker_payload_bytes(contract, content, approval_identity=approval)

    assert set(target.parent.iterdir()) == inventory | {target}
    assert target.is_symlink()
    assert os.readlink(target) == spelling  # noqa: PTH115 - Path.readlink would discard the leading ./.
    assert target.samefile(unrelated)
    assert os.path.samestat(original, unrelated.stat())
    assert unrelated.read_bytes() == b"preserve"


@pytest.fixture(params=[21, 84])
def broad_publication(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[dict[str, Any], bytes]:
    """Provide a serialized audit payload and its dispatch covering at least 125 paths."""
    document = benchmark_fixture(tmp_path / "repository", scale=request.param)
    dispatches = runtime.materialize_dispatches({**document, "artifact_store": str(tmp_path / "proof")})
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["skill_id"] == "python-test-quality")
    assert len(entry["dispatch"]["owned_paths"]) >= 125
    return entry, json.dumps(_compact_audit_payload(entry)).encode()


def _publish_cli(entry: dict[str, Any], content: bytes, monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    """Feed the supplied bytes to the publication CLI through standard input."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(content), encoding="utf-8"))
    return runtime.main(["publish-worker-payload", "--input", entry["worker_payload_contract_path"], *options])


def _doi_repository(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    source = repository / STATE_FIXTURE
    source.parent.mkdir(parents=True)
    source.write_bytes((SKILL_ROOT.parents[2] / STATE_FIXTURE).read_bytes())
    return repository


def _doi_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Propose a new DOI check without the coordinator's artifact declarations."""
    directory = Path(entry["dispatch"]["repository_root"])
    assert directory == Path(entry["worker_payload_path"]).parent.parent / "repository"
    for name in ("REFERENCES.md", "README.md"):
        (directory / name).write_text("DOI: https://doi.org/10.5281/zenodo.123", encoding="utf-8")
    (directory / "CITATION.cff").write_bytes(CFF_CONTENT)
    requirement = {
        "requirement_id": "doi-metadata",
        "owner": "review-validator",
        "reason": "Check cited metadata",
        "working_directory": str(directory),
        "environment": "isolated Python",
        "expected_evidence": "DOI report",
        "dependency_policy": "stop-on-failure",
        "doi_check": {"markdown": "REFERENCES.md"},
    }
    return {**_compact_audit_payload(entry), "publication_inputs": [], "status": "completed", "validation_requirements": [requirement]}


def _doi_submission(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Create an isolated audit dispatch, its publication contract and a fresh DOI request."""
    _, entries = _worker_input_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    return entry, contract, _doi_payload(entry)


def _doi_proposal() -> dict[str, Any]:
    """Leave the complete execution and its reserved output to the planner."""
    proposal = {**_late_validation_plan(), "requirement_id": "doi-metadata", "expected_evidence": "DOI report"}
    for key in ("commands", "working_directories", "isolation_root", "allowed_artifacts"):
        del proposal[key]
    return proposal


def _submission(entry: dict[str, Any], payload: dict[str, Any], path: Path) -> bytes:
    """Record a real file input in the publication ledger and preserve its exact bytes."""
    assert entry["dispatch"]["worker_payload_persistence"]["publish_command"]
    payload.setdefault("publication_inputs", []).append({"operation": "publish", "path": str(path)})
    path.write_bytes(json.dumps(payload).encode())
    return path.read_bytes()


def _write_doi_inputs(directory: Path, inputs: dict[str, str], cff: str | None) -> None:
    (directory / inputs["markdown"]).parent.mkdir(parents=True, exist_ok=True)
    (directory / inputs["markdown"]).write_bytes((directory / "REFERENCES.md").read_bytes())
    if cff is not None:
        (directory / cff).parent.mkdir(parents=True, exist_ok=True)
        (directory / cff).write_bytes(CFF_CONTENT)


def _accept_doi_audit(lifecycle: dict[str, Any], entries: dict[str, Any], paths: dict[str, Path], entry: dict[str, Any], payload: dict[str, Any]) -> None:
    for item in entries["dispatches"]:
        if item == entry:
            _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
        elif item["dispatch"]["mode"] != "synthesis":
            _compile_repair_fixture_entry(item, lifecycle, paths["journal"])


@pytest.mark.parametrize(("cff", "relative"), [(None, True), ("citation files/CITATION.cff", False)])
def test_planner_owns_doi_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cff: str | None, *, relative: bool
) -> None:
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _doi_payload(entry)
    requirement = payload["validation_requirements"][0]
    inputs = {"markdown": "docs/My references.md"}
    if cff is not None:
        inputs["citation_cff"] = cff
    directory = Path(requirement["working_directory"])
    _write_doi_inputs(directory, inputs, cff)
    if relative:
        requirement["working_directory"] = "."
    requirement["doi_check"] = inputs
    original = _submission(entry, payload, tmp_path / "submission.json")
    assert _publish_cli(entry, original, monkeypatch) == 0, capsys.readouterr().err
    target = Path(entry["worker_payload_path"])
    assert target.read_bytes() == original
    _accept_doi_audit(lifecycle, entries, paths, entry, json.loads(original))
    monkeypatch.setattr(ParsedBibliography, "read", lambda *_: pytest.fail("expansion reopened accepted source files"))
    args = Namespace(dispatches=paths["dispatches"], current_capture=paths["current-capture"], journal=paths["journal"])
    pending = runtime.reconcile_validation_requirements(lifecycle, args)
    (request,) = pending["requirements"]
    snapshot = runtime.DoiPlan.from_document(request["requirement"]["doi_plan"])
    reserved = snapshot.request
    assert Path(reserved.report).parent == target.parent
    assert not Path(reserved.report).exists()
    assert reserved.markdown == str(directory / inputs["markdown"])
    assert reserved.citation_cff == (str(directory / cff) if cff is not None else None)
    proposal = _doi_proposal()
    expansion = {**lifecycle, "artifact_store": str(tmp_path / "expanded"), "validation_requirements": [proposal]}
    for override in ({"allowed_artifacts": []}, {"commands": ["other"]}, {"working_directories": [str(tmp_path / "other")]}):
        with pytest.raises(ValueError, match="bound DOI execution"):
            runtime.reconcile_validation_requirements({**expansion, "validation_requirements": [{**proposal, **override}]}, args)
    with pytest.raises(ValueError, match="retained review evidence"):
        runtime.reconcile_validation_requirements(expansion, Namespace(**vars(args), output=Path(reserved.report)))
    assert not Path(expansion["artifact_store"]).exists()
    result = runtime.reconcile_validation_requirements(expansion, Namespace(**vars(args), output=tmp_path / "result.json"))
    assert result["validation_reconciliation"]["blockers"] == []
    assert entry["node_id"] in result["retained_node_ids"]
    units = result["lifecycle_input"]["plan"]["coalesced_validation_units"]
    (unit,) = [unit for unit in units if "doi-metadata" in unit["requirement_ids"]]
    assert unit["commands"] == []
    assert unit["allowed_artifacts"][0]["path"] == reserved.report
    assert unit["doi_plan"] == snapshot.to_document()
    assert unit["doi_plan"]["occurrences"] == [["10.5281/zenodo.123", 1]]
    dispatches = json.loads(Path(result["dispatches_path"]).read_bytes())
    validator = next(item for item in dispatches["dispatches"] if item["node_id"] == unit["node_id"])
    (launch,) = _fixture_launches(validator)
    spec = json.loads(Path(launch["launch"]["path"]).read_bytes())
    assert spec == {"schema_version": 1, "doi_plan": unit["doi_plan"], "working_directory": str(directory)}
    assert (tmp_path / "submission.json").read_bytes() == original
    assert target.read_bytes() == original


@pytest.mark.parametrize(("stage", "name"), [("approval", "REFERENCES.md"), ("publication", "CITATION.cff"), ("unpublished", "REFERENCES.md")])
def test_doi_approval_binds_exact_sources(tmp_path: Path, stage: str, name: str) -> None:
    repository = _doi_repository(tmp_path)
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=repository)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    payload["validation_requirements"][0]["doi_check"]["citation_cff"] = "CITATION.cff"
    content = _submission(entry, payload, tmp_path / "submission.json")
    approval = runtime.review_worker_payload_write(contract, content)["approval_identity"]
    if stage == "publication":
        runtime.publish_worker_payload_bytes(contract, content, approval_identity=approval)
    if stage != "unpublished":
        source = repository / name
        original = source.read_bytes()
        source.write_bytes(original.replace(b".123", b".456") + b"\n")
        assert runtime.review_worker_payload_write(contract, content)["approval_identity"] != approval
    if stage == "approval":
        with pytest.raises(ValueError, match="explicitly approved"):
            runtime.publish_worker_payload_bytes(contract, content, approval_identity=approval)
        assert not Path(entry["worker_payload_path"]).exists()
    else:
        with pytest.raises(ValueError, match="DOI approval"):
            _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
        assert not Path(entry["artifact_path"]).exists()


@pytest.mark.parametrize("field", ["markdown", "citation_cff"])
def test_doi_approval_rejects_inputs_outside_review(tmp_path: Path, field: str) -> None:
    repository = _doi_repository(tmp_path)
    _, entries = _worker_input_fixture(tmp_path, repository=repository)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    outside = tmp_path / ("REFERENCES.md" if field == "markdown" else "CITATION.cff")
    outside.write_bytes((repository / outside.name).read_bytes())
    payload["validation_requirements"][0]["doi_check"][field] = str(outside)
    with pytest.raises(ValueError, match="reviewed repository"):
        runtime.review_worker_payload_write(contract, json.dumps(payload).encode())


def test_doi_approval_cannot_poison_an_occupied_worker_slot(tmp_path: Path) -> None:
    _, entries, _ = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    target = Path(entry["worker_payload_path"])
    payload = _doi_payload(entry)
    ordinary = json.dumps({**payload, "validation_requirements": []}).encode()
    runtime.publish_worker_payload_bytes(contract, ordinary)
    with pytest.raises(ValueError, match="different worker payload"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert not runtime._doi_approval_path(target).exists()
    assert target.read_bytes() == ordinary
    replacement = ordinary + b"\n"
    runtime.publish_worker_payload_bytes(contract, replacement)
    assert target.read_bytes() == replacement


def test_published_doi_check_cannot_be_dropped(tmp_path: Path) -> None:
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    content = json.dumps(payload).encode()
    receipt = runtime.publish_worker_payload_bytes(contract, content)
    approval = Path(receipt["artifact_write_review_reference"]["path"])
    preserved = approval.read_bytes()
    assert runtime.publish_worker_payload_bytes(contract, content)["artifact_write_review_reference"] == receipt["artifact_write_review_reference"]
    payload["validation_requirements"].clear()
    with pytest.raises(ValueError, match="DOI approval"):
        _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
    with pytest.raises(ValueError, match="DOI approval"):
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    assert approval.read_bytes() == preserved
    assert Path(entry["worker_payload_path"]).read_bytes() == content


def test_concurrent_rejection_invalidates_an_earlier_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    valid = json.dumps(payload).encode()
    invalid = json.dumps({**payload, "unexpected_field": True}).encode()
    review = runtime.review_worker_payload_write

    def interleave(document: dict[str, Any], content: bytes) -> dict[str, Any]:
        result = review(document, content)
        with pytest.raises(runtime.SchemaValidationError):
            runtime.publish_worker_payload_bytes(document, invalid)
        return result

    monkeypatch.setattr(runtime, "review_worker_payload_write", interleave)
    with pytest.raises(ValueError, match="history changed during approval"):
        runtime.publish_worker_payload_bytes(contract, valid)
    assert not Path(entry["worker_payload_path"]).exists()
    assert not runtime._doi_approval_path(Path(entry["worker_payload_path"])).exists()
    assert len(runtime.stdin_rejections(contract)) == 1


@pytest.mark.parametrize("valid", [True, False])
def test_isolation_replacement_invalidates_pending_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, valid: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    if not valid:
        payload["unexpected_field"] = True
    review = runtime.review_worker_payload_write

    def interleave(document: dict[str, Any], content: bytes) -> dict[str, Any]:
        try:
            return review(document, content)
        finally:
            runtime._retain_isolation_rejection(document, b"{}", ValueError("peer read"))

    monkeypatch.setattr(runtime, "review_worker_payload_write", interleave)
    with pytest.raises(ValueError, match="history changed" if valid else "unexpected_field") as rejected:
        runtime.publish_worker_payload_bytes(contract, json.dumps(payload).encode())
    if not valid:
        assert getattr(rejected.value, "retry_allowed", None) is False
    assert not Path(entry["worker_payload_path"]).exists()
    assert not runtime._doi_approval_path(Path(entry["worker_payload_path"])).exists()
    assert not list(Path(entry["worker_payload_path"]).parent.glob("*.stdin-rejected.*.json"))


def test_later_invalid_submission_does_not_change_published_review(tmp_path: Path) -> None:
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    saved = json.dumps(payload).encode()
    # Resume after approval was committed but the payload write was interrupted.
    runtime._persist_worker_write_review(runtime.review_worker_payload_write(contract, saved))
    assert not Path(entry["worker_payload_path"]).exists()
    later = {**payload, "validation_requirements": [], "commands_executed": ["cat another.md"], "findings": [{"severity": "P2"}]}
    for _ in range(2):
        with pytest.raises(runtime.SchemaValidationError):
            runtime.publish_worker_payload_bytes(contract, json.dumps(later).encode())
        assert not runtime.stdin_rejections(contract)
        runtime.publish_worker_payload_bytes(contract, saved)
    assert Path(entry["worker_payload_path"]).read_bytes() == saved
    _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)


def test_retained_doi_inventory_is_bound_to_compiled_review(tmp_path: Path) -> None:
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _doi_payload(entry)
    runtime.publish_worker_payload_bytes(json.loads(Path(entry["worker_payload_contract_path"]).read_bytes()), json.dumps(payload).encode())
    source = _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
    path = Path(source["metadata_path"])
    metadata = json.loads(path.read_bytes())
    plan = metadata["normalized_record"]["validation_requirements"][0]["doi_plan"]
    plan["occurrences"][0][1] += 1
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="retained DOI plan differs from the compiled review"):
        runtime._load_evidence_source(source, require_normalized=True)


@pytest.mark.parametrize(
    ("direct", "defect"), [(False, "review-only"), (True, "split-input"), (False, "split-schema"), (True, "reversed"), (False, "duplicate-review")]
)
def test_doi_retry_needs_a_terminal_publication_from_the_reviewed_file(tmp_path: Path, defect: str, *, direct: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    first = tmp_path / "first.json"
    if defect == "split-schema":
        payload["unknown_field"] = True
    else:
        payload["findings"] = [{"location": "unread.py:1", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}]
    before = json.dumps(payload).encode() if direct else _submission(entry, payload, first)
    with pytest.raises(ValueError, match="unknown_field" if defect == "split-schema" else "inspected primary path"):
        runtime.publish_worker_payload_bytes(contract, before)
    if defect == "split-schema":
        del payload["unknown_field"]
    else:
        payload["findings"][0]["location"] = f"{payload['files_inspected'][0]}:1"
    source = tmp_path / "review.json"
    target = tmp_path / "second.json" if defect.startswith("split-") else source
    review = {"operation": "review", "path": str(source)}
    publish = {"operation": "publish", "path": str(target)}
    tail = {"review-only": [review], "reversed": [publish, review], "duplicate-review": [review, review, publish]}
    payload["publication_inputs"].extend(tail.get(defect, [review, publish]))
    corrected = json.dumps(payload).encode()
    source.write_bytes(corrected)
    target.write_bytes(corrected)
    with pytest.raises(ValueError, match="publication correction requires"):
        runtime.publish_worker_payload_bytes(contract, corrected)
    if direct:
        assert not first.exists()
    else:
        assert first.read_bytes() == before
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("destination", ["first", "second", "peer"])
def test_sibling_output_cannot_replace_publication_evidence(tmp_path: Path, destination: str) -> None:
    _, entries = _worker_input_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry, peer = [item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    output = {"first": first, "second": second, "peer": Path(peer["artifact_path"])}[destination]
    payload = _doi_payload(entry)
    payload["validation_requirements"].append({**_late_validation_requirement(), "output_paths": [str(output)]})
    payload["findings"] = [{"location": "unread.py:1", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}]
    before = _submission(entry, payload, first)
    with pytest.raises(runtime.SchemaValidationError) as rejection:
        runtime.publish_worker_payload_bytes(contract, before)
    assert getattr(rejection.value, "retry_allowed", None) is (destination == "second")
    if destination == "second":
        (receipt,) = runtime.stdin_rejections(contract)
        retained = receipt.read_bytes()
        payload["findings"][0]["location"] = f"{payload['files_inspected'][0]}:1"
        corrected = _submission(entry, payload, second)
        with pytest.raises(ValueError, match=r"evidence|already exists"):
            runtime.publish_worker_payload_bytes(contract, corrected)
        assert second.read_bytes() == corrected
        assert receipt.read_bytes() == retained
    assert first.read_bytes() == before
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("defect", ["commands", "limitations", "git_dependencies", "repair", "remove-placeholder", "reorder"])
def test_schema_retry_preserves_valid_evidence_inside_malformed_collections(tmp_path: Path, defect: str) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    command = "uv build"
    payload["validation_requirements"].insert(0, _late_validation_requirement())
    payload.update(status="blocked", limitations=["Missing validation"], git_dependencies=[{"kind": "index", "reason": "Reviewed staged changes"}])
    commands = payload["validation_requirements"][0]["commands"]
    if defect == "git_dependencies":
        payload["unexpected"] = True
    elif defect in {"remove-placeholder", "reorder"}:
        payload["limitations"] = [None, "Missing validation", "Windows checks not run"]
    else:
        commands.append(None)
        payload["limitations"].append(None)
    first = tmp_path / "first.json"
    before = _submission(entry, payload, first)
    with pytest.raises(runtime.SchemaValidationError):
        runtime.publish_worker_payload_bytes(contract, before)
    payload.pop("unexpected", None)
    if defect == "git_dependencies":
        del payload["git_dependencies"]
    elif defect in {"remove-placeholder", "reorder"}:
        payload["limitations"].pop(0)
        if defect == "reorder":
            payload["limitations"].reverse()
    else:
        commands[:] = ["true" if defect == "commands" else command, "true"]
        payload["limitations"] = ["Other" if defect == "limitations" else "Missing validation", "Awaiting validation"]
    corrected = _submission(entry, payload, tmp_path / "second.json")
    if defect in {"repair", "remove-placeholder"}:
        assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
        assert Path(entry["worker_payload_path"]).read_bytes() == corrected
    else:
        with pytest.raises(ValueError, match="publication correction requires"):
            runtime.publish_worker_payload_bytes(contract, corrected)
        assert not Path(entry["worker_payload_path"]).exists()
    assert first.read_bytes() == before


@pytest.mark.parametrize("defect", ["scalar-command", "duplicate-fact", "trailing-read"])
def test_schema_retry_repairs_only_the_rejected_shape(tmp_path: Path, defect: str) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    command = "uv build"
    payload["validation_requirements"].insert(0, _late_validation_requirement())
    payload["execution_facts"] = ["validators-not-executed", "git-not-mutated"]
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    if defect == "scalar-command":
        payload["validation_requirements"][0]["commands"] = command
    elif defect == "duplicate-fact":
        payload["execution_facts"].insert(0, "validators-not-executed")
    else:
        payload["unknown_field"] = True
    rejected = _submission(entry, payload, first)
    with pytest.raises(runtime.SchemaValidationError) as error:
        runtime.publish_worker_payload_bytes(contract, rejected)
    assert getattr(error.value, "retry_allowed", None) is True
    payload.pop("unknown_field", None)
    payload["validation_requirements"][0]["commands"] = [command]
    payload["execution_facts"] = ["validators-not-executed", "git-not-mutated"]
    corrected = _submission(entry, payload, second)
    changed = deepcopy(payload)
    if defect == "scalar-command":
        changed["validation_requirements"][0]["commands"] = ["true"]
    elif defect == "duplicate-fact":
        changed["execution_facts"].pop()
    else:
        changed["commands_executed"].append("cat " + shlex.quote(payload["files_inspected"][0]))
    second.write_bytes(json.dumps(changed).encode())
    with pytest.raises(ValueError, match="publication correction"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(corrected)
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    assert first.read_bytes() == rejected
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected


_EvidenceChange = Literal["input", "sibling", "unflagged", "drop", "reorder", "environment", "finding", "failed-check", "ledger"]


@pytest.mark.parametrize("change", get_args(_EvidenceChange))
def test_doi_retry_cannot_rewrite_evidence(tmp_path: Path, change: _EvidenceChange) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    commands = ["uv build", "echo done", "true"]
    payload["commands_executed"].append("cat README.md")
    requirement = payload["validation_requirements"][0]
    requirement["doi_check"] = {"markdown": "README.md", "citation_cff": "CITATION.cff"}
    payload["validation_requirements"].append({**_late_validation_requirement(), "commands": commands})
    payload["findings"] = [{"severity": "P3", "location": "unread.py:1", "summary": "Discrepancy", "evidence": "Fixture", "remediation": "Fix"}]
    payload["validation_limits"] = [{"requirement_id": "doi-metadata", "status": "failed", "environment": "current host", "reason": "Check failed"}]
    first = _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(ValueError, match="inspected primary path"):
        runtime.publish_worker_payload_bytes(contract, first)
    payload["findings"][0]["location"] = f"{payload['files_inspected'][0]}:1"
    match change:
        case "input":
            (Path(entry["dispatch"]["repository_root"]) / "other.cff").write_bytes(CFF_CONTENT)
            requirement["doi_check"]["citation_cff"] = "other.cff"
        case "sibling":
            commands[1] = "echo changed"
        case "unflagged":
            commands[2] += " > /proof-store/extra.json"
        case "drop":
            commands.pop()
        case "reorder":
            commands.reverse()
        case "environment":
            payload["validation_requirements"][0]["environment"] = "other"
        case "finding":
            payload["findings"].clear()
        case "failed-check":
            payload["validation_limits"][0]["status"] = "delegated"
        case "ledger":
            payload["commands_executed"].clear()
    changed = _submission(entry, payload, tmp_path / "second.json")
    with pytest.raises(ValueError, match="publication correction requires"):
        runtime.publish_worker_payload_bytes(contract, changed)
    assert not Path(entry["worker_payload_path"]).exists()
    assert len(runtime.stdin_rejections(contract)) == 2


@pytest.mark.parametrize("change", ["replace-check", "status", "limitations"])
def test_unrelated_rejection_does_not_authorize_a_doi_audit_change(tmp_path: Path, change: str) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    if change != "replace-check":
        payload.update(status="blocked", limitations=["Check incomplete."])
    first = _submission(entry, {**payload, "unknown_field": True}, tmp_path / "first.json")
    with pytest.raises(runtime.SchemaValidationError, match="unknown_field"):
        runtime.publish_worker_payload_bytes(contract, first)
    if change == "replace-check":
        requirement = payload["validation_requirements"][0]
        del requirement["doi_check"]
        requirement["commands"] = ["uv build"]
    elif change == "status":
        payload["status"] = "completed"
    else:
        payload["limitations"] = []
    with pytest.raises(ValueError, match="publication correction requires"):
        runtime.publish_worker_payload_bytes(contract, _submission(entry, payload, tmp_path / "second.json"))
    assert not Path(entry["worker_payload_path"]).exists()


_Repair = Literal["location", "schema"]
type _JudgmentChange = Literal[
    "none", "status", "uncertainty", "limitation", "handoff", "attestation", "new-requirement", "unrelated-command", "wrong-redirect"
]


def _repair_blocked_audit(entry: dict[str, Any], payload: dict[str, Any], tmp_path: Path | None, repair: _Repair) -> None:
    """Correct only the rejected field and preserve the structured validation request."""
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    if repair == "location":
        payload["findings"] = [{"location": "unread.py:1", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}]
    else:
        payload["unknown_field"] = True
    submission = json.dumps(payload).encode() if tmp_path is None else _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(ValueError, match="inspected primary path" if repair == "location" else "unknown_field"):
        runtime.publish_worker_payload_bytes(contract, submission)
    if repair == "location":
        payload["findings"][0]["location"] = f"{payload['files_inspected'][0]}:1"
    else:
        del payload["unknown_field"]


@pytest.mark.parametrize(
    ("repair", "change"),
    [
        ("schema", "none"),
        ("location", "none"),
        ("location", "status"),
        ("schema", "uncertainty"),
        ("location", "limitation"),
        ("schema", "handoff"),
        ("location", "attestation"),
        ("schema", "new-requirement"),
        ("location", "unrelated-command"),
        ("schema", "wrong-redirect"),
        ("location", "wrong-redirect"),
    ],
)
def test_doi_retry_preserves_the_blocked_judgment(tmp_path: Path, change: _JudgmentChange, repair: _Repair) -> None:
    lifecycle, entries = _worker_input_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    destination = entry["dispatch"]["handoff_destinations"][0]["catalog_id"]
    payload.update(
        status="blocked",
        limitations=["Metadata is incomplete."],
        unresolved_uncertainties=[{"kind": "dependency", "reason": "Check the published version."}],
        execution_facts=["git-not-mutated"],
        handoffs=[{"catalog_id": destination, "observed_trigger": "Version mismatch", "scope": payload["files_inspected"], "reason": "Verify dependency"}],
    )
    publish = shlex.join(entry["dispatch"]["worker_payload_persistence"]["publish_command"])
    first = publish + " < " + shlex.quote(str(tmp_path / "first.json"))
    payload["commands_executed"].append(first)
    _repair_blocked_audit(entry, payload, tmp_path, repair)
    match change:
        case "status":
            payload["status"] = "completed"
        case "uncertainty":
            del payload["unresolved_uncertainties"]
        case "limitation":
            payload["limitations"] = []
        case "handoff":
            payload["handoffs"] = []
        case "attestation":
            payload["execution_facts"] = ["validators-not-executed"]
        case "new-requirement":
            payload["validation_requirements"].append(_late_validation_requirement())
        case "unrelated-command" | "wrong-redirect":
            extra = first if change == "wrong-redirect" else "cat " + shlex.quote(payload["files_inspected"][0])
            payload["commands_executed"].append(extra)
        case "none":
            payload["publication_inputs"].append({"operation": "review", "path": str(tmp_path / "second.json")})
            payload["commands_executed"].append(publish + " < " + shlex.quote(str(tmp_path / "second.json")))
    corrected = _submission(entry, payload, tmp_path / "second.json")
    if change != "none":
        with pytest.raises(ValueError, match="publication correction requires"):
            runtime.publish_worker_payload_bytes(contract, corrected)
        assert not Path(entry["worker_payload_path"]).exists()
        return
    runtime.review_worker_payload_write(contract, corrected)
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    state = lifecycle["source_state"]
    dispatch = {**entry["dispatch"], "before_state": state, "after_state": state}
    _, metadata = runtime.compile_review({"dispatch": dispatch, "payload": json.loads(corrected)})
    record = metadata["normalized_record"]
    assert record["status"] == "blocked"
    assert record["unresolved_uncertainties"] == payload["unresolved_uncertainties"]
    assert record["limitations"] == payload["limitations"]
    assert record["handoffs"][0]["catalog_id"] == destination


@pytest.mark.parametrize(("repair", "transport"), [("location", "file"), ("schema", "file"), ("schema", "stdin")])
def test_correction_binds_preflight_before_publish(tmp_path: Path, repair: _Repair, transport: str) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    dispatch = entry["dispatch"]
    commands = dispatch["worker_payload_persistence"]
    publish = shlex.join(commands["publish_command"])
    first = publish if transport == "stdin" else publish + " < " + shlex.quote(str(tmp_path / "first.json"))
    payload["commands_executed"].append(first)
    _repair_blocked_audit(entry, payload, tmp_path if transport == "file" else None, repair)
    path = tmp_path / "corrected file.json"
    payload["publication_inputs"].extend({"operation": operation, "path": str(path)} for operation in ("review", "publish"))
    review = shlex.join(commands["review_command"]) + " < " + shlex.quote(str(path))
    second = publish + " < " + shlex.quote(str(path))
    for tail in ([second, review], [review + " && true", second], [review.replace("corrected file.json", "first.json"), second], [review, review, second]):
        path.write_bytes(json.dumps({**payload, "commands_executed": [first, *tail]}).encode())
        with pytest.raises(ValueError, match="publication correction requires"):
            runtime.review_worker_payload_write(contract, path.read_bytes())
    payload["commands_executed"].extend([review, second])
    path.write_bytes(json.dumps(payload).encode())
    runtime.review_worker_payload_write(contract, path.read_bytes())
    assert runtime.publish_worker_payload_bytes(contract, path.read_bytes())["status"] == "published"
    assert runtime.bind_runtime_reads(dispatch, payload).commands == (first, review, second)


@pytest.mark.parametrize(
    "destination", ["first", "second", "receipt", "payload", "metadata", "peer", "alias", "dangling", "duplicate", "case-alias", "peer-case"]
)
def test_doi_planner_rejects_report_collisions_before_sealing(tmp_path: Path, destination: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _, entries = _worker_input_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry, peer = [item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    payload = _doi_payload(entry)
    payload["validation_requirements"].append(
        {**payload["validation_requirements"][0], "requirement_id": "software", "doi_check": {"markdown": "README.md", "citation_cff": "CITATION.cff"}}
    )
    with pytest.raises(ValueError, match="unknown_field"):
        runtime.publish_worker_payload_bytes(contract, _submission(entry, {**payload, "unknown_field": True}, first))
    (receipt,) = runtime.stdin_rejections(contract)
    saved = {path: path.read_bytes() for path in (first, receipt)}
    report = tmp_path / "readme.json"
    alias = tmp_path / "alias"
    if destination in {"alias", "dangling"}:
        alias.symlink_to(first if destination == "alias" else tmp_path / "absent.json")
    output = {
        "first": first,
        "second": second,
        "receipt": receipt,
        "payload": Path(entry["worker_payload_path"]),
        "metadata": Path(entry["metadata_path"]),
        "peer": Path(peer["artifact_path"]),
        "alias": alias,
        "dangling": alias,
        "duplicate": report,
        "case-alias": report.with_name("README.json"),
        "peer-case": Path(peer["artifact_path"]).with_name(Path(peer["artifact_path"]).name.upper()),
    }[destination]
    plan = DoiRequest.reserve

    def collision(inputs: DoiInputs, **kwargs: Any) -> DoiRequest:
        return replace(plan(inputs, **kwargs), report=str(output if kwargs["requirement_id"] == "doi-metadata" else report))

    monkeypatch.setattr(DoiRequest, "reserve", staticmethod(collision))
    corrected = _submission(entry, payload, second)
    with pytest.raises(ValueError, match=r"distinct|reserved|already exists"):
        runtime.publish_worker_payload_bytes(contract, corrected)
    assert all(path.read_bytes() == value for path, value in saved.items())
    assert second.read_bytes() == corrected
    assert not Path(entry["worker_payload_path"]).exists()


def test_doi_planner_cannot_share_a_report_with_another_command(tmp_path: Path) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    report = DoiRequest.reserve(
        DoiInputs.parse({"markdown": "REFERENCES.md"}, Path(payload["validation_requirements"][0]["working_directory"])),
        store=Path(entry["worker_payload_path"]).parent,
        node_id=entry["node_id"],
        requirement_id="doi-metadata",
    ).report
    payload["validation_requirements"].append({**_late_validation_requirement(), "output_paths": [report]})
    first = tmp_path / "first.json"
    original = _submission(entry, payload, first)
    with pytest.raises(ValueError, match="distinct"):
        runtime.publish_worker_payload_bytes(contract, original)
    assert not Path(entry["worker_payload_path"]).exists()
    assert first.read_bytes() == original
    assert not Path(report).exists()


@pytest.mark.parametrize("rewrite", [False, True])
def test_doi_and_finding_location_share_one_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, rewrite: bool
) -> None:
    _, entries = _worker_input_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _doi_payload(entry)
    valid = {"location": f"{payload['files_inspected'][0]}:1", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}
    payload["findings"] = [valid, {**valid, "location": "not-inspected.py:2", "summary": "Second issue"}]
    first = _submission(entry, payload, tmp_path / "first.json")
    assert _publish_cli(entry, first, monkeypatch) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["retry_allowed"] is True
    assert {item["path"] for item in error["diagnostics"]} == {"$.findings[1].location"}
    payload["findings"][1]["location"] = f"{payload['files_inspected'][0]}:2"
    if rewrite:
        valid["location"] = f"{payload['files_inspected'][0]}:3"
    corrected = _submission(entry, payload, tmp_path / "second.json")
    target = Path(entry["worker_payload_path"])
    if rewrite:
        assert _publish_cli(entry, corrected, monkeypatch) == 2
        assert "publication correction requires" in capsys.readouterr().err
        assert not target.exists()
    else:
        assert _publish_cli(entry, corrected, monkeypatch) == 0
        assert target.read_bytes() == corrected
        assert len(runtime.stdin_rejections(entry["dispatch"])) == 1


def _assert_write_review_reference(receipt: dict[str, Any], entry: dict[str, Any], content: bytes) -> dict[str, Any]:
    """Resolve the receipt reference and compare its record with an independent review of the same bytes."""
    reference = receipt["artifact_write_review_reference"]
    path = Path(reference["path"])
    saved = path.read_bytes()
    assert reference["digest"] == digest_bytes(saved)
    assert reference["byte_count"] == len(saved)
    assert path.parent == Path(entry["worker_payload_path"]).parent
    assert path.stat().st_mode & 0o222 == 0
    review = json.loads(saved)
    assert review["approval_identity"] == receipt["approval_identity"]
    assert review["payload_digest"] == receipt["worker_payload_digest"] == digest_bytes(content)
    assert review["payload_byte_count"] == receipt["worker_payload_byte_count"] == len(content)
    assert review["audit_path_roles"]["dispatch_owned_paths"] == entry["dispatch"]["owned_paths"]
    assert review["audit_path_roles"]["inspected_dispatch_owned_paths"] == entry["dispatch"]["owned_paths"]
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    assert review == runtime.review_worker_payload_write(contract, content)
    return review


@pytest.mark.parametrize(("defect", "file_input"), [("location", False), ("identity", False), ("identity", True), ("both", False)])
def test_audit_publication_requires_a_bound_plan_and_one_finding_location(tmp_path: Path, defect: str, *, file_input: bool) -> None:
    _lifecycle, dispatches = _worker_input_fixture(tmp_path)
    entry = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "audit")
    dispatch = entry["dispatch"]
    source = dispatch["owned_paths"][0]
    finding = {
        "location": f"{source}:1" if defect == "identity" else f"{source}:1; tool.py:2",
        "severity": "P2",
        "summary": "Shared defect",
        "evidence": "Also affects tool.py:2",
        "remediation": "Fix both",
    }
    payload = {**_compact_audit_payload(entry), "status": "completed", "findings": [finding]}
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    path = Path(dispatch["command_policy"]["planned_validation_units"][0]["execution_identity_reference"]["path"])
    saved = path.read_bytes()
    if defect != "location":
        path.unlink()
    submitted = _submission(entry, payload, tmp_path / "submission.json") if file_input else json.dumps(payload).encode()
    with pytest.raises(runtime.SchemaValidationError) as error:
        runtime.publish_worker_payload_bytes(contract, submitted)
    assert not Path(entry["worker_payload_path"]).exists()
    assert getattr(error.value, "retry_allowed", None) is (defect == "location")
    if defect != "identity":
        assert "one inspected primary path" in str(error.value)
    if defect != "location":
        assert "planned validation" in str(error.value)
        path.write_bytes(saved)
        path.chmod(0o444)
    finding["location"] = f"{source}:1"
    with pytest.raises(ValueError, match="publication correction requires"):
        runtime.review_worker_payload_write(contract, json.dumps({**payload, "findings": []}).encode())
    corrected = submitted if defect == "identity" else json.dumps(payload).encode()
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    _content, metadata = runtime.compile_review(
        {"dispatch": {**dispatch, "before_state": dispatch["source_state"], "after_state": dispatch["source_state"]}, "payload": payload}
    )
    assert runtime._historical_finding_paths(metadata["normalized_record"], Path(dispatch["repository_root"])) == [source]


@pytest.mark.parametrize("missing_reason", [False, True])
def test_audit_correction_keeps_relative_planned_directory(tmp_path: Path, *, missing_reason: bool) -> None:
    _, dispatches = _worker_input_fixture(tmp_path)
    entry = next(item for item in dispatches["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    source = entry["dispatch"]["owned_paths"][0]
    finding = {
        "location": f"{source}:1; tool.py:2",
        "severity": "P2",
        "summary": "Shared defect",
        "evidence": "Also affects tool.py:2",
        "remediation": "Fix both",
    }
    request = {
        **_late_validation_requirement(),
        "requirement_id": "baseline-validation",
        "commands": ["true"],
        "environment": "current host",
        "working_directory": ".",
    }
    reason = request["reason"]
    if missing_reason:
        del request["reason"]
    payload = {**_compact_audit_payload(entry), "status": "completed", "findings": [finding], "validation_requirements": [request]}
    original = json.dumps(payload).encode()
    with pytest.raises(runtime.SchemaValidationError) as error:
        runtime.publish_worker_payload_bytes(contract, original)
    assert getattr(error.value, "retry_allowed", None) is True
    (receipt,) = runtime.stdin_rejections(contract)
    assert json.loads(receipt.read_bytes())["payload"] == json.loads(original)
    finding["location"] = f"{source}:1"
    request["reason"] = reason
    # Equivalent for planning does not make the original spelling editable.
    changed = {**request, "working_directory": entry["dispatch"]["repository_root"]}
    with pytest.raises(ValueError, match="publication correction requires"):
        runtime.review_worker_payload_write(contract, json.dumps({**payload, "validation_requirements": [changed]}).encode())
    corrected = json.dumps(payload).encode()
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected


def test_worker_publication_rejects_duplicate_execution_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _lifecycle, dispatches = _worker_input_fixture(tmp_path)
    audit = next(entry for entry in dispatches["dispatches"] if entry["dispatch"]["mode"] == "audit")
    payload = {**_compact_audit_payload(audit), "execution_facts": ["git-not-mutated", "git-not-mutated"]}
    assert _publish_cli(audit, json.dumps(payload).encode(), monkeypatch) == 2
    receipt = capsys.readouterr()
    (diagnostic,) = json.loads(receipt.err)["diagnostics"]
    assert diagnostic["path"] == "$.execution_facts"
    assert diagnostic["code"] == "uniqueItems"
    assert not Path(audit["worker_payload_path"]).exists()

    payload["execution_facts"].pop()
    assert _publish_cli(audit, json.dumps(payload).encode(), monkeypatch) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "published"


def test_broad_publication_stdout_is_bounded_with_lazy_and_full_evidence(
    broad_publication: tuple[dict[str, Any], bytes], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, content = broad_publication
    assert _publish_cli(entry, content, monkeypatch) == 0
    output = capsys.readouterr()
    assert not output.err
    assert len(output.out.encode()) < 2048
    assert all(path not in output.out for path in entry["dispatch"]["owned_paths"])
    receipt = json.loads(output.out)
    assert receipt["status"] == "published"
    assert receipt["node_id"] == entry["node_id"]
    assert "artifact_write_review" not in receipt
    review = _assert_write_review_reference(receipt, entry, content)
    assert Path(entry["worker_payload_path"]).read_bytes() == content
    before = set(Path(entry["worker_payload_path"]).parent.iterdir())
    assert _publish_cli(entry, content, monkeypatch, "--full-output") == 0
    full = json.loads(capsys.readouterr().out)
    assert full == {**receipt, "artifact_write_review": review}
    assert set(Path(entry["worker_payload_path"]).parent.iterdir()) == before


@pytest.mark.parametrize("full_output", [False, True])
def test_blocked_publication_keeps_actionable_approval_and_complete_evidence(
    broad_publication: tuple[dict[str, Any], bytes], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full_output: bool
) -> None:
    entry, content = broad_publication

    def deny_publication(_source: Path, _target: Path) -> Path:
        message = "fixture publication approval required"
        raise PermissionError(message)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", deny_publication)
        assert _publish_cli(entry, content, patch, *(["--full-output"] if full_output else [])) == 2
    output = capsys.readouterr()
    assert not output.out
    rejection = json.loads(output.err)
    assert rejection["error"] == "artifact-write-blocked"
    assert rejection["status"] == "blocked"
    assert "fixture publication approval required" in rejection["message"]
    review = _assert_write_review_reference(rejection, entry, content)
    if full_output:
        assert rejection["artifact_write_review"] == review
    else:
        assert "artifact_write_review" not in rejection
        assert len(output.err.encode()) < 2048
        assert all(path not in output.err for path in entry["dispatch"]["owned_paths"])
    assert not Path(entry["worker_payload_path"]).exists()
    assert _publish_cli(entry, content + b"\n", monkeypatch, "--approval-identity", rejection["approval_identity"]) == 2
    assert "differs from the explicitly approved artifact write" in capsys.readouterr().err
    assert not Path(entry["worker_payload_path"]).exists()
    assert _publish_cli(entry, content, monkeypatch, "--approval-identity", rejection["approval_identity"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["approval_identity"] == rejection["approval_identity"]
    assert receipt["artifact_write_review_reference"] == rejection["artifact_write_review_reference"]


@pytest.mark.parametrize("full_output", [False, True])
def test_write_review_storage_failure_blocks_payload_with_approval_identity(
    dispatch_set: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full_output: bool
) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    content = json.dumps(_compact_audit_payload(entry)).encode()
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    review = runtime.review_worker_payload_write(contract, content)

    def deny_storage(*_args: object, **_kwargs: object) -> tuple[int, str]:
        message = "fixture evidence storage unavailable"
        raise PermissionError(message)

    monkeypatch.setattr(runtime.tempfile, "mkstemp", deny_storage)
    options = ["--full-output"] if full_output else []
    result = _publish_cli(entry, content, monkeypatch, *options)
    assert result == 2
    output = capsys.readouterr()
    rejection = json.loads(output.err)
    assert not output.out
    assert rejection["artifact_write_review_reference"] is None
    assert rejection["approval_identity"] == review["approval_identity"]
    assert rejection["message"].startswith("worker payload write-review persistence failed:")
    assert "evidence storage unavailable" in rejection["message"]
    if full_output:
        assert rejection["artifact_write_review"] == review
    else:
        assert "artifact_write_review" not in rejection
    assert not Path(entry["worker_payload_path"]).exists()


def test_tampered_write_review_cannot_be_replaced_by_publication(dispatch_set: dict[str, Any]) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    content = json.dumps(_compact_audit_payload(entry)).encode()
    receipt = runtime.publish_worker_payload_bytes(contract, content)
    path = Path(receipt["artifact_write_review_reference"]["path"])
    path.chmod(0o600)
    path.write_bytes(b"tampered review")
    with pytest.raises(ValueError, match="non-identical immutable artifact"):
        runtime.publish_worker_payload_bytes(contract, content)
    assert path.read_bytes() == b"tampered review"
    assert Path(entry["worker_payload_path"]).read_bytes() == content


@pytest.mark.parametrize("mode", ["fix", "revalidation"])
def test_non_audit_schema_omits_coverage_submissions(mode: str) -> None:
    schema = runtime._schema_reference(runtime._REVIEW_PAYLOAD_SCHEMA)
    assert not runtime._review_schema_for_coverage(schema, mode, None)["optional_shapes"]


def test_optional_coverage_shape_publishes_and_compiles_first_attempt(dispatch_set: dict[str, Any]) -> None:
    materialized = dispatch_set
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == "audit")
    dispatch = entry["dispatch"]
    schema = dispatch["payload_schema"]
    assert "coverage_units" not in schema["required_fields"]
    shape = schema["optional_shapes"]["coverage_units"][0]
    assert len(json.dumps(schema["optional_shapes"]["coverage_units"]).encode()) < 400
    assert len(json.dumps(schema["optional_shapes"]).encode()) < 700
    payload = _compact_audit_payload(entry)
    payload.update(
        status="completed",
        nearby_contract_owners=[*payload["nearby_contract_owners"], "tests/context.py"],
        findings=[{"severity": "P3", "location": dispatch["owned_paths"][0] + ":1", "summary": "Fixture finding", "evidence": "Fixture", "remediation": "Fix"}],
        coverage_units=[dict.fromkeys(shape)],
    )
    payload["coverage_units"][0].update(
        unit_id="contract",
        owned_paths=dispatch["owned_paths"],
        dependency_paths=payload["nearby_contract_owners"],
        dependency_uncertainty="",
        finding_indices=[1],
    )
    receipt = _publish(entry, payload)
    dispatch = {**dispatch, "before_state": materialized["source_state"], "after_state": materialized["source_state"]}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["normalized_record"]["coverage_units"] == payload["coverage_units"]
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]


@pytest.mark.parametrize("damage", ["missing-uncertainty", "missing-context", "zero-index", "missing-owned"])
def test_optional_coverage_remains_strict(dispatch_set: dict[str, Any], damage: str) -> None:
    materialized = dispatch_set
    entry = next(item for item in materialized["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    payload["nearby_contract_owners"].append("tests/context.py")
    unit = {
        "unit_id": "contract",
        "owned_paths": entry["dispatch"]["owned_paths"],
        "dependency_paths": list(payload["nearby_contract_owners"]),
        "dependency_uncertainty": "",
        "finding_indices": [],
    }
    payload["coverage_units"] = [unit]
    if damage == "missing-uncertainty":
        del unit["dependency_uncertainty"]
    elif damage == "missing-context":
        unit["dependency_paths"] = []
    elif damage == "zero-index":
        unit["finding_indices"] = [0]
    else:
        unit["owned_paths"] = unit["owned_paths"][:1]
    with pytest.raises(ValueError, match=r"dependency_uncertainty|dependency|at least 1|partition"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


def _validation_fixture(tmp_path: Path, *, coverage_product: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bind a materialized validator to the fixture's before and after workspace observations."""
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / ".gitignore").write_text("target/\n")
    git = shutil.which("git")
    assert git is not None
    _run_test_git(git, "init", str(repository))
    _run_test_git(git, "-C", str(repository), "add", ".gitignore")
    effects = tmp_path / "effects"
    artifacts = (
        ValidationArtifact(
            "target/coverage.xml" if coverage_product else "target",
            "coverage-product" if coverage_product else "build",
            "ignored",
            "repository-rule",
            status_rule=".gitignore:1:target/",
        ),
        ValidationArtifact(str(effects / "run.log" if coverage_product else effects), "log", "outside-repository", "isolated-output-directory"),
    )
    plan = plan_from_document(_sparse_plan_document(), repository_root=repository)
    unit = replace(plan.coalesced_validation_units[0], allowed_artifacts=artifacts)
    plan = replace(plan, coalesced_validation_units=(unit,))
    document = _worker_input_document(tmp_path / "proof", plan, repository=repository)
    materialized = runtime.materialize_dispatches(document)
    entry = next(item for item in materialized["dispatches"] if item["result_contract"] == "compact-validation")
    before = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
    (repository / "target").mkdir()
    (repository / "target" / "coverage.xml").write_text("<coverage/>\n")
    effects.mkdir()
    (effects / "run.log").write_text("passed\n")
    after = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
    dispatch = {
        **entry["dispatch"],
        "before_state": document["source_state"],
        "after_state": document["source_state"],
        "workspace_before": before,
        "workspace_after": after,
    }
    return entry, dispatch


def test_successful_command_without_coverage_cannot_publish_or_compile(tmp_path: Path) -> None:
    entry, dispatch = _validation_fixture(tmp_path, coverage_product=True)
    product = tmp_path / "repository" / "target" / "coverage.xml"
    product.unlink()
    run, duration = _run_fixture_launch(entry, 0)
    assert run.returncode == 0
    assert not product.exists() or product.read_bytes() == b""
    payload = _execution_payload(entry, "passed", 0, duration)
    payload["executions"][0]["artifact_paths"] = [str(tmp_path / "effects" / "run.log")]
    dispatch["workspace_after"] = runtime.capture_workspace_snapshot(dispatch)["records"]
    with pytest.raises(ValueError, match="coverage product requires exact file content"):
        _publish(entry, payload)
    with pytest.raises(ValueError, match="coverage product requires exact file content"):
        runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("empty", [False, True])
def test_passing_publication_requires_unreported_coverage_product(tmp_path: Path, *, empty: bool) -> None:
    entry, dispatch = _validation_fixture(tmp_path, coverage_product=True)
    product = tmp_path / "repository" / "target" / "coverage.xml"
    product.unlink()
    if empty:
        product.touch()  # Landlock needs the granted file to exist before the validator starts.
    payload = _execution_payload(entry, "passed", 0, "1s")
    payload["executions"][0]["artifact_paths"] = [str(tmp_path / "effects" / "run.log")]
    with pytest.raises(ValueError, match=r"coverage product requires exact file content.*target/coverage\.xml"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()

    product.write_bytes(b"<coverage/>\n")
    dispatch["workspace_after"] = runtime.capture_workspace_snapshot(dispatch)["records"]
    assert _publish(entry, payload)["status"] == "published"
    _content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
    observed = next(item for item in metadata["normalized_record"]["artifacts"] if item["path"] == "target/coverage.xml")
    assert observed["artifact_digest"] == digest_bytes(product.read_bytes())
    assert observed["artifact_digest_mode"] == "content-sha256-v1"


@pytest.mark.parametrize("references", ["roots", "children", "unknown", "absent", "empty"])
def test_validation_artifact_references_agree_before_and_after_publication(tmp_path: Path, references: str) -> None:
    entry, dispatch = _validation_fixture(tmp_path)
    payload = _execution_payload(entry, "passed", 0, "1s")
    roots = [artifact["path"] for artifact in dispatch["validation_unit"]["allowed_artifacts"]]
    paths = {"roots": roots, "children": ["target/coverage.xml", roots[1] + "/run.log"], "unknown": ["unplanned.log"], "absent": roots, "empty": []}
    payload["executions"][0].update(artifact_paths=paths[references], evidence="Coverage is recorded in target/coverage.xml; timing is in effects/run.log.")
    if references == "absent":
        shutil.rmtree(tmp_path / "repository" / "target")
        shutil.rmtree(tmp_path / "effects")
        absent = runtime.capture_workspace_snapshot(entry["dispatch"])["records"]
        dispatch.update(workspace_before=absent, workspace_after=absent)
    if references in {"roots", "empty"}:
        _publish(entry, payload)
        _content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
        assert metadata["normalized_record"]["executions"] == payload["executions"]
    else:
        with pytest.raises(ValueError, match="absent outputs" if references == "absent" else "permitted roots") as error:
            _publish(entry, payload)
        if references != "absent":
            assert all(root in str(error.value) for root in roots)
        assert not Path(entry["worker_payload_path"]).exists()
        _fixture_receipts(entry, payload)
        with pytest.raises(ValueError, match="absent outputs" if references == "absent" else "permitted roots"):
            runtime.compile_validation({"dispatch": dispatch, "payload": payload})
        # A reference-only correction keeps commands, timing, evidence and snapshots.
        corrected = deepcopy(payload)
        corrected["executions"][0]["artifact_paths"] = [] if references == "absent" else roots
        _publish(entry, corrected)
        _content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": corrected})
        assert metadata["normalized_record"]["executions"] == corrected["executions"]
        assert {key: value for key, value in corrected["executions"][0].items() if key != "artifact_paths"} == {
            key: value for key, value in payload["executions"][0].items() if key != "artifact_paths"
        }


@pytest.mark.parametrize("partial", [False, True])
def test_blocked_before_timing_preserves_observations_without_proving_failed_launch(tmp_path: Path, *, partial: bool) -> None:
    _entry, dispatch = _validation_fixture(tmp_path)
    manifest = Path(dispatch["timing_prerequisite"]["manifest_path"])
    if partial:
        manifest.with_name(f"{dispatch['node_id']}.timing-0.launch.json").write_text("{}")
    payload = {"schema_version": 4, "status": "blocked", "executions": [], "limitations": ["Executor unavailable before timing preparation"]}
    document = {"dispatch": dispatch, "payload": payload}
    digests = {side: digest_bytes(json.dumps(dispatch[f"workspace_{side}"]).encode()) for side in ("before", "after")}
    _, metadata = runtime.compile_validation(document, workspace_digests=digests)
    assert metadata["evidence"]["status"] == "blocked"
    assert metadata["workspace_audit"]["observation_digests"] == digests
    assert "blocked_timing" not in metadata["workspace_audit"]
    orphan = manifest.with_name(f"{dispatch['node_id']}.timing-0.receipt.jsonl")
    orphan.write_text('{"event":"attempt-started"}\n')
    with pytest.raises(ValueError, match="timing manifest and receipt"):
        runtime.compile_validation(document, workspace_digests=digests)


@pytest.mark.parametrize("omitted", ["executions", "artifact_paths"])
def test_validation_publication_and_compilation_require_explicit_arrays(tmp_path: Path, omitted: str) -> None:
    entry, dispatch = _validation_fixture(tmp_path)
    payload = _execution_payload(entry, "passed", 0, "1s")
    if omitted == "executions":
        del payload["executions"]
        payload.update(status="blocked", limitations=["Executor unavailable before checks started"])
    else:
        del payload["executions"][0]["artifact_paths"]
    with pytest.raises(ValueError, match=rf"{omitted}: missing required field"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    with pytest.raises(ValueError, match=rf"{omitted}: missing required field"):
        runtime.compile_validation({"dispatch": dispatch, "payload": payload})
    assert not Path(entry["artifact_path"]).exists()
    assert not Path(entry["metadata_path"]).exists()
    if omitted == "executions":
        payload["executions"] = []
    else:
        payload["executions"][0]["artifact_paths"] = []
    _publish(entry, payload)
    _content, metadata = _compile_timed_fixture({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == payload["status"]
    assert metadata["normalized_record"]["executions"] == payload["executions"]


def test_large_syntheses_publish_and_replay_with_bound_provenance(tmp_path: Path) -> None:
    findings = [
        {
            "severity": "P2",
            "location": f"{STATE_FIXTURE}:1",
            "summary": f"Missing transition {index}",
            "evidence": "The transition loses its required state. " * 6,
            "remediation": "Preserve the state invariant.",
        }
        for index in range(10)
    ]
    plan, sources = _compile_materialized_evidence(tmp_path, audit_findings=findings, reference_planned_validation=True)
    state = ["scope", "worktree", "repository"]
    lifecycle = {"plan": _json_plan(plan), "sources": sources, "source_state": state, "current_source_state": state}
    for node in ("rust-synthesis", "repository-synthesis"):
        entry = json.loads((tmp_path / f"{node}.worker-input.json").read_bytes())
        dispatch = entry["dispatch"]
        bundle = runtime._synthesis_publication_bundle(dispatch)
        payload = _synthesis_payload(dispatch, bundle)
        payload["cross_surface_risks"] = [f"Risk {i}. " + "Verify state transitions across all callers. " * 10 for i in range(122)]
        needs = [need for record in bundle["records"] for need in record.get("validation_requirements", [])]
        payload["validation_requirements"] = [needs[0]]
        assert len(runtime.canonical_json(payload).encode()) > runtime.MAX_NATIVE_SECTION_BYTES
        assert not payload["files_inspected"]
        _publish(entry, payload)
        content, metadata = runtime.compile_review(
            {"dispatch": {**dispatch, "before_state": state, "after_state": state, "synthesis_bundle": bundle}, "payload": payload}
        )
        assert b"- Worker payload reference:" in content
        assert metadata["expectation"]["canonical_worker_payload"] == payload
        assert len(metadata["normalized_record"]["findings"]) == len(payload["findings"])
        artifact, sidecar = Path(entry["artifact_path"]), Path(entry["metadata_path"])
        artifact.write_bytes(content)
        sidecar.write_text(json.dumps(metadata))
        source = {"artifact_path": str(artifact), "metadata_path": str(sidecar)}
        assert runtime._load_evidence_source(source, require_normalized=True).to_document() == metadata["normalized_record"]
        for replacement in (None, {**payload, "cross_surface_risks": []}):
            sidecar.write_text(json.dumps({**metadata, "expectation": {**metadata["expectation"], "canonical_worker_payload": replacement}}))
            with pytest.raises(ValueError, match=r"reference|payload|provenance"):
                runtime._load_evidence_source(source, require_normalized=True)
        sidecar.write_text(json.dumps(metadata))
        artifact.write_bytes(content + b"changed")
        with pytest.raises(ValueError, match="digest"):
            runtime._load_evidence_source(source, require_normalized=True)
        artifact.write_bytes(content)
    assert runtime.build_synthesis_bundle(lifecycle)["records"]
    proof = runtime.finalize_proof(lifecycle)
    assert proof["status"] == "complete", proof["blockers"]


def test_oversized_synthesis_section_names_the_correction(tmp_path: Path) -> None:
    entry, _, payload = _synthesis_fixture(tmp_path)
    payload["limitations"] = ["x" * runtime.MAX_NATIVE_SECTION_BYTES]
    with pytest.raises(runtime.EvaluationBoundaryError, match=r"## Limitations.*65536.*Shorten") as error:
        _publish(entry, payload)
    assert error.value.kind == runtime.RejectionKind.MALFORMED_INPUT


def _synthesis_fixture(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Prepare a synthesis payload and its bundle from previously compiled evidence."""
    _plan, _sources = _compile_materialized_evidence(tmp_path / "proof", reference_planned_validation=True)
    entry = json.loads((tmp_path / "proof" / "rust-synthesis.worker-input.json").read_bytes())
    dispatch = entry["dispatch"]
    bundle = runtime._synthesis_publication_bundle(dispatch)
    payload = _synthesis_payload(dispatch, bundle)
    needs = [need for record in bundle["records"] for need in record.get("validation_requirements", [])]
    assert len(needs) > 1
    assert len({need["requirement_id"] for need in needs}) == 1
    merged = deepcopy(needs[0])
    merged.update(owner="; ".join(need["owner"] for need in needs), reason="; ".join(need["reason"] for need in needs))
    payload["validation_requirements"] = [merged]
    return entry, bundle, payload


def test_synthesis_publication_reports_the_single_line_rationale_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, bundle, payload = _synthesis_fixture(tmp_path)
    capsys.readouterr()
    shapes = entry["dispatch"]["payload_schema"]["required_shape"]["validation_requirements"][0]["oneOf"]
    assert all(shape["reason"] == shape["expected_evidence"] == "one nonblank line" for shape in shapes)
    inherited = [need for record in bundle["records"] for need in record.get("validation_requirements", [])]
    requirement = payload["validation_requirements"][0]
    full = {key: value for key, value in requirement.items() if key != "planned_validation_digest"}
    full.update(commands=["printf 'first\nsecond'"], working_directory=".", environment="native", dependency_policy="stop-on-failure")
    runtime.require_schema({**payload, "validation_requirements": [full]}, runtime._SYNTHESIS_PAYLOAD_SCHEMA)
    assert runtime._validation_records({"validation_requirements": [full]}) == ((full["requirement_id"], full),)
    for variant in (requirement, full):
        invalid = {**variant, **{field: "\n".join(need[field] for need in inherited) for field in ("reason", "expected_evidence")}}
        assert _publish_cli(entry, json.dumps({**payload, "validation_requirements": [invalid]}).encode(), monkeypatch) == 2
        error = json.loads(capsys.readouterr().err)
        assert error["rejection"]["kind"] == "malformed-input"
        assert {item["path"] for item in error["diagnostics"]} == {"$.validation_requirements[0].reason", "$.validation_requirements[0].expected_evidence"}
        assert not Path(entry["worker_payload_path"]).exists()
    _publish(entry, payload)


@pytest.mark.parametrize("separator", ["\r", "\n", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_rationale_rejects_embedded_and_trailing_line_separators(separator: str) -> None:
    requirement = {
        "requirement_id": "checks",
        "planned_validation_digest": "sha256:" + "0" * 64,
        "owner": "reviewer",
        "reason": "Run checks",
        "expected_evidence": "Passing checks",
    }
    for value in (f"first{separator}second", f"first{separator}"):
        with pytest.raises(ValueError, match="one nonblank line"):
            runtime.require_schema_definition(value, runtime._SYNTHESIS_PAYLOAD_SCHEMA, "rationaleLine")
        for field in ("reason", "expected_evidence"):
            with pytest.raises(ValueError, match=f"{field} must be one non-empty line"):
                runtime._validation_records({"validation_requirements": [{**requirement, field: value}]})


def test_shared_validator_and_inherited_needs_publish_once(tmp_path: Path) -> None:
    entry, bundle, payload = _synthesis_fixture(tmp_path)
    assert len(payload["validation_reconciliation"]) == 1
    payload["limitations"] = entry["dispatch"]["synthesis_examples"]["unexecuted_platform"]["limitations"]
    receipt = _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["evidence"]["status"] == "no-findings"
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]
    assert len(metadata["normalized_record"]["validation_requirements"]) == 1


def test_synthesis_reports_all_binding_diagnostics_and_corrects_metadata_only(tmp_path: Path) -> None:
    entry, bundle, valid = _synthesis_fixture(tmp_path)
    before = {
        Path(source[key]): Path(source[key]).read_bytes() for source in entry["dispatch"]["synthesis_sources"] for key in ("artifact_path", "metadata_path")
    }
    invalid = deepcopy(valid)
    invalid["validation_requirements"] *= 2
    invalid["validation_reconciliation"] *= 2
    invalid["predecessor_coverage"][0]["disposition"] = "reused"
    with pytest.raises(ValueError, match="synthesis") as error:
        _publish(entry, invalid)
    diagnostic = str(error.value)
    assert "requirement IDs must be unique" in diagnostic
    assert "duplicate or unknown evidence" in diagnostic
    assert "disposition=accepted" in diagnostic
    assert not Path(entry["worker_payload_path"]).exists()
    assert all(path.read_bytes() == content for path, content in before.items())
    _publish(entry, valid)
    assert all(path.read_bytes() == content for path, content in before.items())
    runtime.compile_review(
        {
            "dispatch": {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle},
            "payload": valid,
        }
    )


def test_synthesis_rejects_hosted_rows_without_separate_evidence(tmp_path: Path) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    hosted = {**payload["validation_reconciliation"][0], "platform": "hosted-linux", "execution_mode": "unexecuted"}
    payload["validation_reconciliation"].append(hosted)
    with pytest.raises(ValueError, match="synthesis") as error:
        _publish(entry, payload)
    assert "duplicate or unknown evidence" in str(error.value)
    assert "bound executor environment" in str(error.value)
    assert "validation gaps" in str(error.value)
    assert not Path(entry["worker_payload_path"]).exists()


def test_synthesis_publication_plan_cannot_be_replaced(tmp_path: Path) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    plan_path = Path(entry["dispatch"]["synthesis_plan_reference"]["path"])
    plan_path.chmod(0o644)
    plan_path.write_text("{}")
    with pytest.raises(ValueError, match="plan digest differs"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("kind", ["artifact_path", "metadata_path"])
def test_synthesis_publication_rejects_tampered_predecessor(tmp_path: Path, kind: str) -> None:
    entry, _bundle, payload = _synthesis_fixture(tmp_path)
    path = Path(entry["dispatch"]["synthesis_sources"][0][kind])
    original = path.read_bytes()
    if kind == "artifact_path":
        path.write_bytes(original + b"\nTampered predecessor.\n")
        diagnostic = "digest"
    else:
        metadata = json.loads(original)
        metadata["normalized_record"]["status"] = "completed"
        path.write_text(json.dumps(metadata))
        diagnostic = "normalized record does not match"
    with pytest.raises(ValueError, match=diagnostic):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    path.write_bytes(original)
    _publish(entry, payload)


def _compile_reused_syntheses_and_finalize(tmp_path: Path, plan: GraphPlan, reused: list[dict[str, str]]) -> None:
    """Compile synthesis workers with reused evidence and assert that finalization produces a complete proof."""
    materialized = runtime.materialize_dispatches(
        {
            "plan": _json_plan(plan),
            "source_state": ["scope", "worktree", "repository"],
            "repository_root": str(SKILL_ROOT.parents[2]),
            "artifact_store": str(tmp_path / "replan"),
            "authorization": "review-only",
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": reused,
        }
    )
    state = materialized["source_state"]
    lifecycle = {"plan": _json_plan(plan), "source_state": state}
    lifecycle_path, dispatches_path, capture_path, journal = (
        tmp_path / name for name in ("lifecycle.json", "dispatches.json", "capture.json", "journal.jsonl")
    )
    lifecycle_path.write_text(json.dumps(lifecycle))
    dispatches_path.write_text(json.dumps(materialized))
    capture_path.write_text(json.dumps(dict(zip(("scope_fingerprint", "captured_worktree_fingerprint", "repository_state_fingerprint"), state, strict=True))))
    for entry in materialized["dispatches"]:
        if entry["dispatch"].get("mode") == "synthesis":
            Path(entry["artifact_path"]).unlink()
            Path(entry["metadata_path"]).unlink()
        else:
            source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
            runtime.append_journal_event(journal, lifecycle, runtime.JournalEventRequest(entry["node_id"], "accepted", source=source))
    for entry in materialized["dispatches"]:
        if entry["dispatch"].get("mode") != "synthesis":
            continue
        bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
        payload = _synthesis_payload(entry["dispatch"], bundle)
        for row in payload["predecessor_coverage"]:
            if row["evidence_id"] in {"review:audit-001", "review:audit-002"}:
                row["disposition"] = "reused"
        _publish(entry, payload)
        assert (
            runtime.main(
                [
                    "compile-node",
                    "--input",
                    str(lifecycle_path),
                    "--dispatches",
                    str(dispatches_path),
                    "--node-id",
                    entry["node_id"],
                    "--before-capture",
                    str(capture_path),
                    "--after-capture",
                    str(capture_path),
                    "--journal",
                    str(journal),
                    "--output",
                    str(tmp_path / f"{entry['node_id']}.compiled.json"),
                ]
            )
            == 0
        )
    proof_path = tmp_path / "proof.json"
    assert (
        runtime.main(
            [
                "finalize-proof",
                "--input",
                str(lifecycle_path),
                "--dispatches",
                str(dispatches_path),
                "--journal",
                str(journal),
                "--current-capture",
                str(capture_path),
                "--output",
                str(proof_path),
            ]
        )
        == 0
    )
    assert json.loads(proof_path.read_text())["graph_proof_status"] == "complete"


@pytest.mark.parametrize("node_id", ["rust-synthesis", "repository-synthesis"])
def test_same_state_reused_audits_publish_in_synthesis(tmp_path: Path, node_id: str) -> None:
    _initial, initial_sources = _compile_materialized_evidence(tmp_path / "initial", handoff_catalog_id="python.notebook")
    by_node = _source_by_node(initial_sources)
    reused = [by_node["audit-001"], by_node["audit-002"]]
    before = {Path(source[key]): Path(source[key]).read_bytes() for source in reused for key in ("artifact_path", "metadata_path")}
    plan = _late_handoff_replan()
    _plan, fresh = _compile_materialized_evidence(tmp_path / "replan", plan=plan, reused_sources=reused)
    entry = json.loads((tmp_path / "replan" / f"{node_id}.worker-input.json").read_bytes())
    bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
    reused_ids = {"review:audit-001", "review:audit-002"}
    assert reused_ids <= {record["evidence_id"] for record in bundle["records"]}
    payload = _synthesis_payload(entry["dispatch"], bundle)
    for row in payload["predecessor_coverage"]:
        if row["evidence_id"] in reused_ids:
            row["disposition"] = "reused"
    artifact = Path(reused[0]["artifact_path"])
    artifact.write_bytes(before[artifact] + b"\nTampered reused audit.\n")
    with pytest.raises(ValueError, match="artifact digest"):
        _publish(entry, payload)
    assert not Path(entry["worker_payload_path"]).exists()
    artifact.write_bytes(before[artifact])
    _publish(entry, payload)
    state = entry["dispatch"]["source_state"]
    content, metadata = runtime.compile_review(
        {"dispatch": {**entry["dispatch"], "before_state": state, "after_state": state, "synthesis_bundle": bundle}, "payload": payload}
    )
    Path(entry["artifact_path"]).write_bytes(content)
    Path(entry["metadata_path"]).write_text(json.dumps(metadata))
    proof = runtime.finalize_proof({"plan": _json_plan(plan), "source_state": state, "current_source_state": state, "sources": [*reused, *fresh]})
    assert proof["status"] == "complete", proof["blockers"]
    entries = {path.name.removesuffix(".worker-input.json"): json.loads(path.read_bytes()) for path in (tmp_path / "replan").glob("*.worker-input.json")}
    continued = runtime.materialize_dispatches(
        {
            "plan": _json_plan(plan),
            "source_state": state,
            "repository_root": str(SKILL_ROOT.parents[2]),
            "artifact_store": str(tmp_path / "continuation"),
            "authorization": "review-only",
            "state_verification_command": "capture_scope.py --mode baseline",
            "sources": runtime._continuation_synthesis_sources(entries),
        },
        preserved_entries={key: value for key, value in entries.items() if key != node_id},
    )
    replacement = next(item for item in continued["dispatches"] if item["node_id"] == node_id)
    _publish(replacement, payload)
    _compile_reused_syntheses_and_finalize(tmp_path, plan, reused)
    assert all(path.read_bytes() == original for path, original in before.items())


@pytest.mark.parametrize("unexecuted", [False, True])
def test_separate_hosted_evidence_and_required_unexecuted_matrix(tmp_path: Path, unexecuted: bool) -> None:
    document = _sparse_plan_document()
    hosted = {**document["validation_requirements"][0], "requirement_id": "hosted-linux", "platform": "linux-x64", "baseline": False}
    if unexecuted:
        hosted.update(commands=[], working_directories=[], canonical_recipe=None, planning_blocker="Hosted runner unavailable")
    document["validation_requirements"].append(hosted)
    plan = plan_from_document(document, catalog_path=ROUTING_CATALOG, skill_roots=(SKILL_ROOT,), repository_root=SKILL_ROOT.parents[2])
    hosted_unit = next(unit for unit in plan.coalesced_validation_units if "hosted-linux" in unit.requirement_ids)
    store = tmp_path / "proof"
    _compile_materialized_evidence(store, plan=plan, skip_node_ids=(hosted_unit.node_id,) if unexecuted else ())
    if unexecuted:
        validator = json.loads((store / f"{hosted_unit.node_id}.worker-input.json").read_bytes())
        dispatch = {
            **validator["dispatch"],
            "before_state": document["validation_requirements"][0]["source_state"],
            "after_state": document["validation_requirements"][0]["source_state"],
        }
        blocked = {"schema_version": 4, "status": "blocked", "executions": [], "limitations": ["Hosted runner unavailable"]}
        content, metadata = runtime.compile_validation({"dispatch": dispatch, "payload": blocked})
        Path(validator["artifact_path"]).write_bytes(content)
        Path(validator["metadata_path"]).write_text(json.dumps(metadata))
    entry = json.loads((store / "repository-synthesis.worker-input.json").read_bytes())
    bundle = runtime._synthesis_publication_bundle(entry["dispatch"])
    payload = _synthesis_payload(entry["dispatch"], bundle)
    assert len(payload["validation_reconciliation"]) == 2
    assert {row["platform"] for row in payload["validation_reconciliation"]} == {"current host", "linux-x64"}
    if unexecuted:
        for row in payload["predecessor_coverage"]:
            if row["evidence_id"] == f"validation:{hosted_unit.node_id}":
                row["disposition"] = "blocked"
        next(row for row in payload["validation_reconciliation"] if row["platform"] == "linux-x64")["execution_mode"] = "unexecuted"
        with pytest.raises(ValueError, match="validation gaps"):
            _publish(entry, payload)
        payload.update(status="blocked", readiness_verdict="blocked", limitations=["Required hosted matrix remains unexecuted"])
    _publish(entry, payload)
    dispatch = {**entry["dispatch"], "before_state": bundle["source_state"], "after_state": bundle["source_state"], "synthesis_bundle": bundle}
    _content, metadata = runtime.compile_review({"dispatch": dispatch, "payload": payload})
    assert metadata["normalized_record"]["readiness_verdict"] == ("blocked" if unexecuted else "ready")


@pytest.mark.parametrize("dependency", ["/external/unknown.md", "/repository/AGENTS.md"])
def test_coverage_reports_schema_and_provenance_before_corrected_publication(dispatch_set: dict[str, Any], dependency: str) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    payload["nearby_contract_owners"].append(dependency)
    payload["coverage_units"] = [
        {"unit_id": "complete-audit", "owned_paths": entry["dispatch"]["owned_paths"], "dependency_paths": ["AGENTS.md"], "finding_indices": []}
    ]
    with pytest.raises(ValueError, match="dependency_uncertainty") as failure:
        _publish(entry, payload)
    diagnostic = str(failure.value)
    assert "dependency_uncertainty" in diagnostic
    assert dependency in diagnostic
    assert "recorded spelling" in diagnostic
    assert all(path in diagnostic for path in entry["dispatch"]["required_read_paths"])
    assert not Path(entry["worker_payload_path"]).exists()
    payload["coverage_units"][0].update(dependency_uncertainty="", dependency_paths=list(payload["nearby_contract_owners"]))
    receipt = _publish(entry, payload)
    assert receipt["worker_payload_path"] == entry["worker_payload_path"]
    assert json.loads(Path(entry["worker_payload_path"]).read_bytes()) == payload


@pytest.mark.parametrize("keep", [True, False])
def test_nested_dependency_stays_with_its_coverage_unit(dispatch_set: dict[str, Any], *, keep: bool) -> None:
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    owned = entry["dispatch"]["owned_paths"]
    paths = payload["nearby_contract_owners"]
    assert paths
    assert len(owned) >= 2
    first = {"unit_id": "first", "owned_paths": owned[:1], "dependency_paths": [[paths[0]]], "dependency_uncertainty": "", "finding_indices": []}
    payload["coverage_units"] = [first, {**first, "unit_id": "rest", "owned_paths": owned[1:], "dependency_paths": paths}]
    with pytest.raises(runtime.SchemaValidationError, match="dependency_paths"):
        _publish(entry, payload)
    first["dependency_paths"] = paths[:1] if keep else []
    if keep:
        assert _publish(entry, payload)["status"] == "published"
    else:
        with pytest.raises(ValueError, match="publication correction"):
            _publish(entry, payload)


@pytest.mark.parametrize("recipe_case", ["same-unit-duplicate", "other-unit-duplicate", "other-unit-missing"])
def test_coverage_keeps_recipe_diagnostics_when_another_field_is_malformed(dispatch_set: dict[str, Any], recipe_case: str) -> None:
    """A structural error must not hide independently checkable recipe defects."""
    entry = next(item for item in dispatch_set["dispatches"] if item["dispatch"].get("mode") == "audit")
    payload = _compact_audit_payload(entry)
    owned = entry["dispatch"]["owned_paths"]
    payload["coverage_units"] = [
        {"unit_id": "malformed", "owned_paths": owned[:1], "dependency_paths": None, "dependency_uncertainty": "", "finding_indices": []},
        {"unit_id": "well-formed", "owned_paths": owned[1:], "dependency_paths": ["justfile"], "dependency_uncertainty": "", "finding_indices": []},
    ]
    unit = payload["coverage_units"][0 if recipe_case == "same-unit-duplicate" else 1]
    recipe = {"path": "missing.just" if recipe_case == "other-unit-missing" else "justfile", "recipes": ["check"]}
    unit["recipe_dependencies"] = [recipe] if recipe_case == "other-unit-missing" else [recipe, dict(recipe)]
    with pytest.raises(ValueError, match="dependency_paths") as failure:
        _publish(entry, payload)
    assert "recipe dependencies must uniquely name inspected dependency paths" in str(failure.value)
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("bad_location", [False, True])
def test_missing_doi_working_directory_is_rejected_before_publication(tmp_path: Path, *, bad_location: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    if bad_location:
        payload["findings"] = [{"location": "unread.py:2", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}]
    request = payload["validation_requirements"][0]
    root = Path(request["working_directory"])
    request.update(working_directory=str(root / "missing"), doi_check={"markdown": str(root / "REFERENCES.md")})
    original = _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(runtime.SchemaValidationError, match="working directory") as failure:
        runtime.publish_worker_payload_bytes(contract, original)
    *locations, diagnostic = failure.value.diagnostics
    assert [item.path for item in locations] == (["$.findings[0].location"] if bad_location else [])
    assert diagnostic.path == "$.validation_requirements[0].doi_check"
    assert diagnostic.code == "doiCheck"
    assert getattr(failure.value, "retry_allowed", None) is False
    assert not Path(entry["worker_payload_path"]).exists()
    assert (tmp_path / "first.json").read_bytes() == original


@pytest.mark.parametrize("source", ["REFERENCES.md", "CITATION.cff"])
def test_correction_binds_original_doi_inputs(tmp_path: Path, source: str) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    request = payload["validation_requirements"][0]
    request["doi_check"]["citation_cff"] = "CITATION.cff"
    if source == "CITATION.cff":
        request["working_directory"] = "."
    payload["findings"] = [{"location": "absent.py:1", "severity": "P2", "summary": "Issue", "evidence": "Fixture", "remediation": "Fix"}]
    before = _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(runtime.SchemaValidationError, match="location"):
        runtime.publish_worker_payload_bytes(contract, before)
    (receipt,) = runtime.stdin_rejections(contract)
    retained = receipt.read_bytes()
    assert json.loads(retained)["retry_allowed"] is True
    path = Path(entry["dispatch"]["repository_root"]) / source
    path.write_bytes(path.read_bytes().replace(b"zenodo.123", b"zenodo.456"))
    payload["findings"][0]["location"] = f"{payload['files_inspected'][0]}:1"
    with pytest.raises(ValueError, match="DOI inputs changed"):
        runtime.publish_worker_payload_bytes(contract, _submission(entry, payload, tmp_path / "second.json"))
    assert receipt.read_bytes() == retained
    assert (tmp_path / "first.json").read_bytes() == before
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("stage", ["publication", "expansion"])
def test_late_sibling_artifact_cannot_claim_publication_inputs(tmp_path: Path, stage: str) -> None:
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=_doi_repository(tmp_path))
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    contract = json.loads(Path(entry["worker_payload_contract_path"]).read_bytes())
    payload = _doi_payload(entry)
    store = Path(entry["worker_payload_path"]).parent
    submission = store / "submission.json"
    sibling = {**_late_validation_requirement(), "working_directory": entry["dispatch"]["repository_root"], "commands": ["coverage json"]}
    if stage == "publication":
        sibling["output_paths"] = [str(submission)]
    payload["validation_requirements"].append(sibling)
    before = _submission(entry, payload, submission)
    if stage == "publication":
        with pytest.raises(ValueError, match="retained review evidence"):
            runtime.publish_worker_payload_bytes(contract, before)
        assert submission.read_bytes() == before
        assert not Path(entry["worker_payload_path"]).exists()
        return
    runtime.publish_worker_payload_bytes(contract, before)
    _accept_doi_audit(lifecycle, entries, paths, entry, payload)
    args = Namespace(dispatches=paths["dispatches"], current_capture=paths["current-capture"], journal=paths["journal"])
    proposal = _doi_proposal()
    addition = {
        **_late_validation_plan(),
        "working_directories": [sibling["working_directory"]],
        "commands": sibling["commands"],
        "isolation_root": str(store),
        "allowed_artifacts": [{"path": str(submission), "kind": "report", "repository_status": "outside-repository"}],
    }
    expansion = {**lifecycle, "artifact_store": str(tmp_path / "expanded"), "validation_requirements": [proposal, addition]}
    with pytest.raises(ValueError, match="retained review evidence"):
        runtime.reconcile_validation_requirements(expansion, args)
    assert submission.read_bytes() == before
    assert not Path(expansion["artifact_store"]).exists()


@pytest.mark.parametrize(("defect", "drift"), [("object", False), ("object", True), ("nested", True), ("missing-id", False)])
def test_schema_repair_preserves_the_original_doi_snapshot(tmp_path: Path, defect: str, *, drift: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    (requirement,) = payload["validation_requirements"]
    if defect == "object":
        payload["validation_requirements"] = requirement
    elif defect == "nested":
        payload["validation_requirements"] = [[requirement]]
    else:
        del requirement["requirement_id"]
    original = _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(runtime.SchemaValidationError) as error:
        runtime.publish_worker_payload_bytes(contract, original)
    assert getattr(error.value, "retry_allowed", None) is True
    (receipt,) = runtime.stdin_rejections(contract)
    retained = receipt.read_bytes()
    payload["validation_requirements"] = [requirement]
    requirement["requirement_id"] = "doi-metadata"
    if drift:
        (Path(requirement["working_directory"]) / "REFERENCES.md").write_bytes(b"DOI: 10.1234/changed")
    corrected = _submission(entry, payload, tmp_path / "second.json")
    target = Path(entry["worker_payload_path"])
    if drift:
        with pytest.raises(ValueError, match="DOI inputs changed"):
            runtime.publish_worker_payload_bytes(contract, corrected)
        assert not target.exists()
    else:
        assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
        assert target.read_bytes() == corrected
    assert receipt.read_bytes() == retained
    assert (tmp_path / "first.json").read_bytes() == original


def test_publication_never_collapses_parent_across_symlink(tmp_path: Path) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    (requirement,) = payload["validation_requirements"]
    root = Path(requirement["working_directory"])
    nested = root / "other" / "sub"
    nested.mkdir(parents=True)
    (root / "link").symlink_to(nested, target_is_directory=True)
    (nested.parent / "REFERENCES.md").write_bytes(b"DOI: 10.1234/actual")
    requested = "link/../REFERENCES.md"
    assert not (root / requested).samefile(root / "REFERENCES.md")
    requirement["doi_check"]["markdown"] = requested
    original = _submission(entry, payload, tmp_path / "first.json")
    with pytest.raises(runtime.SchemaValidationError, match="parent traversal"):
        runtime.publish_worker_payload_bytes(contract, original)
    assert not Path(entry["worker_payload_path"]).exists()
    assert (tmp_path / "first.json").read_bytes() == original


_NestedField = Literal["findings", "severity", "validation_limits", "commands", "commands_executed"]


@pytest.mark.parametrize("field", get_args(_NestedField))
def test_repairing_nested_arrays_cannot_rewrite_evidence(tmp_path: Path, field: _NestedField) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    owner = payload
    if field == "commands":
        owner = _late_validation_requirement()
        payload["validation_requirements"].append(owner)
    finding: dict[str, Any] = {
        "severity": "P1",
        "location": f"{payload['files_inspected'][0]}:1",
        "summary": "Blocking",
        "evidence": "Fixture",
        "remediation": "Fix",
    }
    if field == "severity":
        payload["findings"] = [finding]
        owner = finding
    evidence: dict[str, Any] = {
        "findings": [finding],
        "severity": "P1",
        "validation_limits": [{"requirement_id": "doi-metadata", "status": "failed", "reason": "Failure", "environment": "current host"}],
        "commands": ["uv build"],
        "commands_executed": ["cat " + shlex.quote(payload["files_inspected"][0])],
    }
    owner[field] = [evidence[field]]
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    before = _submission(entry, payload, first)
    with pytest.raises(runtime.SchemaValidationError):
        runtime.publish_worker_payload_bytes(contract, before)
    if field == "severity":
        owner[field] = evidence[field]
    else:
        owner[field][:1] = evidence[field]
    corrected = _submission(entry, payload, second)
    changed = deepcopy(payload)
    match field:
        case "findings" | "severity":
            changed["findings"][0]["severity"] = "P3"
        case "validation_limits":
            changed[field][0]["status"] = "delegated"
        case "commands":
            changed["validation_requirements"][1][field] = ["true"]
        case "commands_executed":
            changed[field].pop(0)
    second.write_bytes(json.dumps(changed).encode())
    with pytest.raises(ValueError, match="publication correction"):
        runtime.review_worker_payload_write(contract, second.read_bytes())
    second.write_bytes(corrected)
    assert runtime.publish_worker_payload_bytes(contract, corrected)["status"] == "published"
    assert first.read_bytes() == before
    assert Path(entry["worker_payload_path"]).read_bytes() == corrected


@pytest.mark.parametrize(
    ("adverse", "redirect", "explicit"),
    [
        (False, "valid", False),
        (False, "absent", True),
        ([False], "changed", False),
        ([[False]], "valid", True),
        ("false", "absent", False),
        (" ", "valid", False),
        (0, "changed", True),
    ],
)
def test_adverse_attestation_cannot_be_retracted(tmp_path: Path, adverse: object, *, redirect: str, explicit: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    payload["command_policy_attested"] = adverse
    first = tmp_path / "submission.json"
    original = _submission(entry, payload, first) if redirect != "absent" else json.dumps(payload).encode()
    if redirect == "changed":
        first.write_bytes(original + b"\n")
    submit = runtime.persist_worker_payload_bytes if explicit else runtime.publish_worker_payload_bytes
    options = {"approval_identity": "sha256:" + "0" * 64} if explicit else {}
    with pytest.raises(runtime.SchemaValidationError, match="command_policy_attested") as error:
        submit(contract, original, **options)
    assert getattr(error.value, "retry_allowed", None) is False
    (receipt,) = runtime.stdin_rejections(contract)
    before = receipt.read_bytes()
    assert runtime.canonical_json(json.loads(before)["payload"]) == runtime.canonical_json(payload)
    payload["command_policy_attested"] = True
    corrected = _submission(entry, payload, tmp_path / "correction.json")
    with pytest.raises(ValueError, match="publication correction"):
        runtime.publish_worker_payload_bytes(contract, corrected)
    assert receipt.read_bytes() == before
    if redirect != "absent":
        assert first.read_bytes() == original + (b"\n" if redirect == "changed" else b"")
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize(
    ("field", "file_input", "adverse"),
    [
        ("source_mutated", False, True),
        ("git_mutated", True, True),
        ("source_mutated", True, [True]),
        ("git_mutated", False, "true"),
        ("source_mutated", False, 1),
    ],
)
def test_unknown_mutation_facts_survive_schema_repair(tmp_path: Path, field: str, adverse: object, *, file_input: bool) -> None:
    entry, contract, payload = _doi_submission(tmp_path)
    payload[field] = adverse
    before = _submission(entry, payload, tmp_path / "original.json") if file_input else json.dumps(payload, indent=2).encode()
    with pytest.raises(runtime.SchemaValidationError, match=field) as failure:
        runtime.publish_worker_payload_bytes(contract, before)
    assert getattr(failure.value, "retry_allowed", None) is False
    (receipt,) = runtime.stdin_rejections(contract)
    retained = receipt.read_bytes()
    assert json.loads(retained)["payload_digest"] == runtime.digest_bytes(before)
    del payload[field]
    with pytest.raises(ValueError, match="publication correction"):
        runtime.publish_worker_payload_bytes(contract, _submission(entry, payload, tmp_path / "corrected.json"))
    assert receipt.read_bytes() == retained
    assert not Path(entry["worker_payload_path"]).exists()


@pytest.mark.parametrize("directory", [".", "nested path", "absolute", "different", "../escape", "alias", "a//b"])
def test_late_working_directory_publication_and_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    root = _doi_repository(tmp_path)
    nested = root / "nested path"
    nested.mkdir()
    if directory == "alias":
        (root / "alias").symlink_to(nested, target_is_directory=True)
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=root)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _compact_audit_payload(entry)
    raw = str(nested) if directory == "absolute" else "." if directory == "different" else directory
    commands = ["true", "false"]
    payload["validation_requirements"] = [{**_late_validation_requirement(), "commands": commands, "working_directory": raw}]
    monkeypatch.chdir(tmp_path)
    if directory in {"../escape", "alias", "a//b"}:
        with pytest.raises(ValueError, match="working_directory"):
            _publish(entry, payload)
        assert not Path(entry["worker_payload_path"]).exists()
        return
    _publish(entry, payload)
    saved = Path(entry["worker_payload_path"]).read_bytes()
    source = _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
    args = Namespace(journal=paths["journal"], dispatches=paths["dispatches"], current_capture=paths["current-capture"])
    assert runtime.reconcile_validation_requirements(lifecycle, args)["status"] == "requires-expansion"
    planned = "nested path" if directory == "different" else raw
    requirement = {**_late_validation_plan(), "commands": commands, "working_directories": [planned, planned]}
    request = {**lifecycle, "artifact_store": str(tmp_path / "expanded"), "validation_requirements": [requirement]}
    if directory == "different":
        with pytest.raises(ValueError, match="identity-conflict"):
            runtime.reconcile_validation_requirements(request, args)
        return
    expanded = runtime.reconcile_validation_requirements(request, args)
    assert expanded["validation_reconciliation"]["blockers"] == []
    unit = expanded["lifecycle_input"]["plan"]["coalesced_validation_units"][-1]
    assert unit["working_directories"] == [str(root / raw)] * 2
    assert Path(entry["worker_payload_path"]).read_bytes() == saved
    record = json.loads(Path(source["metadata_path"]).read_bytes())["normalized_record"]
    assert record["validation_requirements"][0]["working_directory"] == str(root / raw)
    # Pre-normalization audits keep the exact sealed relative request and its digest.
    legacy = {**record, "validation_requirements": payload["validation_requirements"]}
    reconciled = runtime._validation_reconciliation(runtime._graph_plan(expanded["lifecycle_input"]["plan"]), [legacy])
    assert reconciled["blockers"] == []
    assert reconciled["requirements"][0]["requirement_digest"] == runtime.digest_json(payload["validation_requirements"][0])
    assert legacy["validation_requirements"][0]["working_directory"] == raw


@pytest.mark.parametrize("directory", ["src/", "../escape", "link"])
def test_unsafe_legacy_directory_preserves_reconciliation_blocker(tmp_path: Path, directory: str) -> None:
    root = _doi_repository(tmp_path)
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    lifecycle, _, _ = _continuation_fixture(tmp_path, repository=root)
    plan = runtime._graph_plan(lifecycle["plan"])
    request = {**_late_validation_requirement(), "working_directory": directory}
    planned = {**request, "requirement_id": plan.coalesced_validation_units[0].requirement_ids[0]}
    record = {"evidence_id": "legacy", "status": "no-findings", "validation_requirements": [request, planned]}
    reconciliation = runtime._validation_reconciliation(plan, [record])
    assert len(reconciliation["blockers"]) == 2
    assert {item["resolution"] for item in reconciliation["requirements"]} == {"requires-expansion", "identity-conflict"}
    assert {item["requirement_digest"] for item in reconciliation["requirements"]} == {runtime.digest_json(item) for item in (request, planned)}


@pytest.mark.parametrize("directory", [".", "./"])
def test_expand_sealed_relative_audit_from_legacy_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    """Produce the old artifact, metadata and journal together before switching back to the current reader."""
    root = _doi_repository(tmp_path)
    lifecycle, entries, paths = _continuation_fixture(tmp_path, repository=root)
    entry = next(item for item in entries["dispatches"] if item["dispatch"]["mode"] == "audit")
    payload = _compact_audit_payload(entry)
    requirement = {**_late_validation_requirement(), "working_directory": directory, "commands": ["true", "false"]}
    payload["validation_requirements"] = [requirement]
    compile_review = runtime._compile_review

    def legacy_compile(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
        content, metadata = compile_review(document)
        metadata.pop("validation_repository_root", None)
        return content, metadata

    # The old producer copied the request verbatim into both the report and its record.
    with monkeypatch.context() as legacy:
        legacy.setattr(runtime, "validation_directory", lambda raw, *_args, **_kwargs: raw)
        legacy.setattr(runtime, "_compile_review", legacy_compile)
        _publish(entry, payload)
        source = _accept({**lifecycle, "journal_path": paths["journal"]}, entry, payload)
    sealed = [Path(entry["worker_payload_path"]), Path(source["artifact_path"]), Path(source["metadata_path"]), paths["journal"]]
    original = {path: path.read_bytes() for path in sealed}
    metadata = json.loads(original[Path(source["metadata_path"])])
    assert "validation_repository_root" not in metadata
    assert metadata["normalized_record"]["validation_requirements"] == [requirement]
    monkeypatch.chdir(tmp_path)
    args = Namespace(journal=paths["journal"], dispatches=paths["dispatches"], current_capture=paths["current-capture"])
    assert runtime.reconcile_validation_requirements(lifecycle, args)["status"] == "requires-expansion"
    plan = {**_late_validation_plan(), "commands": requirement["commands"], "working_directories": [".", "."]}
    result = runtime.reconcile_validation_requirements({**lifecycle, "artifact_store": str(tmp_path / "expanded"), "validation_requirements": [plan]}, args)
    reconciliation = result["validation_reconciliation"]
    assert reconciliation["blockers"] == []
    assert reconciliation["requirements"][0]["requirement_digest"] == runtime.digest_json(requirement)
    assert result["lifecycle_input"]["plan"]["coalesced_validation_units"][-1]["working_directories"] == [str(root)] * 2
    assert {path: path.read_bytes() for path in sealed} == original
