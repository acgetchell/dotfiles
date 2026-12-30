"""Materialize, compile, schedule, and verify deterministic review-graph artifacts."""

__lazy_modules__ = ("review_graph_citations",)

import argparse
import base64
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import unicodedata
from collections import ChainMap, Counter
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, assert_never, cast

from capture_scope import captured_head_changes, live_index_fingerprint
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, run_command_bytes
from review_graph_artifact_read import ArtifactRead, artifact_command, staged_inspection_bytes
from review_graph_bench import benchmark_identity, benchmark_recipes, equivalent_recipe
from review_graph_bootstrap import bootstrap_document, recapture_selection
from review_graph_citations import DoiInputs, DoiPlan, DoiRequest, ParsedBibliography, require_fresh_doi_report
from review_graph_commit import (
    commit_node_reasons,
    history_files,
    native_target,
    pin_independent_rechecks,
    reconciliation_policy,
    replacement_native_units,
    verify_commit_identity,
    verify_live_commit,
    verify_native_results,
)
from review_graph_continuation import MissingIntermediateCapture, NextReadyAction, ReconcileValidationAction, ValidationRecoveryAction
from review_graph_control import (
    control_marker_paths,
    exclusive_regular_lock,
    extend_run_control,
    journal_lock_path,
    preparing_generation,
    read_control_document,
    read_control_file,
    require_run_control,
    run_control_lock,
    run_control_repository,
    verify_run_control,
)
from review_graph_coverage import (
    combined_findings,
    coverage_decision_report,
    coverage_decisions,
    coverage_diagnostics,
    coverage_execution_view,
    merge_artifact_reads,
    reused_dependency_paths,
    reused_paths,
    rust_style_candidates,
    validate_coverage_units,
)
from review_graph_discovery import SourceDiscovery, discovery_context
from review_graph_doi import (
    ReviewInputs,
    accepted_doi_inputs,
    delivery_doi_review,
    inspect_canonical_recheck,
    matches_report_output,
    plan_validation_outputs,
    recheck_transport,
    report_path_key,
    require_captured_doi_inputs,
)
from review_graph_doi_gate import SoftwareDoiRecheck, journal_resolutions, resolved_records
from review_graph_eligibility import compact_eligibility, reuse_eligibility
from review_graph_executor import executor_permissions, remedied_features
from review_graph_files import (
    Publications,
    directory_lock,
    fsync_directory as _fsync_directory,
    locked_file,
    note_cleanup_failure,
    open_regular_file,
    publish_bytes_once,
    publish_files_once,
    require_coordinator_host,
    rollback_locked_store,
    rollback_publications,
    rollback_store,
    sync_artifact_tree,
)
from review_graph_git import (
    audit_git_context,
    discovery_reconciliation,
    intervening_metadata_blockers,
    metadata_audit_blockers,
    refresh_comparison_scope,
    validate_git_dependencies,
)
from review_graph_git_objects import GitPathIdentity, git_object_id
from review_graph_handoffs import audit_observations, capture_request, source_observations, validation_observations
from review_graph_hosted import hosted_coverage
from review_graph_independent import CHECK_LABELS, SCHEMA as _INDEPENDENT_PAYLOAD_SCHEMA, check_blockers, render_independent_payload
from review_graph_instruction_delta import reconcile_instructions, resolved_unit, retained_input_texts
from review_graph_instructions import instruction_context, instruction_preflight, load_manifest, read_demand
from review_graph_integrity import canonical_json, changed_identity_keys, digest_bytes, digest_json, parse_sha256_digest
from review_graph_isolation import (
    ISOLATION_INSTRUCTIONS,
    IsolationPublicationError,
    IsolationViolationError,
    artifact_selectors,
    forbidden_artifacts,
    group_artifacts,
    isolation_violations,
)
from review_graph_lifecycle import ComprehensiveRestart, ControlReference, RepairBudgetExtension, ReviewLifecycle, SourceRestart, lifecycle_from_document
from review_graph_metrics import projected_waves, source_demand
from review_graph_path_inventory import captured_path_inventory, dependency_paths, restore_path_inventory
from review_graph_phases import pending_validation_barrier, phase_accounting, require_validation_barrier, validate_validation_barrier
from review_graph_plan import (
    _COMPACT_ROUTING_OVERRIDE_FIELDS,
    _REVIEW_RESULT_SECTIONS,
    _VALIDATION_RESULT_SECTIONS,
    DEFAULT_ROUTING_CATALOG,
    DEFAULT_SKILL_ROOT,
    EVIDENCE_SCHEMA_VERSION,
    MAX_NATIVE_RESULT_BYTES,
    MAX_NATIVE_SECTION_BYTES,
    NATIVE_EVIDENCE_BLOCK_CLOSE,
    NATIVE_EVIDENCE_BLOCK_OPEN,
    PLANNING_SCHEMA,
    ROUTING_DISPOSITIONS,
    VALIDATION_ARTIFACT_DIGEST_MODES,
    ArtifactPayload,
    ExecutionEpoch,
    ExecutionProfile,
    FingerprintEvidence,
    GraphPlan,
    NativeHeadings,
    RepositoryReviewProof,
    ReusedReviewEvidencePlan,
    ReviewEvidence,
    ReviewEvidenceExpectation,
    RoutingDecision,
    RoutingDiscovery,
    TrustedArtifactVerifier,
    ValidationArtifact,
    ValidationEvidence,
    ValidationEvidenceExpectation,
    ValidationEvidenceMapping,
    ValidationExclusion,
    ValidationRecovery,
    ValidationRequirement,
    ValidationRequirementBinding,
    ValidationUnit,
    WorkerBudget,
    WorkerNode,
    _bind_worker_node_provenance,
    _file_identity_digest,
    _native_field_values,
    _native_fingerprint_proof_blockers,
    _native_mutation_blockers,
    _native_record_fields,
    _native_records,
    _native_repository_path_list,
    _normalized_repository_paths,
    _partition_execution_epochs,
    _review_native_result_blockers,
    _schedule_with_barriers,
    _scheduling_nodes,
    _skill_loading_fields,
    _synthesis_reused_evidence_ids,
    _validation_environment_identity,
    _validation_ledger_expected_fields,
    _validation_native_result_blockers,
    _validation_nodes,
    _validation_plan_expected_body,
    _validation_requirements_expected_body,
    _verified_artifact_status,
    assess_evidence_bundle,
    assess_review_evidence,
    assess_validation_evidence,
    build_routing_projection,
    coalesce_review_requirements,
    coalesce_validation_requirements,
    create_artifact_manifest,
    doi_execution,
    graph_plan_digest,
    independent_nodes_from_routing,
    is_whole_repository,
    load_routing_catalog,
    plan_doi_check,
    plan_from_document,
    repository_review_proof_expectation,
    required_routing_texts,
    review_requirements_from_routing,
    review_source_state_blockers,
    validate_worker_dag,
    validation_command_field,
    validation_directory,
    validation_evidence_expectation,
    validation_execution_result_blockers,
    validation_operation,
    validation_requirements_from_document,
)
from review_graph_preflight import (
    cache_observation,
    inspect_executor_executables,
    inspect_launches,
    outputs_overlap,
    recipe_guidance,
    shared_cache_warnings,
    unclaimed_caches,
    validation_warnings,
)
from review_graph_provenance import INSPECTED_PATHS_POINTER, canonical_worker_payload, independent_scope_body, metadata_transition_reference, review_scope_body
from review_graph_read_provenance import (
    MissingReadProvenanceError,
    bind_publication_inputs,
    bind_runtime_reads,
    correction_owner,
    incomplete_finding_diagnostics,
    isolation_attempts,
    normalized_read_provenance,
    permits_attestation_repair,
    preserves_field,
    preview_retry_state,
    publication_files,
    read_stdin_rejection,
    rejected_entries,
    rejected_payload,
    rejected_read_ledgers,
    stdin_rejections,
)
from review_graph_reads import command_read_paths
from review_graph_receipts import artifact_reference, launch_manifest, stage_receipt
from review_graph_relocation import RELOCATION, checked_rule, depends_on_location, relocated_unit, require_unstarted
from review_graph_repair_followup import (
    finding_read_paths as _finding_read_paths,
    finding_source_path as _finding_source_path,
    repair_origin,
    verify_followup_finding,
    verify_followup_origin,
)
from review_graph_requirement_delta import reassessment_candidates, reconcile_requirements, verify_reassessment_candidates
from review_graph_results import (
    EvaluationBoundaryError,
    EvaluationRejection,
    RejectionKind,
    object_records as _records,
    parse_json_object,
    parse_json_value,
    read_json_object,
)
from review_graph_reuse import (
    AuditInputIdentity,
    AuditReuseTransition,
    AuthorizedGitContextTransition,
    CommitHandoffTransition,
    ExternalMetadataTransition,
    ExternalSourceTransition,
    InterleavedRepairTransition,
    MetadataTransition,
    ObservedSourceTransition,
    PostHandoffVerification,
    ReuseInputError,
    ScopedSourceChange,
    StagedExternalSourceTransition,
    StagedIndexSnapshot,
    metadata_states,
    metadata_transition,
    source_snapshot,
    verify_reuse_inputs,
)
from review_graph_scheduling import needs_fresh_judgment, select_execution_lanes
from review_graph_schema import (
    SchemaDiagnostic,
    SchemaValidationError,
    load_schema,
    require_schema,
    require_schema_definition,
    resolve_schema_ref,
    schema_diagnostics,
)
from review_graph_scope import capture_summary, excluded_paths, partial_coverage_units, scope_exclusions, specialist_inspections, validate_partial_obligations
from review_graph_session import RuntimeReference, current_execution_context, runtime_command, verify_current_snapshot, verify_snapshot
from review_graph_source_change import recapture_request, verify_live_snapshot, verify_live_source
from review_graph_source_index import navigation_bytes, source_excerpt
from review_graph_synthesis import synthesis_fields, validate_synthesis
from review_graph_timing import (
    completed_timing,
    timing_blocker,
    timing_documents,
    timing_evidence_paths,
    timing_prerequisite,
    timing_requires_verification,
    timing_shell,
    verify_doi_receipt,
    verify_saved_execution,
    verify_timing_receipts,
)
from review_graph_usage import digest as usage_digest, measure_call
from review_graph_user_instruction import frozen_user_instruction, user_read_identity, verified_user_instruction
from review_graph_validation import (
    VALIDATION_PAYLOAD_SCHEMA,
    ArtifactIdentity,
    FailedExecution,
    FailureKind,
    PassedExecution,
    RetainedExecution,
    ValidationPayload,
    ValidationRecord,
    ValidationStatus,
    VerifiedValidationRecord,
    bind_validation_payload,
)
from review_graph_validation_contracts import ContractBinding, load_contract_binding, object_fields, validation_reuse_prerequisite
from review_graph_validation_outputs import obligation_identity, output_path, private_output_blockers
from review_graph_views import (
    TIMING_LEDGER_INSTRUCTIONS,
    audit_coverage_guidance,
    bind_execution_instructions,
    execution_view_bytes,
    independent_publication_guidance,
    materialization_renderer,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
    from typing import IO, BinaryIO, Literal

    from review_graph_lifecycle import RunControlBinding
    from review_graph_reuse import ReviewSourceSnapshot

_READ_ONLY_MODES = frozenset({"audit", "revalidation", "synthesis"})
_REVIEW_MODES = _READ_ONLY_MODES | {"fix"}
_REVIEW_STATUSES = frozenset({"blocked", "completed", "no-findings"})
_SEVERITIES = frozenset({"P0", "P1", "P2", "P3"})
_FINDING_TEXT_FIELDS = ("location", "summary", "evidence", "remediation")
_JOURNAL_STATUSES = frozenset({"accepted", "awaiting-replan", "blocked", "in-flight", "invalidated"})
_SCHEMA_ROOT = Path(__file__).resolve().parents[1] / "references" / "schemas"
_REVIEW_PAYLOAD_SCHEMA = _SCHEMA_ROOT / "review-payload.schema.json"
_SYNTHESIS_PAYLOAD_SCHEMA = _SCHEMA_ROOT / "synthesis-payload.schema.json"
_RUNTIME_OPERATION_INPUT_SCHEMA = _SCHEMA_ROOT / "runtime-operation-inputs.schema.json"
_RUNTIME_OPERATION_EXAMPLES = Path(__file__).resolve().parents[1] / "references" / "runtime-operation-examples-v1.json"
_INITIAL_JOURNAL_HELP = (
    "execution JSONL path; a missing or zero-byte file is an empty journal, while any nonempty file must contain canonical records without blank lines"
)
_COMPILER_BY_MODE = {
    "audit": "compile-review",
    "fix": "compile-review",
    "independent-review": "compile-independent-review",
    "revalidation": "compile-review",
    "synthesis": "compile-review",
    "validation": "compile-validation",
}
_INDEPENDENT_NATIVE_SECTIONS = ("## Scope Inspected", "## Findings", "## No-Finding Evidence", "## Routing Handoffs", "## Fingerprint Proof", "## Git State")
_JOURNAL_EVENT_KEYS = frozenset(
    {
        "affected_node_ids",
        "event_digest",
        "evidence",
        "node_id",
        "plan_digest",
        "previous_event_digest",
        "reason",
        "schema_version",
        "sequence",
        "source_state",
        "status",
    }
)
_JOURNAL_EVIDENCE_KEYS = frozenset({"artifact_digest", "artifact_id", "evidence_id", "evidence_status", "normalized_record_digest"})
_BOUNDED_WORKSPACE_DIRECTORY_NAMES = frozenset(
    {".cache", ".gradle", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".venv", "build", "node_modules", "target"}
)
_BOUNDED_WORKSPACE_ENTRY_LIMIT = 256
_BOUNDED_WORKSPACE_POLICY = "bounded-directory-metadata-v3"
_RECURSIVE_WORKSPACE_POLICY = "recursive-content-sha256-v2"
_RETAINED_WORKSPACE_POLICY = "retained-tree-metadata-v1"
_PLANNED_VALIDATION_IDENTITY_KEYS = frozenset(
    {
        "allowed_artifacts",
        "artifact_owner",
        "baseline",
        "canonical_recipe",
        "capture_command",
        "captured_paths",
        "commands",
        "doi_plan",
        "dependency_policy",
        "environment",
        "execution_strategy",
        "expected_workspace_effects",
        "features",
        "independence_basis",
        "isolation_root",
        "mutation_lock",
        "planning_blocker",
        "platform",
        "requested_scope",
        "required",
        "requires_isolation",
        "source_state",
        "toolchain",
        "working_directories",
    }
)
_PLANNED_VALIDATION_REFERENCE_KEYS = frozenset({"expected_evidence", "owner", "planned_validation_digest", "reason", "requirement_id"})
_PROPOSED_VALIDATION_REQUIREMENT_KEYS = frozenset(
    {"commands", "dependency_policy", "environment", "expected_evidence", "owner", "reason", "requirement_id", "working_directory"}
)


@dataclass(frozen=True)
class JournalEventRequest:
    """Runtime facts for one coordinator-owned lifecycle transition."""

    node_id: str
    status: str
    source: dict[str, Any] | None = None
    reason: str | None = None


class _ReviewCorrectionError(SchemaValidationError):
    """Collect independently identified repairs for the worker's single correction."""

    def __init__(self, schema: Path, locations: list[int], problems: list[SchemaDiagnostic], *, structural: tuple[SchemaDiagnostic, ...] = ()) -> None:
        self.doi_plans: dict[str, DoiPlan] | None = None
        self.retry_allowed = not problems
        self.locations = locations
        diagnostics = [
            SchemaDiagnostic(
                f"$.findings[{index}].location", "findingLocation", "requires one inspected primary path. Put other paths in evidence.", "src/module.py:12-18"
            )
            for index in locations
        ]
        diagnostics.extend(problems)
        diagnostics.extend(structural)
        super().__init__(load_schema(schema)["$id"], tuple(diagnostics))


class _UnavailableValidationIdentityError(_ReviewCorrectionError):
    """A dispatch prerequisite must be restored before the same judgment can be published."""


class WorkerPayloadWriteError(OSError):
    """Preserve validated artifact evidence when review storage or payload publication fails."""

    def __init__(self, message: str, artifact_write_review: dict[str, Any], review_reference: dict[str, Any] | None = None) -> None:
        """Attach the safety review and any persisted evidence to the write failure."""
        super().__init__(message)
        self.artifact_write_review = artifact_write_review
        self.review_reference = review_reference


def _read_regular_file_no_follow(path: Path) -> bytes:
    """Read an existing regular file without following a replaceable symlink."""
    with open_regular_file(path, requirement="immutable artifact target must be a regular non-symlink file", wrap_open_error=True) as stream:
        return stream.read()


def _json_bytes(value: object) -> bytes:
    """Encode the on-disk form used for immutable JSON files and their digests."""
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def _write_bytes_once(path: Path, content: bytes) -> None:
    """Create an immutable artifact, permitting only an identical replay."""
    _write_bytes_atomically_once(path, content, mode=0o600)


def _write_text_once(path: Path, content: str) -> None:
    """Publish UTF-8 text and permit a retry only if the existing artifact has identical bytes."""
    _write_bytes_once(path, content.encode("utf-8"))


def _write_bytes_atomically_once(
    path: Path, content: bytes, *, mode: int, before_link: Callable[[], None] | None = None, tracked: Publications | None = None
) -> bool:
    """Publish new bytes atomically and return True if this call created the file.

    Return False for an existing regular file with identical bytes. Different
    bytes raise ValueError. The requested mode applies only to a new file.
    """
    with publish_bytes_once(path, content, mode=mode, before_link=before_link, tracked=tracked) as created:
        if created:
            _fsync_directory(path.parent)
        elif _read_regular_file_no_follow(path) != content:
            msg = f"refusing to overwrite non-identical immutable artifact: {path}"
            raise ValueError(msg)
        return created


def _queue_materialized_write(pending: dict[Path, tuple[bytes, int]], path: Path, content: bytes, *, mode: int) -> None:
    """Queue one immutable materialization output without touching its final store."""
    existing = pending.get(path)
    candidate = (content, mode)
    if existing is not None and existing != candidate:
        msg = f"materialization produced conflicting content for immutable artifact: {path}"
        raise ValueError(msg)
    pending[path] = candidate


def _materialization_relative_path(path: Path, store: Path) -> Path:
    """Require a destination inside the store, including after host path resolution."""
    if not path.is_relative_to(store) or ".." in path.parts or not path.resolve().is_relative_to(store.resolve()):
        msg = f"materialized artifact escapes its requested store: {path}"
        raise ValueError(msg)
    return path.relative_to(store)


def _store_publications(store: Path, pending: dict[Path, tuple[bytes, int]], source: Path) -> Publications:
    """Bind final names to the identities of their staged files."""
    return [(path, (source / path.relative_to(store)).lstat(), hashlib.sha256(data).digest()) for path, (data, _mode) in pending.items()]


type _StorePublication = tuple[os.stat_result, Publications]


def _commit_materialization(staging: Path, store: Path, pending: dict[Path, tuple[bytes, int]]) -> _StorePublication:
    """Undo a rename or sync interrupted after the staged directory became visible."""
    identity = staging.lstat()
    members = _store_publications(store, pending, staging)
    try:
        staging.rename(store)
        _fsync_directory(store.parent)
        return identity, members
    except BaseException as error:
        with note_cleanup_failure(error, f"Could not roll back materialization {store}"):
            if store.exists(follow_symlinks=False):
                rollback_locked_store(store, identity, members, error)
        raise


def _verify_materialization_store(store: Path, pending: dict[Path, tuple[bytes, int]]) -> None:
    """Check existing artifacts before committing a store or accepting a replay."""
    if not store.exists():
        return
    if not store.is_dir():
        msg = f"artifact_store is not a directory: {store}"
        raise ValueError(msg)
    # The parent is locked. Never wait here for a publisher that may need
    # this same parent to roll back a failed lock release.
    with directory_lock(store, probe=True):
        for path, (content, _mode) in pending.items():
            if path.exists() and _read_regular_file_no_follow(path) != content:
                msg = f"refusing to overwrite non-identical immutable artifact: {path}"
                raise ValueError(msg)


def _publish_materialized_writes(
    artifact_store: Path, pending: dict[Path, tuple[bytes, int]], *, before_publish: Callable[[], None] | None = None, results: dict[Path, bytes] | None = None
) -> _StorePublication | None:
    """Return staged identities for a newly committed store, or None for a verified replay."""
    artifact_store.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix=f".{artifact_store.name}.materialize.", dir=artifact_store.parent))
    staging_identity = staging_root.lstat()
    try:
        for final_path, (content, mode) in pending.items():
            staged_path = staging_root / _materialization_relative_path(final_path, artifact_store)
            staged_path.parent.mkdir(parents=True, exist_ok=True)
            _write_bytes_atomically_once(staged_path, content, mode=mode)

        # The staging inode follows the rename. Hold it through the parent
        # lock release and any rollback of the newly linked results.
        with ExitStack() as guard:
            guard.enter_context(directory_lock(staging_root))
            try:
                publication = _publish_staged_store(staging_root, artifact_store, pending, before_publish, results)
            except BaseException as error:
                with note_cleanup_failure(error, "Failed to release the materialization guard"):
                    guard.close()
                raise
            # Publication is committed. Once the guard releases, another
            # caller may accept these bytes, even if close reports an error.
            try:
                guard.close()
            except OSError as cleanup:
                with suppress(OSError):
                    print(f"Materialization committed but guard cleanup failed: {cleanup}", file=sys.stderr)
            return publication
    finally:
        with suppress(OSError):
            if os.path.samestat(staging_root.lstat(), staging_identity):
                shutil.rmtree(staging_root, ignore_errors=True)


def _publish_staged_store(
    staging_root: Path,
    artifact_store: Path,
    pending: dict[Path, tuple[bytes, int]],
    before_publish: Callable[[], None] | None,
    results: dict[Path, bytes] | None,
) -> _StorePublication | None:
    """Accept a complete replay or commit the staged tree and its result links."""
    committed: _StorePublication | None = None
    created: Publications = []
    try:
        with publish_files_once(results or {}, mode=0o444, description="materialization result", lock_parents=(artifact_store.parent,)) as links:
            _verify_materialization_store(artifact_store, pending)
            if before_publish is not None:
                before_publish()
            if not artifact_store.exists() or not any(artifact_store.iterdir()):
                if artifact_store.exists():
                    artifact_store.rmdir()
                committed = _commit_materialization(staging_root, artifact_store, pending)
            elif missing := tuple(final_path for final_path in pending if not final_path.exists()):
                msg = "existing materialization store is incomplete; refusing a partial immutable publish: " + ", ".join(map(str, missing))
                raise ValueError(msg)
            created = links
        return committed
    except BaseException as error:
        # A context manager can fail while releasing a lock, after its links
        # have committed. Reacquire locks only after the full stack unwinds.
        if committed is not None:
            with note_cleanup_failure(error, f"Could not roll back materialization {artifact_store}"):
                rollback_store(artifact_store, *committed, error)
                _fsync_directory(artifact_store.parent)
        rollback_publications(created, error)
        raise


def _publish_materialization_with_result(
    artifact_store: Path, pending: dict[Path, tuple[bytes, int]], operation_output_path: Path, output: dict[str, Any], cli: argparse.Namespace | None = None
) -> None:
    """Publish a CLI result and its immutable store as one rollback-safe operation."""
    output_path = operation_output_path.absolute()
    resolved_output_path = output_path.resolve()
    if resolved_output_path == artifact_store or resolved_output_path.is_relative_to(artifact_store):
        msg = "materialize-dispatches operation-result path must be outside the artifact store"
        raise ValueError(msg)
    outputs = _launch_outputs(cli, output_path, output, pending)
    for path, content in outputs.items():
        _preflight_compile_destination(path, content)
    _publish_materialized_writes(artifact_store, pending, results=outputs)


def _single_line(value: str) -> bool:
    return bool(value.strip()) and "\n" not in value


def _required_text(item: dict[str, Any], name: str, default: str | None = None) -> str:
    """Read nonblank text without a line feed, using the default only for an absent field."""
    value = item.get(name, default)
    if not isinstance(value, str) or not _single_line(value):
        msg = f"{name} must be nonblank text without a line feed"
        raise ValueError(msg)
    return value


def _required_bool(item: dict[str, Any], name: str, *, default: bool | None = None) -> bool:
    """Read a boolean, using the default only when the field is absent."""
    value = item.get(name, default)
    if not isinstance(value, bool):
        msg = f"{name} must be a boolean"
        raise TypeError(msg)
    return value


def _required_int(item: dict[str, Any], name: str) -> int:
    """Read a required integer and reject booleans even though Python treats them as integers."""
    value = item.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        msg = f"{name} must be an integer"
        raise TypeError(msg)
    return value


def _text_list(item: dict[str, Any], name: str, *, required: bool = False) -> tuple[str, ...]:
    """Read nonblank strings in order and reject an empty list when the field is required."""
    value = item.get(name, [])
    if not isinstance(value, list) or any(not isinstance(entry, str) or not entry.strip() for entry in value):
        msg = f"{name} must be a list of non-empty strings"
        raise ValueError(msg)
    if required and not value:
        msg = f"{name} must not be empty"
        raise ValueError(msg)
    return tuple(cast("list[str]", value))


def _state(item: dict[str, Any], name: str) -> tuple[str, str, str]:
    """Require the scope, worktree, and repository fingerprints in that order."""
    value = _text_list(item, name)
    if len(value) != 3:
        msg = f"{name} must contain scope, worktree, and repository-state fingerprints"
        raise ValueError(msg)
    return value


def _finding_records(payload: dict[str, Any], node_id: str) -> tuple[tuple[str, dict[str, Any]], ...]:
    """Check finding severity and required text, assigning node-scoped IDs in report order."""
    records: list[tuple[str, dict[str, Any]]] = []
    for ordinal, finding in enumerate(_records(payload, "findings"), start=1):
        severity = _required_text(finding, "severity")
        if severity not in _SEVERITIES:
            msg = f"finding {ordinal} has invalid severity {severity}"
            raise ValueError(msg)
        for field_name in _FINDING_TEXT_FIELDS:
            _required_text(finding, field_name)
        records.append((f"{node_id}-finding-{ordinal}", finding))
    return tuple(records)


def _check_output_paths(paths: Iterable[str]) -> None:
    """A validation destination must be independent of the reviewer's working directory."""
    if any(not Path(path).is_absolute() for path in paths):
        msg = "proposed output_paths must be absolute"
        raise ValueError(msg)


def _check_proposed_validation(requirement: dict[str, Any], requirement_id: str) -> None:
    """A proposed operation is either an immutable DOI request or ordinary validation."""
    keys = _PROPOSED_VALIDATION_REQUIREMENT_KEYS
    if "doi_plan" in requirement:
        keys = (keys - {"commands"}) | {"doi_plan"}
    elif "output_paths" in requirement:
        keys = keys | {"output_paths"}
        _check_output_paths(_text_list(requirement, "output_paths", required=True))
    if frozenset(requirement) != keys:
        msg = f"validation requirement {requirement_id} must contain the complete proposed execution identity"
        raise ValueError(msg)
    for field_name in ("working_directory", "environment", "dependency_policy"):
        _required_text(requirement, field_name)
    if "doi_plan" not in requirement:
        _text_list(requirement, "commands", required=True)


def _validation_line(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]


def _validation_requests(payload: dict[str, Any]) -> _IdentifiedRecords:
    """Check immutable request fields shared by raw and resolved validations."""
    records: list[tuple[str, dict[str, Any]]] = []
    for requirement in _records(payload, "validation_requirements"):
        requirement_id = _required_text(requirement, "requirement_id")
        _required_text(requirement, "owner")
        for field_name in ("reason", "expected_evidence"):
            if not _validation_line(requirement.get(field_name)):
                msg = f"{field_name} must be one non-empty line"
                raise ValueError(msg)
        records.append((requirement_id, requirement))
    if len({key for key, _ in records}) != len(records):
        msg = "validation requirement IDs must be unique"
        raise ValueError(msg)
    return tuple(records)


def _validation_records(payload: dict[str, Any]) -> _IdentifiedRecords:
    """Parse planned references and proposed executions after resolving DOI inputs."""
    records: list[tuple[str, dict[str, Any]]] = []
    for requirement_id, requirement in _validation_requests(payload):
        if "planned_validation_digest" in requirement:
            if frozenset(requirement) != _PLANNED_VALIDATION_REFERENCE_KEYS:
                msg = f"planned validation reference {requirement_id} must contain only its ID, digest, owner, reason, and expected evidence"
                raise ValueError(msg)
            parse_sha256_digest(_required_text(requirement, "planned_validation_digest"), "planned validation digest")
        else:
            _check_proposed_validation(requirement, requirement_id)
            if "doi_plan" in requirement and not isinstance(requirement["doi_plan"], DoiPlan):
                requirement = {**requirement, "doi_plan": DoiPlan.from_document(requirement["doi_plan"])}
        records.append((requirement_id, requirement))
    return tuple(records)


def _handoff_records(payload: dict[str, Any], node_id: str) -> tuple[tuple[str, dict[str, Any]], ...]:
    """Assign node-scoped IDs to handoffs and validate each destination, trigger, reason, and scope."""
    records: list[tuple[str, dict[str, Any]]] = []
    for ordinal, handoff in enumerate(_records(payload, "handoffs"), start=1):
        for field_name in ("catalog_id", "observed_trigger", "reason"):
            _required_text(handoff, field_name)
        _text_list(handoff, "scope", required=True)
        records.append((f"{node_id}-handoff-{ordinal}", handoff))
    return tuple(records)


def _review_header(expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> str:
    """Render the review identity, authorization, and expected source fingerprints in the native header."""
    return "\n".join(
        (
            f"- Node ID: {evidence.node_id}",
            f"- Skill: {evidence.skill_id}",
            f"- Mode: {evidence.mode}",
            f"- Evidence schema version: {EVIDENCE_SCHEMA_VERSION}",
            f"- Execution profile: {evidence.execution_profile}",
            f"- Execution location: {evidence.execution_location}",
            f"- Status: {evidence.status}",
            f"- Selection reason: {expectation.selection_reason}",
            f"- Scope fingerprint: {evidence.fingerprints.expected[0]}",
            f"- Worktree fingerprint: {evidence.fingerprints.expected[1]}",
            f"- Repository state fingerprint: {evidence.fingerprints.expected[2]}",
            f"- Authorization: {expectation.authorization}",
        )
    )


def _state_verification(dispatch: dict[str, Any], evidence: ReviewEvidence, changed_paths: tuple[str, ...]) -> str:
    """Render before and after observations, including declared source changes and metadata transitions."""
    before_result = "blocked" if evidence.status == "blocked" else "matched"
    after_result = "blocked" if evidence.status == "blocked" else "changed-as-reported" if evidence.source_mutated else "matched"
    return "\n".join(
        (
            f"- Command: {_required_text(dispatch, 'state_verification_command')}",
            "- Before:",
            f"  - Observed scope fingerprint: {evidence.fingerprints.before[0]}",
            f"  - Observed worktree fingerprint: {evidence.fingerprints.before[1]}",
            f"  - Observed repository state fingerprint: {evidence.fingerprints.before[2]}",
            f"  - Result: {before_result}",
            "- After:",
            f"  - Observed scope fingerprint: {evidence.fingerprints.after[0]}",
            f"  - Observed worktree fingerprint: {evidence.fingerprints.after[1]}",
            f"  - Observed repository state fingerprint: {evidence.fingerprints.after[2]}",
            f"  - Result: {after_result}",
            f"- Changed repository paths: {', '.join(changed_paths) or 'none'}",
            f"- HEAD, branch, or index mutated: {'yes' if evidence.git_mutated else 'no'}",
            *(
                (f"- External metadata transitions reference: {canonical_json(metadata_transition_reference(evidence.fingerprints.metadata_transitions))}",)
                if evidence.fingerprints.metadata_transitions
                else ()
            ),
        )
    )


def _findings_body(findings: tuple[tuple[str, dict[str, Any]], ...]) -> str:
    """Render findings in order or emit the native absence marker for an empty collection."""
    if not findings:
        return "none"
    return "\n".join(
        "\n".join(
            (
                f"- ID: {finding_id}",
                f"  - Severity: {finding['severity']}",
                f"  - Location: {finding['location']}",
                f"  - Summary: {finding['summary']}",
                f"  - Evidence: {finding['evidence']}",
                f"  - Remediation: {finding['remediation']}",
            )
        )
        for finding_id, finding in findings
    )


def _validation_document(requirement: dict[str, Any]) -> dict[str, Any]:
    """Serialize the parsed execution plan only when publishing the requirement."""
    if "doi_plan" in requirement:
        return {**requirement, "doi_plan": requirement["doi_plan"].to_document()}
    return requirement


def _validation_body(records: tuple[tuple[str, dict[str, Any]], ...]) -> str:
    """Render requested validations with the appropriate fields for new requirements or references to planned work."""
    if not records:
        return "none"
    rendered: list[str] = []
    for requirement_id, record in records:
        if "planned_validation_digest" in record:
            identity = (f"  - Planned validation digest: {record['planned_validation_digest']}", "  - Execution identity: dispatch-planned validation unit")
        else:
            identity = (
                f"  - DOI plan digest: {record['doi_plan'].operation_id}" if "doi_plan" in record else f"  - Commands: {' && '.join(record['commands'])}",
                f"  - Working directories: {record['working_directory']}",
                f"  - Environment/configuration: {record['environment']}",
                f"  - Dependency policy: {record['dependency_policy']}",
            )
        rendered.append(
            "\n".join(
                (
                    f"- Requirement ID: {requirement_id}",
                    f"  - Owner: {record['owner']}",
                    f"  - Reason: {record['reason']}",
                    *identity,
                    f"  - Expected evidence: {record['expected_evidence']}",
                    "  - Disposition: required",
                    "  - Ledger evidence: none",
                )
            )
        )
    return "\n".join(rendered)


def _handoffs_body(records: tuple[tuple[str, dict[str, Any]], ...]) -> str:
    """Render catalog destinations and scope for routing handoffs, preserving report order."""
    if not records:
        return "none"
    return "\n".join(
        "\n".join(
            (
                f"- Handoff ID: {handoff_id}",
                f"  - Catalog ID: {record['catalog_id']}",
                f"  - Observed trigger: {record['observed_trigger']}",
                f"  - Reason: {record['reason']}",
                f"  - Scope: {', '.join(record['scope'])}",
            )
        )
        for handoff_id, record in records
    )


def _changes_body(payload: dict[str, Any], evidence: ReviewEvidence, changed_paths: tuple[str, ...]) -> str:
    """Render changes in finding order and reconcile their combined paths with the capture."""
    changes = _records(payload, "changes")
    if not evidence.source_mutated:
        if changes:
            msg = "read-only payload cannot contain changes"
            raise ValueError(msg)
        return "none"
    if not changes:
        msg = "source-mutating payload requires change records"
        raise TypeError(msg)
    reported_paths: set[str] = set()
    bodies: list[str] = []
    for ordinal, change in enumerate(changes, start=1):
        finding_ids = _text_list(change, "finding_ids", required=True)
        files = _text_list(change, "files", required=True)
        for field_name in ("what_changed", "why", "contract_preserved"):
            _required_text(change, field_name)
        reported_paths.update(files)
        bodies.append(
            "\n".join(
                (
                    f"- Change ID: {evidence.node_id}-change-{ordinal}",
                    f"  - Finding IDs: {', '.join(finding_ids)}",
                    f"  - Files: {', '.join(files)}",
                    f"  - What changed: {change['what_changed']}",
                    f"  - Why: {change['why']}",
                    f"  - Contract preserved: {change['contract_preserved']}",
                )
            )
        )
    if reported_paths != set(changed_paths):
        msg = "change record files must equal changed_paths"
        raise TypeError(msg)
    return "\n".join(bodies)


def _predecessor_body(dispatch: dict[str, Any], evidence: ReviewEvidence) -> str:
    """Pair synthesis predecessors with accepted evidence and emit the absence marker for other worker modes."""
    if evidence.mode != "synthesis":
        return "none"
    node_ids = _text_list(dispatch, "predecessor_node_ids")
    if node_ids and len(node_ids) != len(evidence.predecessor_evidence_ids):
        msg = "predecessor_node_ids must align with predecessor_evidence_ids"
        raise ValueError(msg)
    if not node_ids:
        node_ids = tuple(f"evidence:{evidence_id}" for evidence_id in evidence.predecessor_evidence_ids)
    return (
        "\n".join(
            f"- Node: {node_id}\n  - Disposition: consumed\n  - Contribution: normalized accepted evidence {evidence_id}"
            for node_id, evidence_id in zip(node_ids, evidence.predecessor_evidence_ids, strict=True)
        )
        or "none"
    )


type _IdentifiedRecords = tuple[tuple[str, dict[str, Any]], ...]


def _review_doi_directory(raw: dict[str, Any], root: Path | None) -> Path:
    """Bind relative directories to the dispatch root without following links on replay."""
    directory = Path(_required_text(raw, "working_directory"))
    return root / directory if root is not None else directory


@dataclass(frozen=True)
class _ReviewContributions:
    """Ordered, identified records shared by rendering and normalized metadata."""

    findings: _IdentifiedRecords
    validations: _IdentifiedRecords
    handoffs: _IdentifiedRecords

    @classmethod
    def from_payload(  # noqa: PLR0913 - publication and replay share one parser with distinct source and diagnostic inputs.
        cls,
        payload: dict[str, Any],
        expectation: ReviewEvidenceExpectation,
        *,
        store: Path | None,
        repository_root: Path | None = None,
        retained: dict[str, Any] | None = None,
        normalize_directories: bool = True,
        invalid_locations: list[int] | None = None,
    ) -> _ReviewContributions:
        """Bind each request to its review identity both on publication and on evidence reload."""
        node_id = expectation.node_id
        requirements = []
        problems: list[SchemaDiagnostic] = []
        for index, raw in enumerate(_records(payload, "validation_requirements")):
            requirement = dict(raw)
            if "commands" in requirement and "doi_check" not in requirement and normalize_directories:
                requirement["working_directory"] = validation_directory(_required_text(raw, "working_directory"), repository_root, replay=retained is not None)
            if "doi_check" in requirement:
                if store is None or "commands" in requirement:
                    msg = "doi_check requires a bound proof store and cannot override commands"
                    raise ValueError(msg)
                try:
                    directory = _review_doi_directory(raw, repository_root)
                    parse = DoiInputs.parse if retained is None else DoiInputs.resolve
                    inputs = parse(requirement.pop("doi_check"), directory, repository_root=repository_root)
                    plan = plan_doi_check(inputs, store=store, node_id=node_id, requirement_id=_required_text(raw, "requirement_id"), retained=retained)
                    requirement["working_directory"] = str(directory)
                    requirement["doi_plan"] = plan
                except (OSError, ValueError) as error:
                    problems.append(
                        SchemaDiagnostic(
                            f"$.validation_requirements[{index}].doi_check",
                            "doiCheck",
                            str(error),
                            "Supply the reviewed Markdown and optional CITATION.cff paths.",
                        )
                    )
            requirements.append(requirement)
        if problems:
            raise _ReviewCorrectionError(_review_payload_schema({"mode": expectation.mode}), invalid_locations or [], problems)
        contributions = cls(
            _finding_records({**payload, "findings": combined_findings(payload, expectation.coverage_reuse)}, node_id),
            _validation_records({"validation_requirements": requirements}),
            _handoff_records(payload, node_id),
        )
        validate_partial_obligations(expectation.coverage_reuse, contributions.validations, contributions.handoffs)
        return contributions


def _review_doi_plans(normalized: dict[str, Any]) -> dict[str, Any]:
    """Extract the exact execution contracts covered by the native review."""
    return {item["requirement_id"]: item["doi_plan"] for item in _records(normalized, "validation_requirements") if "doi_plan" in item}


def _retained_contributions(
    payload: dict[str, Any], expectation: ReviewEvidenceExpectation, store: Path, metadata: dict[str, Any], content: bytes
) -> _ReviewContributions:
    """Verify the structured snapshots against the immutable review without reopening live citations."""
    plans = _review_doi_plans(metadata["normalized_record"])
    key = "validation_repository_root" if "validation_repository_root" in metadata else "doi_repository_root"
    root = Path(_required_text(metadata, key)) if key in metadata else None
    contributions = _ReviewContributions.from_payload(
        payload, expectation, store=store, repository_root=root, retained=plans, normalize_directories="validation_repository_root" in metadata
    )
    if plans or "validation_repository_root" in metadata:
        sections, blockers = NativeHeadings(content.decode("utf-8")).section_bodies(_REVIEW_RESULT_SECTIONS)
        if blockers or sections is None or sections["## Validation Requirements"] != _validation_body(contributions.validations):
            msg = "retained DOI plan differs from the compiled review" if plans else "retained validation directory differs from the compiled review"
            raise ValueError(msg)
    return contributions


def _review_normalized_record(
    payload: dict[str, Any], expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence, contributions: _ReviewContributions
) -> dict[str, Any]:
    """Build the evidence record from the review payload, including inherited findings and validation requests."""
    changes = tuple({"change_id": f"{evidence.node_id}-change-{ordinal}", **change} for ordinal, change in enumerate(_records(payload, "changes"), start=1))
    inherited_context = (expectation.coverage_reuse or {}).get("original_audit_context", {})
    return {
        **(synthesis_fields(payload) if evidence.mode == "synthesis" else {}),
        **normalized_read_provenance(expectation.audit_input_identity),
        **({"coverage_units": payload["coverage_units"]} if "coverage_units" in payload else {}),
        **({"coverage_reuse": expectation.coverage_reuse} if expectation.coverage_reuse is not None else {}),
        **{key: payload[key] for key in ("execution_facts", "validation_limits", "unresolved_uncertainties") if key in payload},
        **(
            {"inherited_audit_context": {**inherited_context, "evidence_id": expectation.coverage_reuse["evidence_id"]}}
            if inherited_context and expectation.coverage_reuse is not None
            else {}
        ),
        "artifact_digest": evidence.raw_result_digest,
        "artifact_id": evidence.raw_result_artifact_id,
        "changes": list(changes),
        "command_policy_attested": payload.get("command_policy_attested", False),
        **({"git_dependencies": payload["git_dependencies"]} if "git_dependencies" in payload else {}),
        "commands_executed": list(_text_list(payload, "commands_executed")),
        "evidence_id": evidence.evidence_id,
        "files_inspected": list(_text_list(payload, "files_inspected")),
        "observed_source_state": list(evidence.fingerprints.after),
        "findings": [{"finding_id": finding_id, **finding} for finding_id, finding in contributions.findings],
        "handoffs": [{"handoff_id": handoff_id, **handoff} for handoff_id, handoff in contributions.handoffs],
        "limitations": list(_text_list(payload, "limitations")),
        "scope_limitations": [{"path": path, "reason": reason} for path, reason in _scope_limitation_records(payload)],
        "mode": evidence.mode,
        "node_id": evidence.node_id,
        "nearby_contract_owners": list(_text_list(payload, "nearby_contract_owners")),
        "payload_digest": digest_json(payload),
        "record_type": "review",
        "requirement_ids": list(evidence.requirement_ids),
        "selection_reason": expectation.selection_reason,
        "skill_id": evidence.skill_id,
        "status": evidence.status,
        "validation_requirements": [_validation_document(requirement) for _, requirement in contributions.validations],
    }


def _prohibited_commands(policy: dict[str, Any], commands: Iterable[str]) -> tuple[str, ...]:
    """Check the recorded invocations against the exact commands reserved for validators."""
    prohibited = set(_text_list(policy, "prohibited_commands"))
    return tuple(command for command in commands if command in prohibited)


def _review_command_policy_blockers(dispatch: dict[str, Any], payload: dict[str, Any]) -> tuple[str, ...]:
    """Report missing attestations, prohibited commands, and violations of the dispatch's read restrictions."""
    attested = payload.get("command_policy_attested")
    commands = _text_list(payload, "commands_executed")
    raw_policy = dispatch.get("command_policy")
    if raw_policy is None:
        return () if attested is None or attested is True else ("review payload must attest to the dispatched command policy",)
    if not isinstance(raw_policy, dict):
        return ("review dispatch command_policy must be an object",)
    if attested is not True:
        return ("review payload must attest to the dispatched command policy",)
    if duplicates := _prohibited_commands(raw_policy, commands):
        return ("review payload executed commands owned by planned validators: " + ", ".join(duplicates),)
    if violations := isolation_violations(dispatch, payload):
        return ("fresh-context review read another node's worker/report/evidence artifact: " + "; ".join(violations),)
    return ()


def _planned_validation_identity(unit: ValidationUnit) -> dict[str, Any]:
    """Use the same JSON fields for dispatch, sidecar verification and reconciliation."""
    document = asdict(unit)
    return json.loads(canonical_json({key: document[key] for key in _PLANNED_VALIDATION_IDENTITY_KEYS}))


def _planned_validation_digest(unit: ValidationUnit) -> str:
    """Hash the canonical execution identity of a planned validation unit."""
    return digest_json(_planned_validation_identity(unit))


def _validation_identity_summary(identity: dict[str, Any]) -> dict[str, Any]:
    """Expose commands, working directories, scope, platform, and captured path count for a compact dispatch."""
    return {
        **{key: identity[key] for key in ("commands", "working_directories", "requested_scope", "platform", "required")},
        "captured_path_count": len(identity["captured_paths"]),
    }


def _resolve_planned_validation_record(record: dict[str, Any]) -> dict[str, Any]:
    """Verify the referenced execution identity and restore it to the compact validation record."""
    expected_keys = {"execution_identity_reference", "execution_summary", "planned_validation_digest", "requirement_ids", "validation_unit_id", "output_paths"}
    if set(record) != expected_keys:
        msg = "planned validation reference contains missing or unknown fields"
        raise ValueError(msg)
    reference = record["execution_identity_reference"]
    if not isinstance(reference, dict) or set(reference) != {"path", "digest"}:
        msg = "planned validation identity reference requires path and digest"
        raise ValueError(msg)
    path = Path(_required_text(reference, "path"))
    if not path.is_absolute():
        msg = "planned validation identity reference path must be absolute"
        raise ValueError(msg)
    content = _read_regular_file_no_follow(path)
    if digest_bytes(content) != reference["digest"] or reference["digest"] != record["planned_validation_digest"]:
        msg = "planned validation identity sidecar digest mismatch"
        raise ValueError(msg)
    identity = parse_json_object(content)
    if set(identity) != _PLANNED_VALIDATION_IDENTITY_KEYS:
        msg = "planned validation identity sidecar is incomplete"
        raise ValueError(msg)
    if record["execution_summary"] != _validation_identity_summary(identity):
        msg = "planned validation summary differs from its bound identity"
        raise ValueError(msg)
    return {
        **{key: record[key] for key in ("planned_validation_digest", "requirement_ids", "validation_unit_id", "output_paths")},
        "execution_identity": identity,
    }


@dataclass(frozen=True, slots=True)
class _PlannedValidation:
    """The execution and output claims shared by all requirements in a verified sidecar."""

    digest: str
    operation: tuple[str, ...] | DoiPlan
    directories: tuple[str, ...]
    environment: str
    dependency_policy: str
    required: bool
    artifacts: frozenset[Path]
    outputs: tuple[Path, ...]

    @classmethod
    def parse(cls, identity: dict[str, Any], digest: str, outputs: tuple[Path, ...]) -> _PlannedValidation:
        directories = _text_list(identity, "working_directories")
        plan = DoiPlan.from_document(identity["doi_plan"]) if identity.get("doi_plan") is not None else None
        operation = validation_operation(_text_list(identity, "commands"), directories, plan, identity.get("canonical_recipe"))
        return cls(
            digest,
            operation,
            directories,
            _required_text(identity, "environment"),
            _required_text(identity, "dependency_policy"),
            _required_bool(identity, "required"),
            frozenset(Path(_required_text(item, "path")) for item in _records(identity, "allowed_artifacts")),
            outputs,
        )


def _dispatched_planned_validations(dispatch: dict[str, Any]) -> dict[str, _PlannedValidation]:
    """Index planned validation units by requirement ID and reject ambiguous ownership."""
    raw_policy = dispatch.get("command_policy")
    if raw_policy is None:
        return {}
    if not isinstance(raw_policy, dict):
        msg = "review dispatch command_policy must be an object"
        raise TypeError(msg)
    by_requirement: dict[str, _PlannedValidation] = {}
    unit_ids: set[str] = set()
    for raw_record in _records(raw_policy, "planned_validation_units"):
        record = _resolve_planned_validation_record(raw_record)
        unit_id = _required_text(record, "validation_unit_id")
        if unit_id in unit_ids:
            msg = f"planned validation unit dispatch contains duplicate unit ID {unit_id}"
            raise ValueError(msg)
        unit_ids.add(unit_id)
        requirement_ids = _text_list(record, "requirement_ids", required=True)
        identity = record["execution_identity"]
        digest = record["planned_validation_digest"]
        if digest != digest_json(identity):
            msg = f"planned validation unit {unit_id} digest does not match its execution identity"
            raise ValueError(msg)
        planned = _PlannedValidation.parse(identity, digest, tuple(map(Path, _text_list(record, "output_paths"))))
        for requirement_id in requirement_ids:
            if requirement_id in by_requirement:
                msg = f"planned validation dispatch maps requirement {requirement_id} more than once"
                raise ValueError(msg)
            by_requirement[requirement_id] = planned
    return by_requirement


def _review_prefixes(node_id: str) -> tuple[str, str, str]:
    """Reserve names of digest-addressed publications and locks allocated after dispatch."""
    node = node_id.casefold()
    return f"{node}.", f".{node}.", "write-review."


def _protect_review_evidence(dispatch: dict[str, Any], output: Path, inputs: ReviewInputs) -> None:
    """Reserve the compiler-bound reads and future proof artifacts against every writer."""
    inputs.require_distinct(output)
    if target := dispatch.get("worker_payload_path"):
        store = Path(target).parent.resolve()
        reserved = _review_prefixes(dispatch["node_id"])
        if (report_path_key(output.parent) == report_path_key(store) and output.name.casefold().startswith(reserved)) or any(
            output.full_match(selector, case_sensitive=False) for selector in artifact_selectors(dispatch)
        ):
            msg = f"Output {output} is reserved for review evidence. Choose a distinct literal report path."
            raise ValueError(msg)


def _matches_request(requirement: dict[str, Any], operation: tuple[str, ...] | DoiPlan, directories: tuple[str, ...], artifacts: Iterable[Path]) -> bool:
    """Compare planner-bound paths without following mutable links or using the worker's current directory."""
    directory = requirement["working_directory"]
    if isinstance(operation, tuple):
        return (
            "doi_plan" not in requirement
            and operation == _text_list(requirement, "commands")
            and directories == (directory,) * len(operation)
            and set(map(Path, requirement.get("output_paths", ()))).issubset(artifacts)
        )
    return directories == (directory,) and operation == requirement.get("doi_plan")


def _review_reservations(
    validations: _IdentifiedRecords, planned: Mapping[str, _PlannedValidation], audit_inputs: AuditInputIdentity | None, root: Path
) -> tuple[ReviewInputs, ReviewInputs]:
    """Index existing and proposed paths once, independently of submission order."""
    reads = {root / path for path, _ in audit_inputs.runtime_inputs} if audit_inputs else set()
    outputs = {path for unit in planned.values() for path in unit.outputs}
    if reads and outputs:
        submitted = ReviewInputs(reads)
        for output in outputs:
            submitted.require_distinct(output)
    for unit in planned.values():
        if not isinstance(unit.operation, tuple):
            reads.add(Path(unit.operation.request.report))
            reads.update(unit.operation.request.inputs.paths)
    for _, row in validations:
        if "doi_plan" in row:
            reads.update(row["doi_plan"].request.inputs.paths)
        else:
            outputs.update(map(Path, row.get("output_paths", ())))
    return ReviewInputs(reads), ReviewInputs(outputs)


def _check_doi_request(request: DoiRequest, dispatch: dict[str, Any], inputs: ReviewInputs, writers: ReviewInputs, reports: set[str]) -> None:
    report = Path(request.report)
    _protect_review_evidence(dispatch, report, inputs)
    require_fresh_doi_report(report)
    key = report_path_key(report)
    if key in reports or writers.overlaps(report):
        msg = f"Each DOI check needs a distinct report path. Cannot prove a single writer for {report}."
        raise ValueError(msg)
    if any(writers.overlaps(source) for source in request.inputs.paths):
        msg = "A validator may overwrite retained review evidence. Choose a distinct path."
        raise ValueError(msg)
    reports.add(key)


def _reservation_problem(index: int, field: str, message: str) -> SchemaDiagnostic:
    return SchemaDiagnostic(
        f"$.validation_requirements[{index}].{field}", "outputReservation", message, "Reserve a distinct destination outside retained review evidence."
    )


def _check_review_corrections(
    dispatch: dict[str, Any],
    validations: _IdentifiedRecords,
    planned: Mapping[str, _PlannedValidation],
    locations: list[int],
    audit_inputs: AuditInputIdentity | None,
) -> None:
    """Diagnose finding locations and new DOI obligations together before sealing any of them."""
    problems: list[SchemaDiagnostic] = []
    reports: set[str] = set()
    inputs, writers = _review_reservations(validations, planned, audit_inputs, Path(dispatch.get("repository_root", ".")))
    for index, (requirement_id, requirement) in enumerate(validations):
        if requirement_id in planned or "planned_validation_digest" in requirement:
            continue
        if "doi_plan" in requirement:
            try:
                _check_doi_request(requirement["doi_plan"].request, dispatch, inputs, writers, reports)
            except (OSError, ValueError) as error:
                problems.append(_reservation_problem(index, "doi_check", str(error)))
            continue
        for position, path in enumerate(requirement.get("output_paths", ())):
            try:
                if not Path(path).is_absolute():
                    msg = "Choose an absolute output path distinct from retained review evidence."
                    raise ValueError(msg)
                _protect_review_evidence(dispatch, Path(path), inputs)
            except (OSError, ValueError) as error:
                problems.append(_reservation_problem(index, f"output_paths[{position}]", str(error)))
    if problems or locations:
        raise _ReviewCorrectionError(_review_payload_schema(dispatch), locations, problems)


def _doi_snapshots(plans: dict[str, DoiPlan]) -> list[dict[str, Any]]:
    """Keep submission order. Only a well-formed requirement can own an output."""
    return [plan.snapshot.to_document() for plan in plans.values()]


def _require_correction_plans(dispatch: dict[str, Any], plans: dict[str, DoiPlan]) -> None:
    """Bind inputs by position. The retained payload separately binds every valid requirement field."""
    for path in stdin_rejections(dispatch):
        receipt, _ = read_stdin_rejection(path, correction_owner(dispatch))
        if canonical_json(receipt.get("doi_snapshots")) != canonical_json(_doi_snapshots(plans)):
            msg = "DOI inputs changed after rejection. Retry requires the original parsed bibliography and CFF."
            raise ValueError(msg)


def _review_validation_requirement_blockers(
    dispatch: dict[str, Any], validations: _IdentifiedRecords, locations: list[int], audit_inputs: AuditInputIdentity | None
) -> tuple[str, ...]:
    """Compare a worker's requested validations with the units and identities already in its dispatch."""
    plans = {key: request["doi_plan"] for key, request in validations if "doi_plan" in request}
    try:
        planned = _dispatched_planned_validations(dispatch)
    except (OSError, TypeError, ValueError) as error:
        _require_correction_plans(dispatch, plans)
        problem = SchemaDiagnostic(
            "$.validation_requirements", "plannedValidation", f"unavailable planned validation identity: {error}", "Restore the dispatch."
        )
        raise _UnavailableValidationIdentityError(_review_payload_schema(dispatch), locations, [problem]) from error
    try:
        _check_review_corrections(dispatch, validations, planned, locations, audit_inputs)
    except _ReviewCorrectionError as error:
        error.doi_plans = plans
        raise
    _require_correction_plans(dispatch, plans)
    return _validation_identity_blockers(validations, planned)


def _validation_identity_blockers(validations: _IdentifiedRecords, planned: Mapping[str, _PlannedValidation]) -> tuple[str, ...]:
    """Check each supplied identity against its available dispatch plan."""
    blockers: list[str] = []
    for requirement_id, requirement in validations:
        unit = planned.get(requirement_id)
        if "planned_validation_digest" in requirement:
            if unit is None:
                blockers.append(f"validation requirement {requirement_id} references an unplanned validation identity")
            elif requirement["planned_validation_digest"] != unit.digest:
                blockers.append(f"validation requirement {requirement_id} planned validation digest conflicts with its dispatch")
            continue
        if unit is None:
            continue
        matches = (
            _matches_request(requirement, unit.operation, unit.directories, unit.artifacts)
            and unit.environment == requirement["environment"]
            and unit.dependency_policy == requirement["dependency_policy"]
            and unit.required
        )
        if not matches:
            blockers.append(f"validation requirement {requirement_id} restates a conflicting planned validation identity")
    return tuple(blockers)


def _handoff_catalog_ids(dispatch: dict[str, Any]) -> set[str]:
    """Use the same destination set for publication and correction eligibility."""
    if dispatch.get("handoff_catalog_ids") is not None:
        # Saved dispatches can carry an explicit allowlist.
        return set(_text_list(dispatch, "handoff_catalog_ids"))
    if "handoff_destinations" in dispatch:
        return {_required_text(destination, "catalog_id") for destination in _records(dispatch, "handoff_destinations")}
    return {entry.catalog_id for entry in load_routing_catalog(DEFAULT_ROUTING_CATALOG, skill_roots=(DEFAULT_SKILL_ROOT,))}


def _review_handoff_catalog_blockers(dispatch: dict[str, Any], handoffs: tuple[tuple[str, dict[str, Any]], ...]) -> tuple[str, ...]:
    """Flag handoffs to destinations outside the dispatch's declared catalog."""
    unknown = tuple(sorted({_required_text(record, "catalog_id") for _handoff_id, record in handoffs} - _handoff_catalog_ids(dispatch)))
    return ("review payload contains unknown handoff catalog IDs: " + ", ".join(unknown),) if unknown else ()


def _scope_limitation_records(payload: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Read ordered path and reason pairs and reject extra or missing limitation fields."""
    records: list[tuple[str, str]] = []
    for ordinal, record in enumerate(_records(payload, "scope_limitations"), start=1):
        if set(record) != {"path", "reason"}:
            msg = f"scope limitation {ordinal} must contain only path and reason"
            raise ValueError(msg)
        records.append((_required_text(record, "path"), _required_text(record, "reason")))
    return tuple(records)


def _review_scope_coverage_blockers(dispatch: dict[str, Any], payload: dict[str, Any], *, status: str) -> tuple[str, ...]:
    """Bind audit completion claims to the exact paths owned by the dispatch."""
    mode = _required_text(dispatch, "mode")
    limitations = _scope_limitation_records(payload)
    if mode != "audit":
        return ("scope_limitations apply only to audit payloads",) if limitations else ()
    owned_paths = _text_list(dispatch, "owned_paths", required=True)
    inspected_paths = _text_list(payload, "files_inspected")
    blockers: list[str] = []
    if len(owned_paths) != len(set(owned_paths)):
        blockers.append("audit dispatch owned_paths must be unique")
    if len(inspected_paths) != len(set(inspected_paths)):
        blockers.append("audit files_inspected must be unique")
    owned = set(owned_paths)
    inspected = set(inspected_paths)
    reused = set(reused_paths(_reconciled_coverage(dispatch, payload)))
    if reused - owned or reused & inspected:
        blockers.append("delta audit must inspect only recheck paths and preserve its bound reused coverage")
    outside = tuple(path for path in inspected_paths if path not in owned)
    if outside:
        blockers.append("audit files_inspected contains paths outside dispatch ownership: " + ", ".join(outside))
    limitation_paths = tuple(path for path, _reason in limitations)
    if len(limitation_paths) != len(set(limitation_paths)):
        blockers.append("audit scope_limitations paths must be unique")
    invalid_limitations = tuple(path for path in limitation_paths if path not in owned or path in inspected | reused)
    if invalid_limitations:
        blockers.append("audit scope_limitations must name omitted owned paths: " + ", ".join(invalid_limitations))
    omitted = tuple(path for path in owned_paths if path not in inspected | reused)
    if status == "no-findings" and omitted:
        blockers.append("audit no-findings requires inspection of every owned path; omitted: " + ", ".join(omitted))
    elif status == "completed" and set(limitation_paths) != set(omitted):
        missing = tuple(path for path in omitted if path not in set(limitation_paths))
        extra = tuple(path for path in limitation_paths if path not in set(omitted))
        detail = ", ".join((*missing, *extra)) or "scope limitation mismatch"
        blockers.append("completed audit must provide one structured scope limitation for every omitted owned path: " + detail)
    return tuple(blockers)


def _compiled_audit_inputs(dispatch: dict[str, Any], payload: dict[str, Any]) -> AuditInputIdentity | None:
    """Assemble direct, inherited, and discovered read evidence for an audit or independent review."""
    if dispatch["mode"] not in {"audit", "independent-review"}:
        return None
    bound = bind_runtime_reads(dispatch, payload)
    runtime_inputs, protocol_commands, discoveries = bound.inputs, bound.commands, bound.discoveries
    artifact_reads = bound.artifacts
    context = _reconciled_coverage(dispatch, payload)
    inherited = reused_paths(context)
    if inherited and context is not None:
        proof = _coverage_proof(context)
        original = _load_evidence_source(proof, require_normalized=True).expectation
        if isinstance(original, ReviewEvidenceExpectation) and original.audit_input_identity is not None:
            runtime_inputs = tuple(sorted(set(runtime_inputs) | set(original.audit_input_identity.runtime_inputs)))
            discoveries = tuple(dict.fromkeys((*discoveries, *original.audit_input_identity.source_discoveries)))
            if previous_reads := original.audit_input_identity.artifact_reads:
                artifact_reads = merge_artifact_reads(artifact_reads, previous_reads, context, dispatch["repository_root"])
    instruction_paths = _text_list(dispatch, "instruction_paths")
    instruction_digests = tuple((path, _file_identity_digest(path)) for path in instruction_paths)
    if "instruction_digests" in dispatch and instruction_digests != _string_pairs(dispatch, "instruction_digests"):
        msg = "audit instructions changed since materialization"
        raise ValueError(msg)
    return AuditInputIdentity(
        _text_list(dispatch, "owned_paths"),
        _text_list(payload, "files_inspected"),
        _text_list(payload, "nearby_contract_owners"),
        instruction_digests,
        retained_input_texts(Path(dispatch["repository_root"]), instruction_paths, payload) if "repository_root" in dispatch else (),
        runtime_inputs,
        protocol_commands,
        tuple(sorted(command_read_paths(payload.get("commands_executed", ()), protocol_commands))),
        inherited,
        reused_dependency_paths(context),
        discoveries,
        artifact_reads,
    )


def _reconciled_coverage(dispatch: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """Reconcile instruction and validation changes with reused coverage."""
    has_reconciliation = bool(payload.get("instruction_reconciliations") or payload.get("validation_reassessments"))
    if has_reconciliation:
        require_schema(payload, _REVIEW_PAYLOAD_SCHEMA)
    bound = _publication_dispatch(dispatch) if has_reconciliation and "compiler_preflight" in dispatch else dispatch
    fresh = _required_bool(bound, "fresh_context", default=False)
    context = reconcile_instructions(dispatch.get("coverage_reuse"), payload, fresh=fresh, root=Path(bound.get("repository_root", ".")))
    return reconcile_requirements(context, payload, fresh=fresh)


def _validate_review_coverage_partitions(dispatch: dict[str, Any], payload: dict[str, Any]) -> None:
    """Apply the same partition contract before publication and compilation."""
    if not payload.get("coverage_units"):
        return
    if dispatch.get("mode") != "audit" or dispatch.get("coverage_reuse") is not None:
        msg = "coverage partitions apply only to complete fresh audits"
        raise ValueError(msg)
    owned = _text_list(dispatch, "owned_paths")
    try:
        require_schema(payload, _REVIEW_PAYLOAD_SCHEMA)
    except SchemaValidationError as error:
        diagnostics = tuple(
            SchemaDiagnostic("$.coverage_units", "coverage", message, "complete coverage partition") for message in coverage_diagnostics(payload, owned)
        )
        raise SchemaValidationError(error.schema_id, (*error.diagnostics, *diagnostics)) from error
    validate_coverage_units(payload, owned)


def _covers_original(context: dict[str, Any], payload: dict[str, Any], collection: str, key: str) -> bool:
    """Each inherited obligation needs a corresponding record in the delta audit."""
    original = {item[key] for item in context[f"original_{collection}"]}
    return original <= {item[key] for item in payload[collection]}


def _validate_audit_caveats(dispatch: dict[str, Any], payload: dict[str, Any]) -> None:
    """Retain typed attestations and reject contradictions with dispatch facts."""
    if not any(key in payload for key in ("execution_facts", "validation_limits", "unresolved_uncertainties", "git_dependencies")):
        return
    if dispatch.get("mode") != "audit":
        msg = "typed audit caveats apply only to audit payloads"
        raise ValueError(msg)
    require_schema(payload, _REVIEW_PAYLOAD_SCHEMA)
    validate_git_dependencies(payload)
    facts = payload.get("execution_facts", [])
    policy = dispatch.get("command_policy")
    planned_commands = (
        set(_text_list(policy, "prohibited_commands")) | set(_text_list(policy, "validator_owned_commands")) if isinstance(policy, dict) else set()
    )
    if "validators-not-executed" in facts and planned_commands.intersection(payload["commands_executed"]):
        msg = "validators-not-executed contradicts the planned validator command ledger"
        raise ValueError(msg)
    if "source-captures-match" in facts and "before_state" in dispatch and _state(dispatch, "before_state") != _state(dispatch, "after_state"):
        msg = "source-captures-match contradicts supplied captures"
        raise ValueError(msg)
    if "git-not-mutated" in facts and dispatch.get("git_mutated", False):
        msg = "git-not-mutated contradicts the dispatch mutation record"
        raise ValueError(msg)
    for caveat in (*_records(payload, "unresolved_uncertainties"), *_records(payload, "validation_limits")):
        _required_text(caveat, "reason")
    requirements = {record["requirement_id"] for record in payload["validation_requirements"]}
    if any(limit["requirement_id"] not in requirements for limit in payload.get("validation_limits", [])):
        msg = "validation_limits must reference explicit validation_requirements"
        raise ValueError(msg)


def _review_limitation_reasons(payload: dict[str, Any]) -> tuple[str, ...]:
    """Retain material typed caveats in blocked-node journal explanations."""
    return (
        *_text_list(payload, "limitations"),
        *(reason for _path, reason in _scope_limitation_records(payload)),
        *(_required_text(item, "reason") for item in payload.get("unresolved_uncertainties", [])),
        *(_required_text(item, "reason") for item in payload.get("validation_limits", []) if item["status"] != "delegated"),
    )


def compile_review(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Only compile DOI inventories covered by the published, immutable write review."""
    native, metadata = _compile_review(document)
    dispatch = document["dispatch"]
    plans = _review_doi_plans(metadata["normalized_record"])
    target = dispatch.get("worker_payload_path")
    if plans or (target and _doi_approval_path(Path(target)).exists(follow_symlinks=False)):
        _verify_doi_approval(dispatch, document["payload"], plans)
    return native, metadata


def _compile_review(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:  # noqa: C901, PLR0912, PLR0915
    """Compile one compact semantic payload into the verified proof artifact."""
    dispatch = document.get("dispatch")
    payload = document.get("payload")
    if not isinstance(dispatch, dict) or not isinstance(payload, dict):
        msg = "compile-review input requires dispatch and payload objects"
        raise TypeError(msg)
    mode = _required_text(dispatch, "mode")
    if mode not in _REVIEW_MODES:
        msg = f"compact compiler does not support mode {mode}"
        raise ValueError(msg)
    if mode == "synthesis":
        require_schema(payload, _SYNTHESIS_PAYLOAD_SCHEMA)
        validate_synthesis(payload, _text_list(dispatch, "predecessor_evidence_ids"), dispatch.get("synthesis_bundle"))
    coverage_reuse = _reconciled_coverage(dispatch, payload)
    if coverage_reuse is not None:
        _verify_delta_context(_coverage_proof(coverage_reuse), dispatch)
        if not _covers_original(coverage_reuse, payload, "validation_requirements", "requirement_id") or not _covers_original(
            coverage_reuse, payload, "handoffs", "catalog_id"
        ):
            msg = "delta review must reconcile original validation requirements and routing handoffs"
            raise ValueError(msg)
    _validate_review_coverage_partitions(dispatch, payload)
    _validate_audit_caveats(dispatch, payload)
    status = _required_text(payload, "status")
    if status not in _REVIEW_STATUSES:
        msg = f"invalid review status {status}"
        raise ValueError(msg)
    node_id = _required_text(dispatch, "node_id")
    skill_id = _required_text(dispatch, "skill_id")
    skill_path = Path(_required_text(dispatch, "skill_path")).resolve()
    if not skill_path.is_file():
        msg = f"skill file does not exist: {skill_path}"
        raise ValueError(msg)
    reference_paths = tuple(Path(path).resolve() for path in _text_list(dispatch, "reference_paths"))
    if any(not path.is_file() for path in reference_paths):
        msg = "every reference path must exist"
        raise ValueError(msg)
    reference_digests = tuple((str(path), _file_identity_digest(str(path))) for path in reference_paths)
    expected = _state(dispatch, "source_state")
    before = _state(dispatch, "before_state")
    after = _state(dispatch, "after_state")
    expected_after = _state(dispatch, "expected_after_state") if dispatch.get("expected_after_state") is not None else None
    execution_profile = _required_text(dispatch, "execution_profile")
    execution_location = _required_text(dispatch, "execution_location")
    worker_created = _required_bool(dispatch, "worker_created")
    fresh_context = _required_bool(dispatch, "fresh_context")
    if execution_location == "worker" and fresh_context is not True:
        msg = "every compact worker payload requires fresh_context=true"
        raise ValueError(msg)
    source_mutated = _required_bool(dispatch, "source_mutated", default=False)
    git_mutated = _required_bool(dispatch, "git_mutated", default=False)
    if mode in _READ_ONLY_MODES and source_mutated:
        msg = f"{mode} is read-only"
        raise ValueError(msg)
    authorization = _required_text(dispatch, "authorization")
    planned_paths = _text_list(dispatch, "planned_paths") if mode == "fix" else ()
    changed_paths = _text_list(dispatch, "changed_paths") if source_mutated else ()
    policy_blockers = _review_command_policy_blockers(dispatch, payload)
    scope_blockers = _review_scope_coverage_blockers(dispatch, payload, status=status)
    limitations = _text_list(payload, "limitations")
    if status == "blocked" and not _review_limitation_reasons(payload):
        msg = "blocked payload requires a limitation"
        raise ValueError(msg)
    _text_list(payload, "files_inspected", required=status != "blocked" and mode != "synthesis" and not reused_paths(coverage_reuse))
    _text_list(payload, "nearby_contract_owners")
    audit_inputs = _compiled_audit_inputs(dispatch, payload)
    invalid_locations = []
    if mode == "audit" and payload.get("findings"):
        reads = {**payload, **normalized_read_provenance(audit_inputs), "coverage_reuse": coverage_reuse}
        root = PurePosixPath(dispatch["repository_root"]) if dispatch.get("repository_root") else None
        invalid_locations = [index for index, path in enumerate(_historical_finding_paths(reads, root)) if path is None]
    scope_body = review_scope_body(payload, mode=mode, audit_inputs=audit_inputs, coverage_reuse=coverage_reuse)
    compact_scope = mode in {"audit", "synthesis"} and (
        bool(audit_inputs and audit_inputs.inherited_paths) or len(scope_body.encode()) > MAX_NATIVE_SECTION_BYTES
    )
    if compact_scope:
        require_schema(payload, _review_payload_schema(dispatch))
        scope_body = review_scope_body(payload, mode=mode, audit_inputs=audit_inputs, coverage_reuse=coverage_reuse, compact=True)
    requirement_ids = _text_list(dispatch, "requirement_ids")
    predecessor_evidence_ids = _text_list(dispatch, "predecessor_evidence_ids")
    evidence_id = _required_text(dispatch, "evidence_id")
    artifact_id = _required_text(dispatch, "artifact_id")
    fingerprints = _dispatch_fingerprints(dispatch)
    _verify_audit_metadata({**payload, **normalized_read_provenance(audit_inputs)}, fingerprints, coverage_reuse)
    expectation = ReviewEvidenceExpectation(
        node_id=node_id,
        requirement_ids=requirement_ids,
        skill_id=skill_id,
        mode=mode,
        skill_path=str(skill_path),
        skill_digest=_file_identity_digest(str(skill_path)),
        reference_digests=reference_digests,
        source_state=expected,
        execution_profile=execution_profile,
        selection_reason=_required_text(dispatch, "selection_reason"),
        authorization=authorization,
        expected_after_state=expected_after,
        source_mutation_allowed=source_mutated,
        predecessor_evidence_ids=predecessor_evidence_ids,
        planned_paths=planned_paths,
        audit_input_identity=audit_inputs,
        coverage_reuse=coverage_reuse,
        canonical_worker_payload=payload if compact_scope else None,
    )
    store = Path(dispatch["worker_payload_path"]).parent if dispatch.get("worker_payload_path") else None
    requests = _records(payload, "validation_requirements")
    relative = any("commands" in item and not Path(str(item.get("working_directory", ""))).is_absolute() for item in requests)
    root = Path(_required_text(dispatch, "repository_root")) if relative or any("doi_check" in item for item in requests) else None
    contributions = _ReviewContributions.from_payload(payload, expectation, store=store, repository_root=root, invalid_locations=invalid_locations)
    if status == "no-findings" and contributions.findings:
        msg = "no-findings payload cannot contain findings"
        raise ValueError(msg)
    handoff_blockers = _review_handoff_catalog_blockers(dispatch, contributions.handoffs)
    validation_requirement_blockers = _review_validation_requirement_blockers(dispatch, contributions.validations, invalid_locations, audit_inputs)
    evidence = ReviewEvidence(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        evidence_id=evidence_id,
        node_id=node_id,
        requirement_ids=requirement_ids,
        skill_id=skill_id,
        mode=mode,
        skill_path=str(skill_path),
        skill_digest=expectation.skill_digest,
        reference_digests=reference_digests,
        fingerprints=fingerprints,
        execution_profile=execution_profile,
        execution_location=execution_location,
        worker_created=worker_created,
        fresh_context=fresh_context,
        status=status,
        finding_ids=tuple(finding_id for finding_id, _ in contributions.findings),
        validation_requirement_ids=tuple(requirement_id for requirement_id, _ in contributions.validations),
        handoff_ids=tuple(handoff_id for handoff_id, _ in contributions.handoffs),
        raw_result_artifact_id=artifact_id,
        raw_result_digest="pending",
        source_mutated=source_mutated,
        git_mutated=git_mutated,
        predecessor_evidence_ids=predecessor_evidence_ids,
        routing_discoveries=tuple(
            RoutingDiscovery(
                handoff_id=handoff_id,
                source_node_id=node_id,
                catalog_id=_required_text(record, "catalog_id"),
                evidence=_required_text(record, "observed_trigger"),
            )
            for handoff_id, record in contributions.handoffs
        ),
    )
    canonical_payload = canonical_json(payload)
    machine_payload = {
        "after_repository_state_fingerprint": after[2],
        "after_scope_fingerprint": after[0],
        "after_worktree_fingerprint": after[1],
        "artifact_id": artifact_id,
        "before_repository_state_fingerprint": before[2],
        "before_scope_fingerprint": before[0],
        "before_worktree_fingerprint": before[1],
        "evidence_id": evidence_id,
        "finding_ids": list(evidence.finding_ids),
        "git_mutated": git_mutated,
        "mode": mode,
        "node_id": node_id,
        "predecessor_evidence_ids": list(predecessor_evidence_ids),
        "repository_state_fingerprint": expected[2],
        "requirement_ids": list(requirement_ids),
        "result_type": "review-node-result",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "scope_fingerprint": expected[0],
        "skill_id": skill_id,
        "source_mutated": source_mutated,
        "status": status,
        "validation_requirement_ids": list(evidence.validation_requirement_ids),
        "worktree_fingerprint": expected[1],
    }
    section_bodies = {
        "## Skill Loading": "\n".join(f"- {label}: {value}" for label, value in _skill_loading_fields(expectation)),
        "## State Verification": _state_verification(dispatch, evidence, changed_paths),
        "## Scope Inspected": scope_body,
        "## Findings": _findings_body(contributions.findings),
        "## Validation": "none",
        "## Validation Requirements": _validation_body(contributions.validations),
        "## Predecessor Coverage": _predecessor_body(dispatch, evidence),
        "## Changes": _changes_body(payload, evidence, changed_paths),
        "## Handoffs": _handoffs_body(contributions.handoffs),
        "## Limitations": "\n".join(
            (
                f"- General: {'; '.join(limitations) or 'none'}",
                "- Owned-path omissions: " + ("; ".join(f"{path}: {reason}" for path, reason in _scope_limitation_records(payload)) or "none"),
                *((f"- Execution facts: {canonical_json(payload['execution_facts'])}",) if "execution_facts" in payload else ()),
                *((f"- Validation limits: {canonical_json(payload['validation_limits'])}",) if "validation_limits" in payload else ()),
                *((f"- Unresolved uncertainties: {canonical_json(payload['unresolved_uncertainties'])}",) if "unresolved_uncertainties" in payload else ()),
            )
        ),
    }
    if mode == "synthesis":
        section_bodies["## Limitations"] += "\n\n### Readiness Verdict\n\n" + payload["readiness_verdict"] + "\n\n" + "; ".join(payload["verdict_reasons"])
        section_bodies["## Limitations"] += "\n\n### Synthesis Reconciliation\n\n" + canonical_json(synthesis_fields(payload))
    body = _render_review_sections(section_bodies)
    content = (
        f"# Review Node Result\n\n{_review_header(expectation, evidence)}\n\n{body}\n\n## Machine Evidence\n\n"
        f"{NATIVE_EVIDENCE_BLOCK_OPEN}{canonical_json(machine_payload)}{NATIVE_EVIDENCE_BLOCK_CLOSE}\n"
    ).encode()
    evidence = replace(evidence, raw_result_digest=digest_bytes(content))
    envelope_assessment = assess_review_evidence(expectation, evidence)
    native_blockers = _review_native_result_blockers(content, expectation, evidence)
    blockers = (*policy_blockers, *validation_requirement_blockers, *handoff_blockers, *scope_blockers, *envelope_assessment.blockers, *native_blockers)
    if blockers:
        msg = "compiled review artifact failed verification: " + "; ".join(blockers)
        raise ValueError(msg)
    metadata = {
        "expectation": asdict(expectation),
        "evidence": asdict(evidence),
        "payload_digest": digest_bytes(canonical_payload.encode()),
        "artifact_digest": evidence.raw_result_digest,
        "normalized_record": _review_normalized_record(payload, expectation, evidence, contributions),
    }
    if root is not None:
        metadata["validation_repository_root" if relative else "doi_repository_root"] = str(root)
    if mode == "audit":
        metadata["reuse_eligibility"] = reuse_eligibility(metadata["normalized_record"], dispatch.get("repository_root", "."))
    if mode == "synthesis" and any({"software_doi_resolution", "scholarly_doi_resolution"} & item.keys() for item in payload["validation_reconciliation"]):
        # Retain the evidence needed to reverify resolutions when loading this artifact.
        metadata["synthesis_bundle"] = dispatch.get("synthesis_bundle")
    return content, metadata


def _render_review_sections(sections: dict[str, str]) -> str:
    """Reject an oversized original section before publication with an actionable correction."""
    for heading, body in sections.items():
        size = len(body.strip().encode())
        if size > MAX_NATIVE_SECTION_BYTES:
            msg = (
                f"Compiler preflight failed for native result {heading} section exceeding the maximum size ({size} bytes, limit {MAX_NATIVE_SECTION_BYTES}). "
                "Shorten repeated wording in this section while retaining every claim, source reference and validation outcome."
            )
            raise EvaluationBoundaryError(RejectionKind.MALFORMED_INPUT, msg)
    return "\n\n".join(f"{section}\n\n{sections[section]}" for section in _REVIEW_RESULT_SECTIONS[:-1])


def _independent_input_sections(content: bytes) -> dict[str, str]:
    """Decode a bounded UTF-8 independent report and require its native sections in order."""
    if len(content) > 1_048_576:
        msg = "independent native artifact exceeds the maximum size"
        raise ValueError(msg)
    text = content.decode("utf-8", errors="strict")
    headings = NativeHeadings(text)
    blockers = list(headings.heading_blockers("# Repository Independent Review", _INDEPENDENT_NATIVE_SECTIONS))
    lines = headings.lines
    first_position = headings.positions.get(_INDEPENDENT_NATIVE_SECTIONS[0], [-1])[0]
    if first_position >= 0 and "\n".join(lines[1:first_position]).strip():
        blockers.append("independent native artifact must not contain untyped preamble content")
    sections: dict[str, str] = {}
    positions = [headings.positions[section][0] for section in _INDEPENDENT_NATIVE_SECTIONS if section in headings.positions]
    if len(positions) == len(_INDEPENDENT_NATIVE_SECTIONS):
        for ordinal, section in enumerate(_INDEPENDENT_NATIVE_SECTIONS):
            start = positions[ordinal] + 1
            end = positions[ordinal + 1] if ordinal + 1 < len(positions) else len(lines)
            sections[section] = "\n".join(lines[start:end]).strip()
    if blockers:
        msg = "independent native artifact failed structural validation: " + "; ".join(blockers)
        raise ValueError(msg)
    return sections


def _independent_findings(body: str, node_id: str, status: str) -> tuple[tuple[str, dict[str, str]], ...]:
    """Parse independent findings in order and require the exact no-findings assertion for that status."""
    if status == "no-findings":
        if body != "No findings.":
            msg = "independent no-findings artifact requires the exact No findings. assertion"
            raise ValueError(msg)
        return ()
    if body in {"", "none", "No findings."}:
        return ()
    records = _native_records(body, "Finding") or _native_records(body, "ID")
    if not records:
        msg = "independent Findings must contain ordered Finding records"
        raise ValueError(msg)
    output: list[tuple[str, dict[str, str]]] = []
    blockers: list[str] = []
    labels = ("Severity", "Location", "Summary", "Evidence", "Impact", "Owner", "Remediation")
    for ordinal, (worker_identity, record_body) in enumerate(records, start=1):
        if not worker_identity:
            blockers.append(f"independent Finding {ordinal} requires a non-empty value on the same line as - Finding:")
        fields, field_blockers = _native_record_fields(record_body, section=f"independent Finding {ordinal}", labels=labels)
        blockers.extend(field_blockers)
        severity = fields.get("Severity")
        if severity is not None and severity not in _SEVERITIES:
            blockers.append(f"independent Finding {ordinal} has invalid severity {severity}; expected P0, P1, P2, or P3")
        if not field_blockers and worker_identity and severity in _SEVERITIES:
            output.append((f"{node_id}-finding-{ordinal}", dict(fields)))
    if blockers:
        raise ValueError("; ".join(blockers))
    return tuple(output)


def _independent_scope_blockers(body: str, dispatch: dict[str, Any]) -> tuple[str, ...]:
    """Check that the native independent scope names the dispatched change target and planned paths."""
    blockers: list[str] = []
    expected_target = _required_text(dispatch, "change_target")
    expected_paths = _text_list(dispatch, "planned_paths", required=True)
    values = {label: _native_field_values(body, label) for label in ("Change target", "Files", "Branches", "Boundary cases", "Tests")}
    for label, observed in values.items():
        if len(observed) != 1 or not observed[0].strip():
            blockers.append(f"independent Scope Inspected requires exactly one non-empty {label} field")
    if values["Change target"] and values["Change target"][0] != expected_target:
        blockers.append("independent Scope Inspected change target differs from its dispatch")
    if values["Files"] and values["Files"] != (INSPECTED_PATHS_POINTER,):
        paths, path_blockers = _native_repository_path_list(values["Files"][0], label="independent Scope Inspected Files")
        blockers.extend(path_blockers)
        if not path_blockers and paths != expected_paths:
            blockers.append("independent Scope Inspected files do not equal the exact planned paths")
    return tuple(blockers)


def _native_catalog_id(value: str) -> str:
    """Use the native record spelling for both publication and corrections."""
    value = value.strip()
    return value[1:-1] if len(value) >= 2 and value.startswith("`") and value.endswith("`") else value


def _independent_handoffs(body: str, node_id: str, dispatch: dict[str, Any]) -> tuple[tuple[str, dict[str, Any]], ...]:
    """Parse native routing records and check that the worker may hand off to each catalog destination."""
    if body == "none":
        return ()
    records = _native_records(body, "Catalog ID")
    if not records:
        msg = "independent Routing Handoffs must contain Catalog ID records or exact none"
        raise ValueError(msg)
    output: list[tuple[str, dict[str, Any]]] = []
    for ordinal, (catalog_id, record_body) in enumerate(records, start=1):
        catalog_id = _native_catalog_id(catalog_id)
        fields, blockers = _native_record_fields(record_body, section=f"independent Handoff {ordinal}", labels=("Observed trigger", "Reason", "Scope"))
        if blockers:
            msg = "; ".join(blockers)
            raise ValueError(msg)
        scope, scope_blockers = _native_repository_path_list(fields["Scope"], label=f"independent Handoff {ordinal} Scope")
        if scope_blockers or not scope:
            msg = "; ".join(scope_blockers or (f"independent Handoff {ordinal} Scope must not be empty",))
            raise ValueError(msg)
        output.append(
            (
                f"{node_id}-handoff-{ordinal}",
                {"catalog_id": catalog_id, "observed_trigger": fields["Observed trigger"], "reason": fields["Reason"], "scope": list(scope)},
            )
        )
    blockers = _review_handoff_catalog_blockers(dispatch, tuple(output))
    if blockers:
        raise ValueError(blockers[0])
    return tuple(output)


def _independent_findings_body(findings: tuple[tuple[str, dict[str, str]], ...], status: str) -> str:
    """Render independent findings, preserving the distinct no-findings assertion and empty-section marker."""
    if status == "no-findings":
        return "No findings."
    if not findings:
        return "none"
    labels = ("Severity", "Location", "Summary", "Evidence", "Impact", "Owner", "Remediation")
    return "\n".join("\n".join((f"- ID: {finding_id}", *(f"  - {label}: {fields[label]}" for label in labels))) for finding_id, fields in findings)


def _independent_execution(dispatch: dict[str, Any]) -> tuple[str, bool, bool]:
    """Verify fresh execution for new results and dispatches retained across continuations."""
    if _required_text(dispatch, "mode") != "independent-review" or _required_text(dispatch, "skill_id") != "repository-independent-review":
        msg = "compile-independent-review requires the planned repository-independent-review node"
        raise ValueError(msg)
    location = _required_text(dispatch, "execution_location")
    created = _required_bool(dispatch, "worker_created")
    fresh = _required_bool(dispatch, "fresh_context")
    if location != "worker" or not created or not fresh:
        msg = "independent review requires a fresh worker with fresh_context=true"
        raise ValueError(msg)
    return location, created, fresh


def _compile_independent_native(dispatch: dict[str, Any], payload: dict[str, Any], native_content: bytes) -> tuple[bytes, dict[str, Any]]:  # noqa: C901, PLR0912, PLR0915
    """Verify and envelope generated independent-review sections."""
    execution_location, worker_created, fresh_context = _independent_execution(dispatch)
    status = _required_text(payload, "status")
    if status not in _REVIEW_STATUSES:
        msg = f"invalid independent review status {status}"
        raise ValueError(msg)
    limitations = _text_list(payload, "limitations")
    if status == "blocked" and not limitations:
        msg = "blocked independent review requires one concrete limitation"
        raise ValueError(msg)
    if status != "blocked" and limitations:
        msg = (
            "accepted independent review must not contain limitations; incomplete inspection or unresolved semantic uncertainty requires blocked status. "
            "Record only non-blocking validation execution context in tests"
        )
        raise ValueError(msg)
    sections = _independent_input_sections(native_content)
    node_id = _required_text(dispatch, "node_id")
    input_blockers: list[str] = []
    if status != "blocked":
        input_blockers.extend(_independent_scope_blockers(sections["## Scope Inspected"], dispatch))
    try:
        findings = _independent_findings(sections["## Findings"], node_id, status)
    except (TypeError, ValueError) as error:
        findings = ()
        input_blockers.append(str(error))
    if status == "completed" and not findings:
        input_blockers.append("completed independent review requires at least one finding")
    if status == "no-findings":
        inspected_checks = set(_native_field_values(sections["## No-Finding Evidence"], "Inspected"))
        missing_checks = tuple(check for check in _text_list(dispatch, "adversarial_checks") if check not in inspected_checks)
        if missing_checks:
            input_blockers.append("independent no-findings evidence omits dispatched adversarial checks: " + ", ".join(missing_checks))
    try:
        handoffs = _independent_handoffs(sections["## Routing Handoffs"], node_id, dispatch)
    except (TypeError, ValueError) as error:
        handoffs = ()
        input_blockers.append(str(error))
    expected = _state(dispatch, "source_state")
    before = _state(dispatch, "before_state")
    after = _state(dispatch, "after_state")
    native_state_blockers = (
        *_native_fingerprint_proof_blockers(sections["## Fingerprint Proof"], FingerprintEvidence(expected=expected, before=before, after=after)),
        *_native_mutation_blockers(
            sections["## Git State"],
            section="Git State",
            source_label="Source-controlled files changed",
            git_label="Git state mutated",
            source_mutated=False,
            git_mutated=False,
        ),
    )
    observed_fingerprints = _dispatch_fingerprints(dispatch)
    if not observed_fingerprints.matches(before) or not observed_fingerprints.matches(after) or before != after:
        native_state_blockers = (*native_state_blockers, "independent review observed fingerprints differ from the dispatched expected fingerprints")
    if native_state_blockers:
        input_blockers.append("independent native state proof failed validation: " + "; ".join(native_state_blockers))
    if input_blockers:
        msg = "independent native artifact failed contract validation: " + "; ".join(input_blockers)
        raise ValueError(msg)
    skill_path = Path(_required_text(dispatch, "skill_path")).resolve()
    if not skill_path.is_file():
        msg = f"independent review skill file does not exist: {skill_path}"
        raise ValueError(msg)
    reference_paths = tuple(Path(path).resolve() for path in _text_list(dispatch, "reference_paths"))
    if any(not path.is_file() for path in reference_paths):
        msg = "every independent review reference path must exist"
        raise ValueError(msg)
    planned_paths = _text_list(dispatch, "planned_paths", required=True)
    inspected_values = _native_field_values(sections["## Scope Inspected"], "Files")
    files = inspected_values[0]
    if files == INSPECTED_PATHS_POINTER:
        machine_files = {"inspected_paths_reference": INSPECTED_PATHS_POINTER}
    else:
        inspected_paths, _ = _native_repository_path_list(files, label="independent Files")
        machine_files = {"inspected_paths": list(inspected_paths)}
    change_target = _required_text(dispatch, "change_target")
    execution_profile = _required_text(dispatch, "execution_profile")
    evidence_id = _required_text(dispatch, "evidence_id")
    artifact_id = _required_text(dispatch, "artifact_id")
    reference_digests = tuple((str(path), _file_identity_digest(str(path))) for path in reference_paths)
    fingerprints = observed_fingerprints
    audit_inputs = _compiled_audit_inputs(dispatch, payload)
    referenced = bool(_native_field_values(sections["## Scope Inspected"], "Worker payload reference"))
    if audit_inputs is not None:
        sections["## Scope Inspected"] = independent_scope_body(sections["## Scope Inspected"], audit_inputs, section_limit=MAX_NATIVE_SECTION_BYTES)
    expectation = ReviewEvidenceExpectation(
        node_id=node_id,
        requirement_ids=_text_list(dispatch, "requirement_ids"),
        skill_id="repository-independent-review",
        mode="independent-review",
        skill_path=str(skill_path),
        skill_digest=_file_identity_digest(str(skill_path)),
        reference_digests=reference_digests,
        source_state=expected,
        execution_profile=execution_profile,
        selection_reason=_required_text(dispatch, "selection_reason"),
        authorization=_required_text(dispatch, "authorization"),
        change_target=change_target,
        planned_paths=planned_paths,
        planned_path_line_bounds=_path_line_bounds(dispatch, "planned_path_line_bounds"),
        audit_input_identity=audit_inputs,
        canonical_worker_payload=payload if referenced else None,
    )
    evidence = ReviewEvidence(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        evidence_id=evidence_id,
        node_id=node_id,
        requirement_ids=expectation.requirement_ids,
        skill_id="repository-independent-review",
        mode="independent-review",
        skill_path=str(skill_path),
        skill_digest=expectation.skill_digest,
        reference_digests=reference_digests,
        fingerprints=fingerprints,
        execution_profile=execution_profile,
        execution_location=execution_location,
        worker_created=worker_created,
        fresh_context=fresh_context,
        status=status,
        finding_ids=tuple(finding_id for finding_id, _fields in findings),
        validation_requirement_ids=(),
        handoff_ids=tuple(handoff_id for handoff_id, _record in handoffs),
        raw_result_artifact_id=artifact_id,
        raw_result_digest="pending",
        routing_discoveries=tuple(
            RoutingDiscovery(
                handoff_id=handoff_id,
                source_node_id=node_id,
                catalog_id=_required_text(record, "catalog_id"),
                evidence=_required_text(record, "observed_trigger"),
            )
            for handoff_id, record in handoffs
        ),
    )
    results = tuple("matched" if fingerprints.matches(observed) else "mismatched" for observed in (before, after))
    envelope = "\n".join(
        (
            f"- Node ID: {node_id}",
            "- Skill: repository-independent-review",
            "- Mode: independent-review",
            f"- Status: {status}",
            f"- Scope fingerprint: {expected[0]}",
            f"- Worktree fingerprint: {expected[1]}",
            f"- Repository state fingerprint: {expected[2]}",
            f"- Skill file: {skill_path}",
            f"- Change target: {change_target}",
            f"- Files inspected: {files}",
            "- State verification before:",
            f"  - Observed scope fingerprint: {before[0]}",
            f"  - Observed worktree fingerprint: {before[1]}",
            f"  - Observed repository state fingerprint: {before[2]}",
            f"  - Result: {results[0]}",
            "- State verification after:",
            f"  - Observed scope fingerprint: {after[0]}",
            f"  - Observed worktree fingerprint: {after[1]}",
            f"  - Observed repository state fingerprint: {after[2]}",
            f"  - Result: {results[1]}",
            "- Source-controlled files changed: none",
            "- Git state mutated: no",
            *(
                (f"- External metadata transitions reference: {canonical_json(metadata_transition_reference(fingerprints.metadata_transitions))}",)
                if fingerprints.metadata_transitions
                else ()
            ),
            f"- Limitations: {'; '.join(limitations) or 'none'}",
        )
    )
    machine_payload = {
        "after_repository_state_fingerprint": after[2],
        "after_scope_fingerprint": after[0],
        "after_worktree_fingerprint": after[1],
        "artifact_id": artifact_id,
        "before_repository_state_fingerprint": before[2],
        "before_scope_fingerprint": before[0],
        "before_worktree_fingerprint": before[1],
        "change_target": change_target,
        "evidence_id": evidence_id,
        "finding_ids": list(evidence.finding_ids),
        "git_mutated": False,
        "handoff_ids": list(evidence.handoff_ids),
        **machine_files,
        "mode": "independent-review",
        "node_id": node_id,
        "predecessor_evidence_ids": [],
        "repository_state_fingerprint": expected[2],
        "requirement_ids": list(evidence.requirement_ids),
        "result_type": "independent-review-result",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "scope_fingerprint": expected[0],
        "skill_id": "repository-independent-review",
        "source_mutated": False,
        "status": status,
        "validation_requirement_ids": [],
        "worktree_fingerprint": expected[1],
    }
    output_sections = ChainMap(
        {
            "## Findings": _independent_findings_body(findings, status),
            "## Routing Handoffs": _handoffs_body(handoffs),
            "## Review Graph Envelope": envelope,
            "## Machine Evidence": f"{NATIVE_EVIDENCE_BLOCK_OPEN}{canonical_json(machine_payload)}{NATIVE_EVIDENCE_BLOCK_CLOSE}",
        },
        sections,
    )
    ordered = (*_INDEPENDENT_NATIVE_SECTIONS, "## Review Graph Envelope", "## Machine Evidence")
    content = ("# Repository Independent Review\n\n" + "\n\n".join(f"{section}\n\n{output_sections[section]}" for section in ordered) + "\n").encode()
    evidence = replace(evidence, raw_result_digest=digest_bytes(content))
    assessment = assess_review_evidence(expectation, evidence)
    native_blockers = _review_native_result_blockers(content, expectation, evidence)
    blockers = (*assessment.blockers, *native_blockers)
    if blockers:
        msg = "compiled independent review failed verification: " + "; ".join(blockers)
        raise ValueError(msg)
    normalized = _independent_normalized_record(content, expectation, evidence)
    return content, {
        "artifact_digest": evidence.raw_result_digest,
        "evidence": asdict(evidence),
        "expectation": asdict(expectation),
        **({"handoff_catalog_ids": sorted(_handoff_catalog_ids(dispatch))} if handoffs else {}),
        "native_input_digest": digest_bytes(native_content),
        "normalized_record": normalized,
    }


def compile_independent_payload(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Compile structured judgments through the existing native evidence verifier."""
    dispatch, payload = document.get("dispatch"), document.get("payload")
    if not isinstance(dispatch, dict) or not isinstance(payload, dict):
        msg = "compile-independent-review input requires dispatch and payload objects"
        raise TypeError(msg)
    native = render_independent_payload(payload, dispatch, section_limit=MAX_NATIVE_SECTION_BYTES)
    blockers = _review_command_policy_blockers(dispatch, payload)
    if blockers:
        raise ValueError("; ".join(blockers))
    content, metadata = _compile_independent_native(dispatch, payload, native)
    metadata["payload_digest"] = digest_json(payload)
    return content, metadata


def _independent_normalized_record(content: bytes, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> dict[str, Any]:
    """Rebuild the independent evidence record from its native report sections and bound review identity."""
    text = content.decode("utf-8", errors="strict")
    ordered = (*_INDEPENDENT_NATIVE_SECTIONS, "## Review Graph Envelope", "## Machine Evidence")
    headings = NativeHeadings(text)
    sections, blockers = headings.section_bodies(ordered)
    heading_blockers = headings.heading_blockers("# Repository Independent Review", ordered)
    if blockers or heading_blockers or sections is None:
        msg = "cannot derive normalized independent review from malformed native sections"
        raise ValueError(msg)
    findings: list[dict[str, str]] = []
    for finding_id, body in _native_records(sections["## Findings"], "ID"):
        fields, field_blockers = _native_record_fields(
            body, section=f"independent Finding {finding_id}", labels=("Severity", "Location", "Summary", "Evidence", "Impact", "Owner", "Remediation")
        )
        if field_blockers:
            msg = "; ".join(field_blockers)
            raise ValueError(msg)
        findings.append(
            {
                "evidence": fields["Evidence"],
                "finding_id": finding_id,
                "impact": fields["Impact"],
                "location": fields["Location"],
                "owner": fields["Owner"],
                "remediation": fields["Remediation"],
                "severity": fields["Severity"],
                "summary": fields["Summary"],
            }
        )
    handoffs: list[dict[str, Any]] = []
    for handoff_id, body in _native_records(sections["## Routing Handoffs"], "Handoff ID"):
        fields, field_blockers = _native_record_fields(
            body, section=f"independent Handoff {handoff_id}", labels=("Catalog ID", "Observed trigger", "Reason", "Scope")
        )
        if field_blockers:
            msg = "; ".join(field_blockers)
            raise ValueError(msg)
        scope, scope_blockers = _native_repository_path_list(fields["Scope"], label=f"independent Handoff {handoff_id} Scope")
        if scope_blockers:
            msg = "; ".join(scope_blockers)
            raise ValueError(msg)
        handoffs.append(
            {
                "catalog_id": fields["Catalog ID"],
                "handoff_id": handoff_id,
                "observed_trigger": fields["Observed trigger"],
                "reason": fields["Reason"],
                "scope": list(scope),
            }
        )
    limitations = _native_field_values(sections["## Review Graph Envelope"], "Limitations")
    context = (
        _canonical_worker_payload(content, expectation=expectation)
        if expectation.canonical_worker_payload is not None or b"- Canonical worker payload: " in content
        else {}
    )
    if context:
        files_inspected = context["files_inspected"]
    else:
        files = _native_field_values(sections["## Scope Inspected"], "Files")[0]
        paths, errors = _native_repository_path_list(files, label="independent Files")
        if errors:
            raise ValueError("; ".join(errors))
        files_inspected = list(paths)
    return {
        **{key: context[key] for key in ("commands_executed", "git_dependencies", "nearby_contract_owners") if key in context},
        **normalized_read_provenance(expectation.audit_input_identity),
        "artifact_digest": evidence.raw_result_digest,
        "artifact_id": evidence.raw_result_artifact_id,
        "changes": [],
        "evidence_id": evidence.evidence_id,
        "files_inspected": files_inspected,
        "observed_source_state": list(evidence.fingerprints.after),
        "findings": findings,
        "handoffs": handoffs,
        "limitations": [] if limitations == ("none",) else list(limitations),
        "mode": "independent-review",
        "node_id": evidence.node_id,
        "record_type": "review",
        "requirement_ids": list(evidence.requirement_ids),
        "selection_reason": expectation.selection_reason,
        "skill_id": evidence.skill_id,
        "status": evidence.status,
        "validation_requirements": [],
    }


def _validation_unit(raw: dict[str, Any]) -> ValidationUnit:
    """Restore commands, artifact declarations, execution policy, and isolation requirements from a saved validation unit."""
    executor_permissions(_text_list(raw, "features"))
    allowed_artifacts = tuple(
        ValidationArtifact(
            path=_required_text(item, "path"),
            kind=_required_text(item, "kind"),
            repository_status=_required_text(item, "repository_status"),
            status_source=_required_text(item, "status_source"),
            artifact_id=item.get("artifact_id"),
            artifact_digest=item.get("artifact_digest"),
            artifact_digest_mode=item.get("artifact_digest_mode"),
            status_rule=item.get("status_rule"),
        )
        for item in _records(raw, "allowed_artifacts")
    )
    raw_plans = raw.get("requirement_plans", [])
    if not isinstance(raw_plans, list) or any(not isinstance(plan, list) or len(plan) != 7 for plan in raw_plans):
        msg = "validation_unit.requirement_plans must contain seven-field arrays"
        raise ValueError(msg)
    isolation_root = raw.get("isolation_root")
    if isolation_root is not None and (not isinstance(isolation_root, str) or not isolation_root.strip()):
        msg = "validation_unit.isolation_root must be a non-empty string or null"
        raise ValueError(msg)
    if isinstance(isolation_root, str) and not Path(isolation_root).is_absolute():
        msg = "validation_unit.isolation_root must be absolute"
        raise ValueError(msg)
    if raw.get("requires_isolation", False) and isolation_root is None:
        msg = "validation_unit requiring isolation must declare isolation_root"
        raise ValueError(msg)
    return ValidationUnit(
        node_id=_required_text(raw, "node_id"),
        requirement_ids=_text_list(raw, "requirement_ids"),
        source_state=_state(raw, "source_state"),
        commands=_text_list(raw, "commands"),
        doi_plan=DoiPlan.from_document(raw["doi_plan"]) if raw.get("doi_plan") is not None else None,
        working_directories=_text_list(raw, "working_directories"),
        environment=_required_text(raw, "environment"),
        toolchain=_required_text(raw, "toolchain"),
        features=_text_list(raw, "features"),
        platform=_required_text(raw, "platform"),
        artifact_owner=_required_text(raw, "artifact_owner"),
        mutation_lock=_required_text(raw, "mutation_lock"),
        request=_required_text(raw, "request"),
        requested_scope=_required_text(raw, "requested_scope"),
        capture_command=_required_text(raw, "capture_command"),
        captured_paths=_text_list(raw, "captured_paths"),
        requirement_plans=tuple(tuple(plan) for plan in raw_plans),
        dependency_policy=_required_text(raw, "dependency_policy"),
        meaningful_skips=_text_list(raw, "meaningful_skips"),
        execution_strategy=_required_text(raw, "execution_strategy"),
        independence_basis=_required_text(raw, "independence_basis"),
        planning_blocker=raw.get("planning_blocker"),
        allowed_artifacts=allowed_artifacts,
        canonical_recipe=raw.get("canonical_recipe"),
        evidence_ids=_text_list(raw, "evidence_ids"),
        required=raw.get("required", True),
        baseline=raw.get("baseline", False),
        requirement_requests=_string_pairs(raw, "requirement_requests"),
        expected_workspace_effects=_string_tuple(raw, "expected_workspace_effects"),
        requires_isolation=raw.get("requires_isolation", False),
        isolation_root=isolation_root,
    )


def _string_tuple(raw: dict[str, Any], name: str) -> tuple[str, ...]:
    """Read a string list or tuple in order and default an absent field to an empty tuple."""
    value = raw.get(name, [])
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        msg = f"{name} must be a string array"
        raise ValueError(msg)
    return tuple(cast("list[str] | tuple[str, ...]", value))


def _pairs(raw: dict[str, Any], name: str) -> tuple[tuple[object, object], ...]:
    """Restore only two-element arrays, preserving their order."""
    value = raw.get(name, [])
    if not isinstance(value, (list, tuple)):
        msg = f"{name} must be an array"
        raise TypeError(msg)
    if any(not isinstance(item, (list, tuple)) or len(item) != 2 for item in value):
        msg = f"{name} must contain two-element arrays"
        raise ValueError(msg)
    return tuple((item[0], item[1]) for item in value)


def _string_pairs(raw: dict[str, Any], name: str) -> tuple[tuple[str, str], ...]:
    """Restore an ordered tuple of string pairs from a serialized plan field."""
    pairs = _pairs(raw, name)
    if any(not isinstance(part, str) for pair in pairs for part in pair):
        msg = f"{name} must contain string pairs"
        raise ValueError(msg)
    return cast("tuple[tuple[str, str], ...]", pairs)


def _path_line_bounds(raw: dict[str, Any], name: str) -> tuple[tuple[str, int], ...]:
    """Restore path and integer line-bound pairs used to verify reported finding locations."""
    bounds = _pairs(raw, name)
    if any(not isinstance(path, str) or type(bound) is not int or bound < 0 for path, bound in bounds):
        msg = f"{name} must contain path and nonnegative integer pairs"
        raise ValueError(msg)
    return cast("tuple[tuple[str, int], ...]", bounds)


def _fingerprint_evidence(raw: dict[str, Any]) -> FingerprintEvidence:
    """Parse the expected, before, and after source states and any recorded metadata transitions."""
    return FingerprintEvidence(
        expected=_state(raw, "expected"),
        before=_state(raw, "before"),
        after=_state(raw, "after"),
        metadata_transitions=tuple(metadata_transition(item) for item in _records(raw, "metadata_transitions")),
    )


def _dispatch_fingerprints(dispatch: dict[str, Any]) -> FingerprintEvidence:
    """Collect the dispatch's source observations into the fingerprint evidence used by the compiler."""
    return _fingerprint_evidence(
        {
            "expected": dispatch["source_state"],
            "before": dispatch["before_state"],
            "after": dispatch["after_state"],
            "metadata_transitions": dispatch.get("external_metadata_transitions", []),
        }
    )


def _audit_input_identity(raw: object) -> AuditInputIdentity | None:
    """Restore direct and inherited audit inputs and discoveries, preserving None when no identity was recorded."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        msg = "audit input identity must be an object"
        raise TypeError(msg)
    return AuditInputIdentity(
        _string_tuple(raw, "owned_paths"),
        _string_tuple(raw, "inspected_paths"),
        _string_tuple(raw, "nearby_contract_owners"),
        _string_pairs(raw, "instruction_digests"),
        _string_pairs(raw, "retained_inputs"),
        _string_pairs(raw, "runtime_inputs"),
        _string_tuple(raw, "protocol_commands"),
        _string_tuple(raw, "command_read_paths"),
        _string_tuple(raw, "inherited_paths"),
        _string_tuple(raw, "inherited_dependency_paths"),
        tuple(SourceDiscovery.parse(item) for item in _records(raw, "source_discoveries")),
        tuple(ArtifactRead.parse(item) for item in _records(raw, "artifact_reads")),
    )


def _review_expectation(raw: dict[str, Any]) -> ReviewEvidenceExpectation:
    """Restore the review assignment and its optional expected final state, coverage, and canonical worker payload."""
    expected_after = _state(raw, "expected_after_state") if raw.get("expected_after_state") is not None else None
    payload = raw.get("canonical_worker_payload")
    if payload is not None:
        if raw.get("mode") == "independent-review":
            require_schema(payload, _INDEPENDENT_PAYLOAD_SCHEMA)
        else:
            require_schema(payload, _review_payload_schema(raw))
    coverage = raw.get("coverage_reuse")
    if coverage is not None and not isinstance(coverage, dict):
        msg = "coverage_reuse must be an object or null"
        raise TypeError(msg)
    return ReviewEvidenceExpectation(
        node_id=_required_text(raw, "node_id"),
        requirement_ids=_string_tuple(raw, "requirement_ids"),
        skill_id=_required_text(raw, "skill_id"),
        mode=_required_text(raw, "mode"),
        skill_path=_required_text(raw, "skill_path"),
        skill_digest=_required_text(raw, "skill_digest"),
        reference_digests=_string_pairs(raw, "reference_digests"),
        source_state=_state(raw, "source_state"),
        execution_profile=_required_text(raw, "execution_profile"),
        selection_reason=_required_text(raw, "selection_reason"),
        authorization=_required_text(raw, "authorization"),
        expected_after_state=expected_after,
        source_mutation_allowed=_required_bool(raw, "source_mutation_allowed", default=False),
        predecessor_evidence_ids=_string_tuple(raw, "predecessor_evidence_ids"),
        change_target=raw.get("change_target"),
        planned_paths=_string_tuple(raw, "planned_paths"),
        planned_path_line_bounds=_path_line_bounds(raw, "planned_path_line_bounds"),
        audit_input_identity=_audit_input_identity(raw.get("audit_input_identity")),
        coverage_reuse=coverage,
        canonical_worker_payload=payload,
    )


class _EvidenceFields(TypedDict):
    """Validated constructor fields common to review and validation evidence."""

    schema_version: int
    evidence_id: str
    node_id: str
    requirement_ids: tuple[str, ...]
    skill_digest: str
    reference_digests: tuple[tuple[str, str], ...]
    fingerprints: FingerprintEvidence
    execution_profile: str
    execution_location: str
    worker_created: bool
    fresh_context: bool
    status: str
    raw_result_artifact_id: str
    raw_result_digest: str
    source_mutated: bool
    git_mutated: bool


def _evidence_fields(raw: dict[str, Any], kind: str) -> _EvidenceFields:
    """Read the execution identity, observed state and raw artifact from either envelope."""
    envelope = ReviewEvidence if kind == "review" else ValidationEvidence
    if unknown := raw.keys() - envelope.__dataclass_fields__.keys():
        msg = f"{kind} evidence contains unsupported fields: {sorted(unknown)}"
        raise ValueError(msg)
    fingerprints = raw.get("fingerprints")
    if not isinstance(fingerprints, dict):
        msg = f"{kind} evidence fingerprints must be an object"
        raise TypeError(msg)
    return _EvidenceFields(
        schema_version=_required_int(raw, "schema_version"),
        evidence_id=_required_text(raw, "evidence_id"),
        node_id=_required_text(raw, "node_id"),
        requirement_ids=_string_tuple(raw, "requirement_ids"),
        skill_digest=_required_text(raw, "skill_digest"),
        reference_digests=_string_pairs(raw, "reference_digests"),
        fingerprints=_fingerprint_evidence(fingerprints),
        execution_profile=_required_text(raw, "execution_profile"),
        execution_location=_required_text(raw, "execution_location"),
        worker_created=_required_bool(raw, "worker_created"),
        fresh_context=_required_bool(raw, "fresh_context"),
        status=_required_text(raw, "status"),
        raw_result_artifact_id=_required_text(raw, "raw_result_artifact_id"),
        raw_result_digest=_required_text(raw, "raw_result_digest"),
        source_mutated=_required_bool(raw, "source_mutated"),
        git_mutated=_required_bool(raw, "git_mutated"),
    )


def _review_evidence(raw: dict[str, Any]) -> ReviewEvidence:
    """Parse observed review fingerprints, findings, requirements, and handoffs from the evidence envelope."""
    raw_discoveries = raw.get("routing_discoveries", [])
    if not isinstance(raw_discoveries, list) or any(not isinstance(discovery, dict) for discovery in raw_discoveries):
        msg = "review evidence routing_discoveries must be an object array"
        raise TypeError(msg)
    return ReviewEvidence(
        **_evidence_fields(raw, "review"),
        skill_id=_required_text(raw, "skill_id"),
        mode=_required_text(raw, "mode"),
        skill_path=_required_text(raw, "skill_path"),
        finding_ids=_string_tuple(raw, "finding_ids"),
        validation_requirement_ids=_string_tuple(raw, "validation_requirement_ids"),
        handoff_ids=_string_tuple(raw, "handoff_ids"),
        predecessor_evidence_ids=_string_tuple(raw, "predecessor_evidence_ids"),
        routing_discoveries=tuple(
            RoutingDiscovery(
                handoff_id=_required_text(discovery, "handoff_id"),
                source_node_id=_required_text(discovery, "source_node_id"),
                catalog_id=_required_text(discovery, "catalog_id"),
                evidence=_required_text(discovery, "evidence"),
            )
            for discovery in raw_discoveries
        ),
    )


def _validation_expectation(raw: dict[str, Any]) -> ValidationEvidenceExpectation:
    """Restore the validator's execution profile, location, and required validation unit."""
    unit = raw.get("validation_unit")
    if not isinstance(unit, dict):
        msg = "validation expectation requires validation_unit"
        raise TypeError(msg)
    return ValidationEvidenceExpectation(
        node_id=_required_text(raw, "node_id"),
        requirement_ids=_string_tuple(raw, "requirement_ids"),
        skill_path=_required_text(raw, "skill_path"),
        skill_digest=_required_text(raw, "skill_digest"),
        reference_digests=_string_pairs(raw, "reference_digests"),
        source_state=_state(raw, "source_state"),
        execution_profile=_required_text(raw, "execution_profile"),
        execution_location=_required_text(raw, "execution_location"),
        validation_unit=_validation_unit(unit),
    )


def _validation_evidence(raw: dict[str, Any]) -> ValidationEvidence:
    """Restore validator outcomes, mutation flags, source fingerprints, and raw-result identity."""
    return ValidationEvidence(
        **_evidence_fields(raw, "validation"),
        command_identity_digest=_required_text(raw, "command_identity_digest"),
        environment_digest=_required_text(raw, "environment_digest"),
    )


def _validation_state_verification(dispatch: dict[str, Any], evidence: ValidationEvidence) -> str:
    """Render before and after source observations and the validator's recorded metadata transitions."""
    result = "blocked" if evidence.status == "blocked" else "matched"
    return "\n".join(
        (
            f"- Before command: {_required_text(dispatch, 'state_verification_command')}",
            f"  - Observed scope fingerprint: {evidence.fingerprints.before[0]}",
            f"  - Observed worktree fingerprint: {evidence.fingerprints.before[1]}",
            f"  - Observed repository state fingerprint: {evidence.fingerprints.before[2]}",
            f"  - Result: {result}",
            f"- After command: {_required_text(dispatch, 'state_verification_command')}",
            f"  - Observed scope fingerprint: {evidence.fingerprints.after[0]}",
            f"  - Observed worktree fingerprint: {evidence.fingerprints.after[1]}",
            f"  - Observed repository state fingerprint: {evidence.fingerprints.after[2]}",
            f"  - Result: {result}",
            *(
                (f"- External metadata transitions reference: {canonical_json(metadata_transition_reference(evidence.fingerprints.metadata_transitions))}",)
                if evidence.fingerprints.metadata_transitions
                else ()
            ),
        )
    )


def _validation_artifacts_body(
    unit: ValidationUnit, workspace_after: _WorkspaceSnapshot, *, passed: bool, claims: tuple[ArtifactIdentity, ...] = ()
) -> tuple[str, tuple[ValidationArtifact, ...]]:
    """Match worker outputs with approved artifacts and workspace observations before rendering their identities."""
    reported = {item.path: item for item in claims}
    artifacts: list[ValidationArtifact] = []
    bodies: list[str] = []
    for approved in unit.allowed_artifacts:
        raw = reported.get(approved.path)
        observed = workspace_after.get(approved.path)
        if observed is None:
            msg = f"trusted workspace_after snapshot lacks validation artifact {approved.path}"
            raise ValueError(msg)
        if not isinstance(observed, _WorkspaceArtifact):
            msg = f"validation artifact {approved.path} requires an artifact snapshot, not a retained directory inventory"
            raise ValueError(msg)  # noqa: TRY004 - an inventory in an artifact slot is an invalid snapshot value.
        if approved.kind == "coverage-product" and (
            observed.snapshot_mode not in {"content-sha256-v1", "absent-v1"}
            # Landlock may have created an empty file to limit access to this leaf.
            or (passed and (not observed.exists or observed.digest == digest_bytes(b"")))
        ):
            msg = f"coverage product requires exact file content for successful validation: {approved.path}"
            raise ValueError(msg)
        if not observed.exists and raw is not None:
            msg = f"validation payload claims an artifact absent from the trusted snapshot: {approved.path}"
            raise ValueError(msg)
        path = approved.path
        kind = approved.kind
        repository_status = approved.repository_status
        artifact_id = approved.artifact_id
        artifact_digest = observed.digest
        if observed.status != repository_status:
            msg = f"validation artifact {path} repository status differs from trusted snapshot"
            raise ValueError(msg)
        if raw is not None and (raw.artifact_id, raw.digest, raw.digest_mode) != (artifact_id, artifact_digest, observed.snapshot_mode):
            msg = f"validation artifact {path} identity differs from the trusted workspace snapshot"
            raise ValueError(msg)
        if approved.artifact_digest is not None and (artifact_digest, observed.snapshot_mode) != (approved.artifact_digest, approved.artifact_digest_mode):
            msg = f"validation artifact {path} changed its approved digest or digest mode"
            raise ValueError(msg)
        artifact = ValidationArtifact(
            path=path,
            kind=kind,
            repository_status=repository_status,
            artifact_id=artifact_id,
            artifact_digest=artifact_digest,
            artifact_digest_mode=observed.snapshot_mode,
            status_source=approved.status_source,
            status_rule=approved.status_rule,
        )
        artifacts.append(artifact)
        bodies.append(
            "\n".join(
                (
                    f"- Path: {path}",
                    f"  - Artifact ID: {artifact_id or 'none'}",
                    f"  - Artifact digest: {artifact_digest}",
                    f"  - Artifact digest mode: {observed.snapshot_mode}",
                    f"  - Kind: {kind}",
                    f"  - Repository status: {repository_status}",
                    f"  - Status source: {approved.status_source}",
                    f"  - Status rule: {approved.status_rule or 'none'}",
                )
            )
        )
    return "\n".join(bodies) or "none", tuple(artifacts)


def _validation_executions_body(
    payload: ValidationPayload, evidence: ValidationEvidence, expectation_environment: str, artifacts: tuple[ValidationArtifact, ...]
) -> tuple[str, tuple[str, ...]]:
    """Render the parsed outcomes and their observed artifact identities."""
    artifact_by_path = {artifact.path: artifact for artifact in artifacts}
    _require_present_outputs(payload, {path for path, artifact in artifact_by_path.items() if artifact.artifact_digest_mode == "absent-v1"})
    results: list[str] = []
    bodies: list[str] = []
    for ordinal, execution in enumerate(payload.executions, start=1):
        command_label, command_text = validation_command_field(execution.command)
        result = execution.result.value
        result_artifacts = execution.artifact_paths
        artifact_references = (
            json.dumps(
                [
                    {
                        "artifact_digest": artifact_by_path[path].artifact_digest,
                        "artifact_digest_mode": artifact_by_path[path].artifact_digest_mode,
                        "artifact_id": artifact_by_path[path].artifact_id,
                        "path": path,
                    }
                    for path in result_artifacts
                ],
                sort_keys=True,
                separators=(",", ":"),
            )
            if result_artifacts
            else "none"
        )
        results.append(result)
        exit_code = execution.outcome.exit_code
        exit_code_text = "none" if exit_code is None else str(exit_code)
        elapsed = execution.outcome.elapsed
        elapsed_text = "none" if elapsed is None else str(elapsed)
        if isinstance(elapsed, float) and elapsed == 0:
            elapsed_text = "0"
        bodies.append(
            "\n".join(
                (
                    f"- Execution ID: {evidence.node_id}-exec-{ordinal}",
                    f"  - Executor: {execution.executor}",
                    f"  - {command_label}: {command_text}",
                    f"  - Working directory: {execution.working_directory}",
                    f"  - Environment/configuration: {expectation_environment}",
                    f"  - Result: {result}",
                    f"  - Exit code: {exit_code_text}",
                    f"  - Elapsed: {elapsed_text}",
                    f"  - Evidence: {execution.evidence}",
                    f"  - Log or artifact: {artifact_references}",
                )
            )
        )
    return "\n".join(bodies) or "none", tuple(results)


def _require_present_outputs(payload: ValidationPayload, absent: set[str]) -> None:
    """The dispatch binds permitted roots. The observed workspace establishes presence."""
    for index, execution in enumerate(payload.executions):
        if missing := sorted(absent.intersection(execution.artifact_paths)):
            msg = f"$.executions[{index}].artifact_paths references absent outputs: {', '.join(missing)}; omit absent output references"
            raise ValueError(msg)


def _validation_normalized_record(
    payload: dict[str, Any],
    evidence: ValidationEvidence,
    capture: dict[str, Any] | None = None,
    *,
    binding: ContractBinding | DoiPlan | None,
    audit: Mapping[str, object],
) -> dict[str, Any]:
    """Build the retained validator record, binding contract and citation inputs when available."""
    record = {
        "schema_version": 4,
        **({"failure_kind": payload["failure_kind"]} if "failure_kind" in payload else {}),
        **({"git_dependencies": payload["git_dependencies"]} if "git_dependencies" in payload else {}),
        **({"native_ci": payload["native_ci"]} if "native_ci" in payload else {}),
        "observed_source_state": list(evidence.fingerprints.after),
        "artifact_digest": evidence.raw_result_digest,
        "artifact_id": evidence.raw_result_artifact_id,
        "artifacts": list(_records(payload, "artifacts")),
        "command_identity_digest": evidence.command_identity_digest,
        "environment_digest": evidence.environment_digest,
        "evidence_id": evidence.evidence_id,
        "executions": list(_records(payload, "executions")),
        "findings": [],
        "handoffs": [],
        "limitations": list(_text_list(payload, "limitations")),
        "mode": "validation",
        "node_id": evidence.node_id,
        "payload_digest": digest_json(payload),
        "record_type": "validation",
        "requirement_ids": list(evidence.requirement_ids),
        "skill_id": "review-validator",
        "status": evidence.status,
        "validation": [
            {"evidence_id": evidence.evidence_id, "requirement_id": requirement_id, "status": evidence.status} for requirement_id in evidence.requirement_ids
        ],
    }
    inputs = source_snapshot(capture) if capture is not None and "repository_state_format" in capture else None
    if inputs is not None:
        if inputs.source_state != evidence.fingerprints.after:
            msg = "validation source capture differs from its observed source state"
            raise ValueError(msg)
        record["source_inputs"] = json.loads(canonical_json(asdict(inputs)))
        selections = [
            {"command": item["command"], "algorithm": item["selection_algorithm"], "paths": list(inputs.repository_selection_paths)}
            for item in payload.get("git_dependencies", [])
            if item["kind"] == "input-selection"
        ]
        if selections:
            record["input_selection_bindings"] = selections
        if isinstance(binding, ContractBinding):
            record["contract_binding"] = binding.to_document()
    if binding is not None and not isinstance(binding, ContractBinding):
        record["doi_plans"] = {binding.operation_id: binding.to_document()}
        if evidence.status in {"passed", "failed"}:
            (execution,) = record["executions"]
            timed_digest = verify_doi_receipt(binding, execution, audit.get("doi_receipt"))
            if timed_digest is None and record.get("failure_kind") == "source":
                msg = "a DOI source failure requires a completed report"
                raise ValueError(msg)
            if timed_digest is not None:
                if inputs is None:
                    msg = "completed DOI validation requires a source capture"
                    raise ValueError(msg)
                record.update(accepted_doi_inputs(record, inputs, binding, timed_digest))
    return record


def _workspace_path(path: str, repository_root: Path, *, follow_symlinks: bool = True) -> Path:
    """Interpret relative paths from the checkout and optionally resolve symlinks for filesystem identity checks."""
    candidate = Path(path)
    absolute = candidate if candidate.is_absolute() else repository_root / candidate
    return absolute.resolve(strict=False) if follow_symlinks else absolute


def _bounded_workspace_directory_digest(path: Path) -> str:
    """Hash bounded root metadata for cache/build trees without reading contents."""
    root_stat = path.stat()
    all_entry_metadata: list[dict[str, object]] = []
    truncated = False
    with os.scandir(path) as stream:
        ordered_entries = sorted(stream, key=lambda item: item.name)
        truncated = len(ordered_entries) > _BOUNDED_WORKSPACE_ENTRY_LIMIT
        for entry in ordered_entries:
            stat = entry.stat(follow_symlinks=False)
            if entry.is_symlink():
                kind = "symlink"
            elif entry.is_file(follow_symlinks=False):
                kind = "file"
            elif entry.is_dir(follow_symlinks=False):
                kind = "directory"
            else:
                kind = "special"
            all_entry_metadata.append({"kind": kind, "mode": stat.st_mode, "mtime_ns": stat.st_mtime_ns, "name": entry.name, "size": stat.st_size})
    manifest = {
        "entry_limit": _BOUNDED_WORKSPACE_ENTRY_LIMIT,
        "entry_count": len(all_entry_metadata),
        "entry_metadata_digest": digest_json(all_entry_metadata),
        "entry_name_digest": digest_json([entry["name"] for entry in all_entry_metadata]),
        "policy": _BOUNDED_WORKSPACE_POLICY,
        "root": {"mode": root_stat.st_mode, "mtime_ns": root_stat.st_mtime_ns, "size": root_stat.st_size},
        "sampled_entries": all_entry_metadata[:_BOUNDED_WORKSPACE_ENTRY_LIMIT],
        "truncated": truncated,
    }
    return digest_json(manifest)


def _workspace_file_digest(path: Path) -> str:
    """Stream exact file bytes using bounded memory."""
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _link_target(path: Path) -> str:
    """Retain literal link text for workspace snapshots and archived logs."""
    return os.readlink(path)  # noqa: PTH115 - Path.readlink normalizes the target.


def _fail_walk(error: OSError) -> None:
    """Never silently exclude unreadable subtrees from a validation log."""
    raise error


def _recursive_workspace_directory_digest(path: Path, *, log: bool = False, legacy_links: bool = False) -> str:
    """Hash every log entry, pruning known cache and build subtrees only for other outputs."""
    records: list[dict[str, object]] = []
    for directory, directory_names, file_names in path.walk(top_down=True, follow_symlinks=False, on_error=_fail_walk if log else None):
        retained_directories: list[str] = []
        for name in sorted(directory_names):
            child = directory / name
            relative = child.relative_to(path).as_posix()
            if not log and name in _BOUNDED_WORKSPACE_DIRECTORY_NAMES:
                records.append(
                    {"digest": _bounded_workspace_directory_digest(child), "digest_mode": _BOUNDED_WORKSPACE_POLICY, "kind": "directory", "path": relative}
                )
            else:
                records.append({"kind": "directory", "path": relative})
                retained_directories.append(name)
        directory_names[:] = retained_directories
        for name in sorted(file_names):
            child = directory / name
            relative = child.relative_to(path).as_posix()
            if child.is_symlink():
                target = str(child.readlink()) if legacy_links else _link_target(child)
                records.append({"kind": "symlink", "path": relative, "target": target})
            elif child.is_file():
                records.append({"digest": _archived_log_digest(child) if log else _workspace_file_digest(child), "kind": "file", "path": relative})
            elif log:
                msg = f"unsupported special file in validation log directory: {child}"
                raise ValueError(msg)
            else:
                records.append({"kind": "special", "mode": child.stat().st_mode, "path": relative})
    records.sort(key=lambda item: str(item["path"]))
    return digest_json(records)


def _workspace_content_digest(path: Path, *, declared_cache: bool = False, log: bool = False, legacy_links: bool = False) -> tuple[bool, str, str]:
    """Snapshot literal links. Only legacy log recovery needs the former normalized representation."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False, digest_bytes(b"absent"), "absent-v1"
    if stat.S_ISLNK(mode):
        target = str(path.readlink()).encode() if legacy_links else os.fsencode(_link_target(path))
        return True, digest_bytes(b"symlink:" + target), "symlink-target-v1"
    if stat.S_ISREG(mode):
        return True, _workspace_file_digest(path), "content-sha256-v1"
    if not stat.S_ISDIR(mode):
        if log:
            msg = f"unsupported special file as validation log: {path}"
            raise ValueError(msg)
        return True, digest_bytes(f"special:{mode}".encode()), "special-metadata-v1"
    if not log and (declared_cache or path.name in _BOUNDED_WORKSPACE_DIRECTORY_NAMES):
        return True, _bounded_workspace_directory_digest(path), _BOUNDED_WORKSPACE_POLICY
    return True, _recursive_workspace_directory_digest(path, log=log, legacy_links=legacy_links), _RECURSIVE_WORKSPACE_POLICY


def _git_path_status(repository_root: Path, path: Path) -> str:
    """Classify a workspace path using repository Git rules and distinguish paths outside the checkout."""
    if not path.is_relative_to(repository_root):
        return "outside-repository"
    git = shutil.which("git")
    if git is None:
        msg = "git is required to classify validation workspace paths"
        raise ValueError(msg)
    relative = path.relative_to(repository_root).as_posix()
    tracked = run_command_bytes(
        git, ("--literal-pathspecs", "-C", str(repository_root), "ls-files", "--error-unmatch", "--", relative), check=False, timeout=10
    )
    if tracked.returncode not in {0, 1}:
        tracked.check_returncode()
    if tracked.returncode == 0:
        return "tracked"
    try:
        status_source, status_rule = _verified_artifact_status(relative, "ignored", repository_root)
    except ValueError:
        return "untracked"
    return "ignored" if status_source == "repository-rule" and status_rule is not None else "untracked"


def _coverage_directories(unit: ValidationUnit) -> dict[str, str]:
    """Identify directories whose undeclared contents must survive validation."""
    return {str(Path(item.path).parent): item.repository_status for item in unit.allowed_artifacts if item.kind == "coverage-product"}


def _coverage_names_by_directory(paths: set[Path]) -> dict[tuple[int, int], set[str]]:
    """Index declared names by their containing directory, including alternate spellings of that directory."""
    names: dict[tuple[int, int], set[str]] = {}
    for path in paths:
        try:
            parent = path.parent.stat()
        except FileNotFoundError:
            continue
        names.setdefault((parent.st_dev, parent.st_ino), set()).add(path.name)
    return names


def _stored_coverage_names(directory: Path, entries: set[str], declared: set[str]) -> set[str]:
    """Select directory entries without conflating distinct hard links or following a leaf symlink."""
    matched = declared & entries
    for name in declared - entries:
        folded = unicodedata.normalize("NFD", name).casefold()
        candidates = [entry for entry in entries if unicodedata.normalize("NFD", entry).casefold() == folded]
        if len(candidates) == 1:
            with suppress(FileNotFoundError):
                if os.path.samestat((directory / name).lstat(), (directory / candidates[0]).lstat()):
                    matched.add(candidates[0])
    return matched


def _retained_tree_inventory(directory: Path, outputs: set[Path]) -> tuple[str, list[str]]:
    """Bind retained entries and identify existing product parents without reading file payloads."""
    digest = hashlib.sha256(canonical_json(str(directory)).encode() + b"\n")
    output_names = _coverage_names_by_directory(outputs)
    parent_names = _coverage_names_by_directory({parent for output in outputs for parent in output.parents})
    existing_parents: list[str] = []

    def raise_walk_error(error: OSError) -> None:
        raise error

    if directory.exists():
        root_info = directory.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            msg = f"coverage products require a directory: {directory}"
            raise ValueError(msg)
        root_identity = [".", root_info.st_mode, root_info.st_dev, root_info.st_ino]
        existing_parents.append(digest_json(root_identity))
        for root, dirs, files in directory.walk(on_error=raise_walk_error, follow_symlinks=False):
            info = root.stat()
            key = (info.st_dev, info.st_ino)
            entries = set(dirs + files)
            excluded = _stored_coverage_names(root, entries, output_names.get(key, set()))
            structural = _stored_coverage_names(root, set(dirs), parent_names.get(key, set()))
            dirs[:] = sorted(set(dirs) - excluded)
            for name in sorted(entries - excluded):
                path = root / name
                info = path.lstat()
                identity = [path.relative_to(directory).as_posix(), info.st_mode, info.st_dev, info.st_ino]
                if name in structural:
                    existing_parents.append(digest_json(identity))
                    continue
                identity.extend([info.st_size, info.st_mtime_ns, info.st_ctime_ns])
                digest.update(canonical_json(identity).encode() + b"\n")
    return "sha256:" + digest.hexdigest(), existing_parents


def _coverage_layout(unit: ValidationUnit, repository_root: Path, paths: tuple[str, ...]) -> tuple[dict[str, tuple[Path, str]], set[Path]]:
    """Resolve dedicated coverage directories and declared outputs without walking their contents."""
    directories = {raw: (_workspace_path(raw, repository_root), status) for raw, status in _coverage_directories(unit).items()}
    if not directories:
        return directories, set()
    destinations = (_unit_output(unit, repository_root, path) for path in paths)
    outputs = {path.parent.resolve() / path.name for path in destinations}
    for directory, _status in directories.values():
        if directory == repository_root or any(directory.is_relative_to(output) for output in outputs):
            msg = f"coverage products require a dedicated output directory without a whole-directory declaration: {directory}"
            raise ValueError(msg)
    return directories, outputs


def _coverage_inventory_records(unit: ValidationUnit, repository_root: Path, paths: tuple[str, ...]) -> list[dict[str, object]]:
    """Observe each coverage parent independently of its products' Git status."""
    directories, outputs = _coverage_layout(unit, repository_root, paths)
    records: list[dict[str, object]] = []
    for raw_directory, (directory, product_status) in sorted(directories.items()):
        status = _git_path_status(repository_root, directory)
        if product_status == "outside-repository":
            _verified_artifact_status(raw_directory, product_status, repository_root, unit.isolation_root)
        elif status == "outside-repository":
            msg = f"ignored coverage product directory is outside the captured repository: {directory}"
            raise ValueError(msg)
        digest, existing_parents = _retained_tree_inventory(directory, outputs)
        records.append(
            {
                "digest": digest,
                "exists": directory.is_dir(),
                "path": raw_directory,
                "snapshot_mode": _RETAINED_WORKSPACE_POLICY,
                "status": status,
                "existing_output_parents": existing_parents,
            }
        )
    return records


def _regular_log_record(path: Path) -> dict[str, object]:
    """Bind file identity to the same open file as its bytes. Touching a log cannot establish a new attempt."""
    with open_regular_file(path, requirement="expected a regular validation log") as stream:
        info = os.fstat(stream.fileno())
        digest = _hash_log(stream)
    return {
        "digest": digest,
        "exists": True,
        "snapshot_mode": "content-sha256-v1",
        "log_instance": digest_json([info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None)]),
    }


def _unit_output(unit: ValidationUnit, root: Path, path: str) -> Path:
    """Use the same anchoring for preflight, snapshots and isolation checks as for grants."""
    return output_path(
        root, path, effect=path in unit.expected_workspace_effects, requires_isolation=unit.requires_isolation, isolation_root=unit.isolation_root
    )


def capture_workspace_snapshot(dispatch: dict[str, Any]) -> dict[str, Any]:
    """Capture canonical digests for one materialized validation workspace policy."""
    raw_unit = dispatch.get("validation_unit")
    if not isinstance(raw_unit, dict):
        msg = "workspace snapshots require a materialized validation dispatch"
        raise TypeError(msg)
    unit = _validation_unit(raw_unit)
    repository_root = Path(_required_text(dispatch, "repository_root")).resolve()
    if unit.requires_isolation:
        _validate_isolated_workspace_paths(dispatch, unit, ())
    approved = {artifact.path: artifact for artifact in unit.allowed_artifacts}
    paths = tuple(dict.fromkeys((*unit.expected_workspace_effects, *approved)))
    records = _coverage_inventory_records(unit, repository_root, paths)
    for raw_path in paths:
        source = _unit_output(unit, repository_root, raw_path)
        status = _git_path_status(repository_root, source.resolve())
        artifact = approved.get(raw_path)
        declared_cache = (
            artifact is not None and artifact.kind == "cache" and artifact.repository_status == status and status in {"ignored", "outside-repository"}
        )
        if artifact and artifact.kind == "coverage-product":
            if status != artifact.repository_status:
                msg = f"coverage product {raw_path} has status {status}, expected {artifact.repository_status}"
                raise ValueError(msg)
            if source.is_symlink() or (source.exists() and not source.is_file()):
                msg = f"coverage product must be a regular file: {raw_path}"
                raise ValueError(msg)
        if artifact and artifact.kind == "log" and source.is_file(follow_symlinks=False):
            records.append({"path": raw_path, "status": status, **_regular_log_record(source)})
            continue
        exists, digest, snapshot_mode = _workspace_content_digest(source, declared_cache=declared_cache, log=artifact is not None and artifact.kind == "log")
        records.append({"digest": digest, "exists": exists, "path": raw_path, "snapshot_mode": snapshot_mode, "status": status})
    return {"node_id": unit.node_id, "records": records, "schema_version": 1, "source_state": list(unit.source_state)}


@dataclass(frozen=True, slots=True)
class _WorkspaceArtifact:
    """A captured artifact whose snapshot mode establishes presence or absence."""

    status: str
    digest: str
    snapshot_mode: str

    @property
    def exists(self) -> bool:
        """An absent artifact has the canonical absent digest and mode."""
        return self.snapshot_mode != "absent-v1"


@dataclass(frozen=True, slots=True)
class _RetainedWorkspaceDirectory:
    """A coverage directory and the output parents observed beneath it."""

    status: str
    digest: str
    exists: bool
    existing_output_parents: frozenset[str]
    snapshot_mode = _RETAINED_WORKSPACE_POLICY


type _WorkspaceSnapshot = dict[str, _WorkspaceArtifact | _RetainedWorkspaceDirectory]


def _workspace_snapshot(dispatch: dict[str, Any], name: str) -> _WorkspaceSnapshot:
    """Parse recorded workspace state by path and reject inconsistent existence and content identities."""
    records = _records(dispatch, name)
    snapshot: _WorkspaceSnapshot = {}
    for ordinal, raw in enumerate(records, start=1):
        path = _required_text(raw, "path")
        digest = _required_text(raw, "digest")
        status = _required_text(raw, "status")
        snapshot_mode = _required_text(raw, "snapshot_mode")
        exists = raw.get("exists", True)
        if not isinstance(exists, bool):
            msg = f"{name} record {ordinal} exists must be a boolean"
            raise TypeError(msg)
        if path in snapshot:
            msg = f"{name} contains duplicate path {path}"
            raise ValueError(msg)
        if status not in {"ignored", "outside-repository", "tracked", "untracked"}:
            msg = f"{name} record {ordinal} has invalid status {status}"
            raise ValueError(msg)
        parse_sha256_digest(digest, f"{name} digest")
        if snapshot_mode == _RETAINED_WORKSPACE_POLICY:
            snapshot[path] = _RetainedWorkspaceDirectory(status, digest, exists, frozenset(_text_list(raw, "existing_output_parents")))
            continue
        if snapshot_mode not in VALIDATION_ARTIFACT_DIGEST_MODES | {"absent-v1"}:
            msg = f"{name} record {ordinal} has invalid snapshot mode {snapshot_mode}"
            raise ValueError(msg)
        if exists == (snapshot_mode == "absent-v1") or (not exists and digest != digest_bytes(b"absent")):
            msg = f"{name} record {ordinal} has inconsistent existence and snapshot identity"
            raise ValueError(msg)
        snapshot[path] = _WorkspaceArtifact(status, digest, snapshot_mode)
    return snapshot


def _path_allowed(path: str, allowed: tuple[str, ...]) -> bool:
    """Check whether a workspace path equals or descends from an approved path."""
    return any(path == candidate or path.startswith(candidate.rstrip("/") + "/") for candidate in allowed)


def _validate_isolated_workspace_paths(dispatch: dict[str, Any], unit: ValidationUnit, changed: tuple[str, ...]) -> None:
    """Require isolated working directories and observed changes to respect the dispatched isolation root."""
    repository_root = Path(_required_text(dispatch, "repository_root")).resolve()
    inside = tuple(directory for directory in unit.working_directories if Path(directory).resolve(strict=False).is_relative_to(repository_root))
    if inside:
        msg = "source-mutating validation requires working directories outside the captured repository: " + ", ".join(inside)
        raise ValueError(msg)
    isolation_root = Path(unit.isolation_root or "").resolve(strict=False)
    if isolation_root.is_relative_to(repository_root) or repository_root.is_relative_to(isolation_root):
        msg = f"isolated validation root overlaps the captured repository: {isolation_root}"
        raise ValueError(msg)
    outside_root = tuple(directory for directory in unit.working_directories if not Path(directory).resolve(strict=False).is_relative_to(isolation_root))
    if outside_root:
        msg = "isolated validation working directories must be under the dispatched isolation root: " + ", ".join(outside_root)
        raise ValueError(msg)
    # Artifacts have an explicit repository status. Other changes must stay isolated.
    artifacts = {item.path: repository_root if item.repository_status == "ignored" else isolation_root for item in unit.allowed_artifacts}
    outside_artifacts = tuple(path for path, root in artifacts.items() if not _unit_output(unit, repository_root, path).resolve().is_relative_to(root))
    if outside_artifacts:
        msg = "isolated validation artifacts must be under the dispatched isolation root or be declared ignored artifacts: " + ", ".join(outside_artifacts)
        raise ValueError(msg)
    outside_changes = tuple(
        path for path in changed if path not in artifacts and not _unit_output(unit, repository_root, path).resolve().is_relative_to(isolation_root)
    )
    if outside_changes:
        msg = "isolated validation changed workspace paths must be under the dispatched isolation root: " + ", ".join(outside_changes)
        raise ValueError(msg)


def _workspace_identity_digest(snapshot: _WorkspaceSnapshot) -> str:
    """Bind the parsed records, including implicit presence and retained coverage directories."""
    return digest_json(
        {
            path: (
                item.status,
                item.digest,
                item.snapshot_mode,
                item.exists,
                sorted(item.existing_output_parents) if isinstance(item, _RetainedWorkspaceDirectory) else None,
            )
            for path, item in snapshot.items()
        }
    )


def _verify_retry_start(dispatch: dict[str, Any], records: list[dict[str, Any]]) -> None:
    """Require the observed starting workspace to match the reserved probe retry."""
    expected = dispatch.get("execution_recovery", {}).get("reserved_workspace_digest")
    if expected is not None and digest_json(records) != expected:
        msg = "tool probe retry must start in the original post-execution workspace"
        raise ValueError(msg)


def _validation_workspace_audit(dispatch: dict[str, Any], unit: ValidationUnit) -> dict[str, object]:
    """Compare workspace snapshots against allowed artifacts, declared effects, and isolation constraints."""
    required = unit.needs_workspace_snapshots
    if not required and "workspace_before" not in dispatch and "workspace_after" not in dispatch:
        return {"observed": False, "unexpected_paths": []}
    if "workspace_before" not in dispatch or "workspace_after" not in dispatch:
        msg = "validation with declared workspace effects requires trusted workspace_before and workspace_after snapshots"
        raise ValueError(msg)
    _verify_retry_start(dispatch, dispatch["workspace_before"])
    before = _workspace_snapshot(dispatch, "workspace_before")
    after = _workspace_snapshot(dispatch, "workspace_after")
    inventories = _coverage_directories(unit)
    for directory in inventories:
        previous, current = before.get(directory), after.get(directory)
        if not isinstance(previous, _RetainedWorkspaceDirectory) or not isinstance(current, _RetainedWorkspaceDirectory):
            msg = f"workspace snapshot lacks the retained coverage inventory: {directory}"
            raise ValueError(msg)  # noqa: TRY004 - a missing inventory makes the snapshot invalid.
        removed_parents = previous.existing_output_parents - current.existing_output_parents
        newly_ignored = not previous.exists and current.exists and (previous.status, current.status) == ("untracked", "ignored")
        if previous.digest != current.digest or removed_parents or (previous.status != current.status and not newly_ignored):
            msg = f"validation produced unexpected workspace changes under {directory}"
            raise ValueError(msg)
    changed = tuple(sorted(changed_identity_keys(before, after) - inventories.keys()))
    allowed = (*unit.expected_workspace_effects, *(artifact.path for artifact in unit.allowed_artifacts))
    unexpected = tuple(path for path in changed if not _path_allowed(path, allowed))
    latest = before | after
    unsafe = tuple(path for path in changed if latest[path].status not in {"ignored", "outside-repository"})
    if unexpected:
        msg = "validation produced unexpected workspace paths: " + ", ".join(unexpected)
        raise ValueError(msg)
    if unsafe:
        msg = "validation changed tracked or nonignored repository paths: " + ", ".join(unsafe)
        raise ValueError(msg)
    if unit.requires_isolation:
        _validate_isolated_workspace_paths(dispatch, unit, changed)
    return {
        "before_records_digest": _workspace_identity_digest(before),
        "after_records_digest": _workspace_identity_digest(after),
        "changed_paths": list(changed),
        "observed": True,
        "snapshot_modes": {path: observation.snapshot_mode for path, observation in sorted(latest.items())},
        "unexpected_paths": [],
    }


@dataclass(frozen=True, slots=True)
class _TimedValidationBoundary:
    """Original, dispatch-bound evidence recovered before the worker could be journaled."""

    captures: dict[str, dict[str, Any]]
    workspaces: dict[str, dict[str, Any]]
    timing: dict[str, Any]


def _verify_validation_observations(fingerprints: FingerprintEvidence, status: str, boundary: _TimedValidationBoundary | None) -> None:
    """Ordinary compilation requires current observations. Recovery verifies both endpoints separately."""
    if boundary is not None and fingerprints.before != fingerprints.after:
        staging = ExternalMetadataTransition(source_snapshot(boundary.captures["before"]), source_snapshot(boundary.captures["after"]))
        staging.verify()
        if (
            status not in {"passed", "failed", "blocked"}
            or not fingerprints.metadata_transitions
            or staging != fingerprints.metadata_transitions[-1]
            or (fingerprints.before, fingerprints.after) != (staging.before.source_state, staging.after.source_state)
        ):
            msg = "validation staging observations differ from the verified transition"
            raise ValueError(msg)
    elif fingerprints.metadata_transitions and (
        fingerprints.before != fingerprints.after or fingerprints.after != fingerprints.metadata_transitions[-1].after.source_state or status == "reused"
    ):
        msg = "validation must execute entirely on the current external metadata state"
        raise ValueError(msg)


def _audit_ordinary_execution(dispatch: dict[str, Any], payload: dict[str, Any], audit: dict[str, object], workspace_digests: dict[str, str] | None) -> None:
    """Keep blocked evidence without inferring that an unobserved launch never started."""
    blocked = payload["status"] == "blocked"
    if workspace_digests is not None:
        audit["observation_digests"] = workspace_digests
    unit = dispatch["validation_unit"]
    doi = unit.get("doi_plan") is not None
    attempts = 1 if doi else len(unit["commands"])
    if not attempts:
        return
    try:
        if blocked and all(row.get("exit_code") is None for row in payload["executions"]):
            prerequisite = dispatch.get("timing_prerequisite")
            if not prerequisite or not timing_requires_verification(Path(prerequisite["manifest_path"]), unit["node_id"], attempts):
                return
        manifest, receipts, started = verify_timing_receipts(dispatch, payload["executions"], blocked=blocked)
    except (KeyError, OSError) as error:
        msg = ("DOI " if doi else "") + "validation requires its timing manifest and receipt"
        raise ValueError(msg) from error
    if blocked:
        audit["blocked_timing"] = {"manifest": manifest, "receipts": receipts, "launch_blocked": bool(receipts) and not started}
    elif doi:
        audit["doi_receipt"] = receipts[0]["jsonl"]
    else:
        audit["timing"] = {"manifest": manifest, "receipts": receipts}


def compile_validation(  # noqa: C901, PLR0915
    document: dict[str, Any],
    *,
    boundary: _TimedValidationBoundary | None = None,
    archived_workspace: dict[str, Any] | None = None,
    workspace_digests: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Compile one exact validation execution payload into verified evidence."""
    dispatch = document.get("dispatch")
    payload = document.get("payload")
    if not isinstance(dispatch, dict) or not isinstance(payload, dict):
        msg = "compile-validation input requires dispatch and payload objects"
        raise TypeError(msg)
    raw_unit = dispatch.get("validation_unit")
    if not isinstance(raw_unit, dict):
        msg = "compile-validation dispatch requires validation_unit"
        raise TypeError(msg)
    unit = _validation_unit(raw_unit)
    try:
        parsed_payload = ValidationPayload.from_raw(payload)
        bind_validation_payload(parsed_payload, unit)
    except (ValueError, TypeError) as error:
        msg = "compiled validation artifact failed verification: " + str(error)
        raise ValueError(msg) from error
    status = parsed_payload.status.value
    skill_path = Path(_required_text(dispatch, "skill_path")).resolve()
    reference_paths = tuple(Path(path).resolve() for path in _text_list(dispatch, "reference_paths"))
    if not skill_path.is_file() or any(not path.is_file() for path in reference_paths):
        msg = "validation skill and reference paths must exist"
        raise ValueError(msg)
    execution_location = _required_text(dispatch, "execution_location")
    worker_created = dispatch.get("worker_created")
    fresh_context = dispatch.get("fresh_context")
    if not isinstance(worker_created, bool) or not isinstance(fresh_context, bool):
        msg = "worker_created and fresh_context must be booleans"
        raise TypeError(msg)
    if execution_location == "worker" and fresh_context is not True:
        msg = "every compact validator worker requires fresh_context=true"
        raise ValueError(msg)
    expected = unit.source_state
    fingerprints = _dispatch_fingerprints({**dispatch, "source_state": list(expected)})
    verify_native_results(payload, native_target(fingerprints.metadata_transitions, unit.node_id))
    _verify_validation_observations(fingerprints, status, boundary)
    retained = asdict(boundary) if boundary is not None else None
    boundary_digest = digest_json(retained) if retained is not None else None
    expectation = validation_evidence_expectation(
        unit,
        skill_path=str(skill_path),
        skill_digest=_file_identity_digest(str(skill_path)),
        reference_digests=tuple((str(path), _file_identity_digest(str(path))) for path in reference_paths),
        execution_profile=_required_text(dispatch, "execution_profile"),
        execution_location=execution_location,
    )
    evidence = ValidationEvidence(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        evidence_id=_required_text(dispatch, "evidence_id"),
        node_id=unit.node_id,
        requirement_ids=unit.requirement_ids,
        skill_digest=expectation.skill_digest,
        reference_digests=expectation.reference_digests,
        fingerprints=fingerprints,
        execution_profile=expectation.execution_profile,
        execution_location=execution_location,
        worker_created=worker_created,
        fresh_context=fresh_context,
        status=status,
        command_identity_digest=expectation.command_identity_digest,
        environment_digest=expectation.environment_digest,
        raw_result_artifact_id=_required_text(dispatch, "artifact_id"),
        raw_result_digest="pending",
    )
    limitations = parsed_payload.limitations
    capture = dispatch.get("source_capture")
    binding = (
        load_contract_binding(source_snapshot(capture), unit.commands, unit.working_directories)
        if unit.doi_plan is None and isinstance(capture, dict) and "repository_state_format" in capture
        else None
    )
    if boundary is None:
        _verify_ordinary_selection(dispatch, payload, archived_workspace, binding)
    workspace_audit = _validation_workspace_audit(dispatch, unit)
    if boundary is None:
        _audit_ordinary_execution(dispatch, payload, workspace_audit, workspace_digests)
    elif unit.doi_plan is not None and status != "blocked":
        workspace_audit["doi_receipt"] = boundary.timing["receipts"][0]["jsonl"]
    workspace_after = _workspace_snapshot(dispatch, "workspace_after") if workspace_audit["observed"] else {}
    artifacts_body, artifacts = _validation_artifacts_body(
        unit, workspace_after, passed=parsed_payload.status is ValidationStatus.PASSED, claims=parsed_payload.artifacts
    )
    payload = {
        **payload,
        "artifacts": [
            {
                "artifact_digest": artifact.artifact_digest,
                "artifact_digest_mode": artifact.artifact_digest_mode,
                "artifact_id": artifact.artifact_id,
                "kind": artifact.kind,
                "path": artifact.path,
                "repository_status": artifact.repository_status,
            }
            for artifact in artifacts
        ],
    }
    environment_identity = _validation_environment_identity(unit)
    executions_body, execution_results = _validation_executions_body(parsed_payload, evidence, environment_identity, artifacts)
    requirement_dispositions = (status,) * len(unit.requirement_ids)
    requirement_counts = {item: requirement_dispositions.count(item) for item in ("passed", "failed", "blocked", "reused")}
    execution_counts = {item: execution_results.count(item) for item in ("passed", "failed", "blocked", "not-run")}
    overall = status.upper()
    canonical_payload = canonical_json(payload)
    machine_payload = {
        "after_repository_state_fingerprint": fingerprints.after[2],
        "after_scope_fingerprint": fingerprints.after[0],
        "after_worktree_fingerprint": fingerprints.after[1],
        "artifact_id": evidence.raw_result_artifact_id,
        "before_repository_state_fingerprint": fingerprints.before[2],
        "before_scope_fingerprint": fingerprints.before[0],
        "before_worktree_fingerprint": fingerprints.before[1],
        "command_identity_digest": expectation.command_identity_digest,
        "environment_digest": expectation.environment_digest,
        "evidence_id": evidence.evidence_id,
        "git_mutated": False,
        "mode": "validation",
        "node_id": evidence.node_id,
        "repository_state_fingerprint": expected[2],
        "requirement_ids": list(unit.requirement_ids),
        "result_type": "validation-result",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "scope_fingerprint": expected[0],
        "skill_id": "review-validator",
        "source_mutated": False,
        "status": status,
        "validation_status": status,
        "worktree_fingerprint": expected[1],
    }
    header = "\n".join(
        (
            f"- Node ID: {evidence.node_id}",
            "- Skill: review-validator",
            "- Invocation: graph-dispatched",
            f"- Evidence schema version: {EVIDENCE_SCHEMA_VERSION}",
            f"- Execution profile: {evidence.execution_profile}",
            f"- Execution location: {evidence.execution_location}",
            f"- Status: {status}",
            f"- Scope fingerprint: {expected[0]}",
            f"- Worktree fingerprint: {expected[1]}",
            f"- Repository state fingerprint: {expected[2]}",
        )
    )
    section_bodies = {
        "## Outcome Summary": "\n".join(
            (
                f"- Overall: {overall}",
                "- Requirements: " + "; ".join(f"{item} {requirement_counts[item]}" for item in ("passed", "failed", "blocked", "reused")),
                "- Executions: " + "; ".join(f"{item} {execution_counts[item]}" for item in ("passed", "failed", "blocked", "not-run")),
                "- Review findings: not evaluated (validation-only)",
                "- Review severities: P0 not evaluated; P1 not evaluated; P2 not evaluated; P3 not evaluated",
            )
        ),
        "## Skill Loading": "\n".join(f"- {label}: {value}" for label, value in _skill_loading_fields(expectation)),
        "## Validation Plan": _validation_plan_expected_body(expectation),
        "## State Verification": _validation_state_verification(dispatch, evidence),
        "## Requirements": _validation_requirements_expected_body(expectation, evidence),
        "## Executions": executions_body,
        "## Reused Evidence": "none",
        "## Artifacts": artifacts_body,
        "## Source And Git State": "- Source-controlled files changed: none\n- Git state mutated: no",
        "## Validation Ledger Export": "\n".join(f"- {label}: {value}" for label, value in _validation_ledger_expected_fields(expectation, evidence)),
        "## Limitations": "\n".join(
            (
                f"- Worker payload digest: {digest_bytes(canonical_payload.encode())}",
                f"- Canonical worker payload: {canonical_payload}",
                *((f"- Timed validation boundary: {boundary_digest}",) if boundary_digest is not None else ()),
                f"- Validation workspace audit: {digest_json(workspace_audit)}",
                *((f"- Archived validation workspace: {digest_json(archived_workspace)}",) if archived_workspace is not None else ()),
                *(limitations or ("none",)),
            )
        ),
    }
    body = "\n\n".join(f"{section}\n\n{section_bodies[section]}" for section in _VALIDATION_RESULT_SECTIONS[:-1])
    content = (
        f"# Validation Result\n\n{header}\n\n{body}\n\n## Machine Evidence\n\n"
        f"{NATIVE_EVIDENCE_BLOCK_OPEN}{canonical_json(machine_payload)}{NATIVE_EVIDENCE_BLOCK_CLOSE}\n"
    ).encode()
    evidence = replace(evidence, raw_result_digest=digest_bytes(content))
    envelope_assessment = assess_validation_evidence(expectation, evidence)
    native_blockers = _validation_native_result_blockers(content, expectation, evidence)
    blockers = (*envelope_assessment.blockers, *native_blockers)
    if blockers:
        msg = "compiled validation artifact failed verification: " + "; ".join(blockers)
        raise ValueError(msg)
    normalized = _validation_normalized_record(payload, evidence, capture, binding=unit.doi_plan or binding, audit=workspace_audit)
    if boundary_digest is not None:
        normalized["validation_boundary_digest"] = boundary_digest
    ValidationRecord.from_raw(normalized)
    return content, {
        "expectation": asdict(expectation),
        "evidence": asdict(evidence),
        "payload_digest": digest_bytes(canonical_payload.encode()),
        "artifact_digest": evidence.raw_result_digest,
        "normalized_record": normalized,
        **({"validation_boundary": retained} if retained is not None else {}),
        **({"archived_workspace": archived_workspace} if archived_workspace is not None else {}),
        **(
            {"source_capture": dispatch["source_capture"]}
            if any(key in normalized for key in ("source_inputs", "captured_software_inputs", "captured_doi_inputs"))
            else {}
        ),
        "workspace_audit": workspace_audit,
    }


def _worker_node(raw: dict[str, Any]) -> WorkerNode:
    """Restore a worker's assignment, dependencies, and skill and reference digests from its saved plan."""
    return WorkerNode(
        node_id=_required_text(raw, "node_id"),
        skill_id=_required_text(raw, "skill_id"),
        skill_path=_required_text(raw, "skill_path"),
        mode=_required_text(raw, "mode"),
        priority=_required_text(raw, "priority"),
        required=_required_bool(raw, "required"),
        requirement_ids=_string_tuple(raw, "requirement_ids"),
        coverage=_string_tuple(raw, "coverage"),
        predecessors=_string_tuple(raw, "predecessors"),
        synthesis_dependency=raw.get("synthesis_dependency"),
        router_ids=_string_tuple(raw, "router_ids"),
        rule_ids=_string_tuple(raw, "rule_ids"),
        selection_reasons=_string_tuple(raw, "selection_reasons"),
        owners=_string_tuple(raw, "owners"),
        instruction_paths=_string_tuple(raw, "instruction_paths"),
        static_references=_string_tuple(raw, "static_references"),
        change_target=raw.get("change_target"),
        skill_digest=_required_text(raw, "skill_digest"),
        reference_digests=_string_pairs(raw, "reference_digests"),
    )


def _routing_decision(raw: dict[str, Any]) -> RoutingDecision:
    """Restore a catalog decision and require a reason and nonblank supporting evidence."""
    disposition = _required_text(raw, "disposition")
    if disposition not in ROUTING_DISPOSITIONS:
        msg = f"saved routing decision has unknown disposition {disposition}"
        raise ValueError(msg)
    return RoutingDecision(
        catalog_id=_required_text(raw, "catalog_id"),
        requirement_id=_required_text(raw, "requirement_id"),
        router_id=_required_text(raw, "router_id"),
        rule_id=_required_text(raw, "rule_id"),
        skill_id=_required_text(raw, "skill_id"),
        skill_path=_required_text(raw, "skill_path"),
        disposition=disposition,
        reason=_required_text(raw, "reason"),
        applicability_evidence=required_routing_texts(raw, "applicability_evidence"),
        review_surface=_string_tuple(raw, "review_surface"),
        instruction_paths=_string_tuple(raw, "instruction_paths"),
        static_references=_string_tuple(raw, "static_references"),
        validation_requirement_ids=_string_tuple(raw, "validation_requirement_ids"),
        synthesis_dependency=raw.get("synthesis_dependency"),
        priority=raw.get("priority"),
        owners=_string_tuple(raw, "owners"),
        evidence_id=raw.get("evidence_id"),
    )


def _reused_review_identity(raw: dict[str, Any]) -> ReusedReviewEvidencePlan:
    """Restore the source, skill, and coverage identity of a review carried forward as evidence."""
    return ReusedReviewEvidencePlan(
        requirement_id=_required_text(raw, "requirement_id"),
        evidence_id=_required_text(raw, "evidence_id"),
        skill_id=_required_text(raw, "skill_id"),
        skill_path=_required_text(raw, "skill_path"),
        mode=_required_text(raw, "mode"),
        static_references=_string_tuple(raw, "static_references"),
        skill_digest=_required_text(raw, "skill_digest"),
        reference_digests=_string_pairs(raw, "reference_digests"),
        change_target=raw.get("change_target"),
        planned_paths=_string_tuple(raw, "planned_paths"),
        planned_path_line_bounds=_path_line_bounds(raw, "planned_path_line_bounds"),
    )


def _require_execution_remedy(request: dict[str, Any], previous_features: tuple[str, ...]) -> None:
    """Compare effective executor modes, including an implicit default, before saving or restoring a retry."""
    declared = _required_text(request, "permission_change").strip().casefold() != "none"
    previous = executor_permissions(previous_features)
    changed = request.get("executor_permissions", previous) != previous
    if changed and not declared:
        msg = "changed executor permissions require an explicit permission remedy"
        raise ValueError(msg)
    # A proven prelaunch denial may instead be remedied by changing the environment.
    executed_denial = request["checks_started"] and request["failure_kind"] == "executor-permission"
    if not changed and (declared or executed_denial):
        msg = "permission recovery requires an explicit permission remedy and changed executor identity (different executor_permissions)"
        raise ValueError(msg)


def _validate_recovery_executors(plan: GraphPlan) -> None:
    """Do not let a restored unit drop the permission change while retaining the recovery record."""
    required = {
        (item["node_id"], tuple(item["source_state"])): item["executor_permissions"] for item in plan.validation_recoveries if "executor_permissions" in item
    }
    for unit in plan.coalesced_validation_units:
        mode = required.get((unit.node_id, unit.source_state))
        if mode is not None and executor_permissions(unit.features) != mode:
            msg = f"{unit.node_id} must use the recorded executor permissions for recovery: {mode}"
            raise ValueError(msg)


def _validation_recovery_record(raw: dict[str, Any]) -> ValidationRecovery:
    """Restore a recovery under its original request contract and bind the prior attempt and its saved evidence."""
    if raw.get("failure_kind") == RELOCATION:
        return _relocation_record(raw)
    started = _required_bool(raw, "checks_started")
    operation = "recover-validation-execution" if started else "recover-validation-launch"
    history_keys = {"attempt_id", "preserved_files", "previous_environment", "previous_plan_digest", "previous_journal_head", "previous_features"}
    if started:
        history_keys.add("previous_evidence_id")
        _required_text(raw, "previous_evidence_id")
    request = {key: value for key, value in raw.items() if key not in history_keys}
    require_schema_definition(
        request, _RUNTIME_OPERATION_INPUT_SCHEMA, operation, omit_context=frozenset({"artifact_store", "plan", "external_metadata_transitions"})
    )
    _required_text(raw, "previous_environment")
    for field in ("previous_plan_digest", "previous_journal_head"):
        parse_sha256_digest(raw.get(field), field)
    if ("previous_features" in raw) != ("executor_permissions" in raw):
        msg = "recovery must retain the previous features for an executor permission change"
        raise ValueError(msg)
    previous_features = _string_tuple(raw, "previous_features")
    _require_execution_remedy(request, previous_features)
    identity = digest_json({key: value for key, value in raw.items() if key not in {"attempt_id", "preserved_files"}})[7:23]
    if _required_text(raw, "attempt_id") != f"validation-recovery:{identity}":
        msg = "validation recovery attempt_id does not match its recorded request"
        raise ValueError(msg)
    references = [ControlReference.from_document(item) for item in _records(raw, "preserved_files")]
    required_files = {"lifecycle.json", "execution.jsonl", "dispatches.json"}
    if started:
        required_files.update(
            {
                "failure.log" if "log_path" in raw["failure_evidence"] else "failure.jsonl",
                "before-capture.json",
                "after-capture.json",
                "before-workspace.json",
                "after-workspace.json",
            }
        )
    names = Counter(Path(reference.path).name for reference in references)
    if any(names[name] != 1 for name in required_files):
        msg = "validation recovery requires its retained lifecycle, journal, dispatches, and applicable execution evidence"
        raise ValueError(msg)
    # The published variant schema and the digest-bound history fields above establish this wire shape.
    return cast("ValidationRecovery", parse_json_object(canonical_json(raw)))


def _audit_replacement_record(raw: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Decode a complete history record without retaining caller-owned containers."""
    evidence_field = "originating_evidence_id" if partial else "invalidated_evidence_id"
    required = {
        "node_id",
        "skill_id",
        "requirement_ids",
        "reason",
        "source_state",
        "previous_plan_digest",
        "previous_journal_head",
        evidence_field,
        "replacement_node_ids",
        "preserved_files",
        "forbidden_artifacts",
    }
    if missing := required - raw.keys():
        msg = "audit replacement record is missing fields: " + ", ".join(sorted(missing))
        raise ValueError(msg)
    record: dict[str, Any] = {key: _required_text(raw, key) for key in ("node_id", "skill_id", "reason", evidence_field)}
    record["requirement_ids"] = list(_text_list(raw, "requirement_ids", required=True))
    record["source_state"] = list(_state(raw, "source_state"))
    record["previous_plan_digest"] = parse_sha256_digest(raw["previous_plan_digest"], "previous_plan_digest")
    record["previous_journal_head"] = (
        None if raw["previous_journal_head"] is None else parse_sha256_digest(raw["previous_journal_head"], "previous_journal_head")
    )
    mapping = raw["replacement_node_ids"]
    if not isinstance(mapping, dict) or not mapping or any(not isinstance(key, str) or not key.strip() for key in mapping):
        msg = "replacement_node_ids must be a non-empty node mapping"
        raise ValueError(msg)
    record["replacement_node_ids"] = {key: _required_text(mapping, key) for key in mapping}
    if record["node_id"] not in mapping or len(set(mapping.values())) != len(mapping) or set(mapping) & set(mapping.values()):
        msg = "replacement_node_ids must map the invalidated node to distinct fresh identities"
        raise ValueError(msg)
    preserved = _records(raw, "preserved_files")
    if not preserved:
        msg = "preserved_files must retain non-empty digest-bound audit history"
        raise ValueError(msg)
    record["preserved_files"] = [
        {"path": _required_text(item, "path"), "digest": parse_sha256_digest(item.get("digest"), "preserved_files digest")} for item in preserved
    ]
    record["forbidden_artifacts"] = list(_text_list(raw, "forbidden_artifacts", required=True))
    if not {item["path"] for item in record["preserved_files"]}.issubset(record["forbidden_artifacts"]):
        msg = "forbidden_artifacts must include all preserved audit history"
        raise ValueError(msg)
    return record


def _audit_ownership(plan: GraphPlan) -> dict[str, tuple[str, ...]]:
    """Map selected and exactly reused audit leaves to their routed paths."""
    requirements = {requirement for node in plan.actual_worker_nodes if node.mode == "audit" for requirement in node.requirement_ids}
    requirements.update(item.requirement_id for item in plan.reused_review_identities if item.mode == "audit")
    return {item.catalog_id: item.review_surface for item in plan.routing_decisions if item.requirement_id in requirements}


def _restored_audit_deltas(raw: dict[str, Any], workers: tuple[WorkerNode, ...]) -> tuple[dict[str, Any], ...]:
    """Restore one detached inline coverage proof per affected audit worker."""
    available = {node.node_id for node in workers if node.mode == "audit"}
    contexts = []
    for context in _records(raw, "audit_delta_reviews"):
        _check_coverage_proof(context)
        node_id = context["node_id"]
        if node_id not in available:
            msg = f"audit_delta_reviews must bind each proof to a distinct planned audit node: {node_id}"
            raise ValueError(msg)
        available.remove(node_id)
        contexts.append(deepcopy(context))
    return tuple(contexts)


def _graph_plan(raw: dict[str, Any]) -> GraphPlan:
    """Rebuild the typed plan and check its validation barriers and requirement bindings before returning it."""
    if missing := {field.name for field in fields(GraphPlan)} - raw.keys():
        msg = "saved review plan is missing current fields; restart the review: " + ", ".join(sorted(missing))
        raise ValueError(msg)
    worker_nodes = tuple(_worker_node(node) for node in _records(raw, "actual_worker_nodes"))
    validate_worker_dag(worker_nodes)
    epochs = _records(raw, "execution_epochs")
    validation_units = _records(raw, "coalesced_validation_units")
    validation_mappings = _records(raw, "validation_evidence_mapping")
    routing_decisions = _records(raw, "routing_decisions")
    reuse_identities = _records(raw, "reused_review_identities")
    plan = GraphPlan(
        capture_request=raw["capture_request"],
        execution_profile=ExecutionProfile.parse(raw.get("execution_profile")),
        worker_budget=_required_int(raw, "worker_budget"),
        recovery_finalization_reserve=_required_int(raw, "recovery_finalization_reserve"),
        selected_review_requirements=_string_tuple(raw, "selected_review_requirements"),
        complete_node_count=_required_int(raw, "complete_node_count"),
        actual_worker_nodes=worker_nodes,
        execution_epochs=tuple(
            ExecutionEpoch(
                ordinal=_required_int(epoch, "ordinal"),
                node_ids=_string_tuple(epoch, "node_ids"),
                worker_budget=_required_int(epoch, "worker_budget"),
                recovery_finalization_reserve=_required_int(epoch, "recovery_finalization_reserve"),
                requires_fresh_root=_required_bool(epoch, "requires_fresh_root"),
            )
            for epoch in epochs
        ),
        current_epoch_node_ids=_string_tuple(raw, "current_epoch_node_ids"),
        requires_continuation=_required_bool(raw, "requires_continuation"),
        coalesced_validation_units=tuple(_validation_unit(unit) for unit in validation_units),
        selected_validation_units=_string_tuple(raw, "selected_validation_units"),
        synthesis_nodes=_string_tuple(raw, "synthesis_nodes"),
        requirement_to_node=_string_pairs(raw, "requirement_to_node"),
        validation_evidence_mapping=tuple(
            ValidationEvidenceMapping(
                requirement_id=_required_text(mapping, "requirement_id"),
                validation_unit_id=_required_text(mapping, "validation_unit_id"),
                evidence_id=mapping.get("evidence_id"),
            )
            for mapping in validation_mappings
        ),
        captured_path_line_bounds=_path_line_bounds(raw, "captured_path_line_bounds"),
        captured_python_example_paths=_string_tuple(raw, "captured_python_example_paths") if raw["captured_python_example_paths"] is not None else None,
        routing_catalog_closed=_required_bool(raw, "routing_catalog_closed"),
        consulted_routers=_string_tuple(raw, "consulted_routers"),
        routing_decisions=tuple(_routing_decision(decision) for decision in routing_decisions),
        exact_reused_review_evidence=_string_pairs(raw, "exact_reused_review_evidence"),
        reused_review_identities=tuple(_reused_review_identity(identity) for identity in reuse_identities),
        user_excluded_catalog_ids=_string_tuple(raw, "user_excluded_catalog_ids"),
        routing_completion_blockers=_string_tuple(raw, "routing_completion_blockers"),
        dispatch_allowed=_required_bool(raw, "dispatch_allowed"),
        blockers=_string_tuple(raw, "blockers"),
        audit_reuse_transitions=tuple(
            AuditReuseTransition(
                evidence_id=_required_text(item, "evidence_id"),
                source_state=_state(item, "source_state"),
                target_state=_state(item, "target_state"),
                artifact_digest=_required_text(item, "artifact_digest"),
                artifact_path=_required_text(item, "artifact_path"),
                metadata_path=_required_text(item, "metadata_path"),
                instruction_digests=_string_pairs(item, "instruction_digests"),
                metadata_transitions=tuple(metadata_transition(raw) for raw in _records(item, "metadata_transitions")),
            )
            for item in _records(raw, "audit_reuse_transitions")
        ),
        reuse_source_snapshots=tuple(source_snapshot(item) for item in _records(raw, "reuse_source_snapshots")),
        audit_delta_reviews=_restored_audit_deltas(raw, worker_nodes),
        delivery_history=tuple(ControlReference.from_document(item) for item in _records(raw, "delivery_history")),
        validation_recoveries=tuple(_validation_recovery_record(item) for item in _records(raw, "validation_recoveries")),
        audit_replacements=tuple(_audit_replacement_record(item) for item in _records(raw, "audit_replacements")),
        audit_continuations=tuple(_audit_replacement_record(item, partial=True) for item in _records(raw, "audit_continuations")),
        review_scope_exclusions=scope_exclusions(raw.get("review_scope_exclusions", [])),
        pre_review_validation_nodes=_string_tuple(raw, "pre_review_validation_nodes"),
        software_doi_rechecks=tuple(SoftwareDoiRecheck.parse(item) for item in _records(raw, "software_doi_rechecks")),
        retained_review_paths=_string_tuple(raw, "retained_review_paths"),
        commit_handoffs=tuple(metadata_transition(item) for item in _records(raw, "commit_handoffs")),
        review_lifecycle=lifecycle_from_document(raw.get("review_lifecycle")),
        delivery_profile=raw["delivery_profile"],
        independent_review_after_audits=_required_bool(raw, "independent_review_after_audits"),
        validation_exclusions=tuple(
            ValidationExclusion(
                originating_evidence_id=_required_text(item, "originating_evidence_id"),
                requirement_id=_required_text(item, "requirement_id"),
                requirement_digest=parse_sha256_digest(item.get("requirement_digest"), "requirement_digest"),
                reason=_required_text(item, "reason"),
            )
            for item in _records(raw, "validation_exclusions")
        ),
        validation_requirement_bindings=tuple(_validation_requirement_binding(item) for item in _records(raw, "validation_requirement_bindings")),
    )
    WorkerBudget(plan.worker_budget, plan.recovery_finalization_reserve).require_planning_capacity()
    if plan.complete_node_count != len(worker_nodes):
        msg = "saved plan complete_node_count must equal the number of worker nodes"
        raise ValueError(msg)
    if plan.dispatch_allowed != (not plan.blockers):
        msg = "saved review plan dispatch_allowed must agree with its blockers"
        raise ValueError(msg)
    if raw["captured_path_inventory"] != {}:
        inventory = restore_path_inventory(raw["captured_path_inventory"], _audit_ownership(plan), dispatch_allowed=plan.dispatch_allowed)
        plan = replace(plan, captured_path_inventory=inventory)
    validate_validation_barrier(plan)
    _validate_recovery_executors(plan)
    _validation_binding_map(plan)
    return plan


def _operation_document(document: dict[str, Any], operation: str) -> dict[str, Any]:
    """Accept a bootstrap bundle directly where it owns the operation input."""
    if operation == "schedule-ready" and "lifecycle_input" in document:
        lifecycle = document["lifecycle_input"]
        materialization = document.get("materialization_input")
        if not isinstance(lifecycle, dict) or not isinstance(materialization, dict):
            msg = "bootstrap scheduling requires lifecycle_input and materialization_input objects"
            raise ValueError(msg)
        return {**lifecycle, "artifact_store": _required_text(materialization, "artifact_store")}
    field = {"materialize-dispatches": "materialization_input", "routing-projection": "planning_input", "preflight-validation": "preflight_input"}.get(
        operation
    )
    if field is None and operation in {
        "compile-node",
        "finalize-proof",
        "report-delivery",
        "recheck-doi-transport",
        "journal-append",
        "next-ready",
        "snapshot-workspace",
    }:
        field = "lifecycle_input"
    if field is None or field not in document:
        return document
    nested = document.get(field)
    if not isinstance(nested, dict):
        msg = f"bootstrap bundle {field} must be an object"
        raise TypeError(msg)
    return dict(nested)


def _canonical_worker_payload(content: bytes, *, expectation: ReviewEvidenceExpectation | None = None) -> dict[str, Any]:
    """Resolve the payload using the dispatch's optional canonical reference."""
    return canonical_worker_payload(content, bound_payload=expectation.canonical_worker_payload if expectation else None)


def _verify_independent_payload_binding(
    content: bytes, payload: dict[str, Any], metadata: dict[str, Any], expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence
) -> None:
    """Bind the canonical structured judgments to every rendered native section."""
    native = render_independent_payload(
        payload,
        {
            "planned_paths": list(expectation.planned_paths),
            "change_target": expectation.change_target,
            "source_state": list(expectation.source_state),
            "before_state": list(evidence.fingerprints.before),
            "after_state": list(evidence.fingerprints.after),
            "adversarial_checks": list(_independent_adversarial_checks(expectation.planned_paths)),
        },
        section_limit=MAX_NATIVE_SECTION_BYTES if expectation.canonical_worker_payload is not None else None,
    )
    if digest_bytes(native) != metadata.get("native_input_digest") or payload["status"] != evidence.status:
        msg = "independent rendered payload differs from its bound native input"
        raise ValueError(msg)
    expected = _independent_input_sections(native)
    if expectation.audit_input_identity is not None:
        expected["## Scope Inspected"] = independent_scope_body(
            expected["## Scope Inspected"], expectation.audit_input_identity, section_limit=MAX_NATIVE_SECTION_BYTES
        )
    findings = _independent_findings(expected["## Findings"], evidence.node_id, evidence.status)
    # Replay the compiler's destination set even when the active catalog has changed.
    handoffs = _independent_handoffs(expected["## Routing Handoffs"], evidence.node_id, metadata)
    expected["## Findings"] = _independent_findings_body(findings, evidence.status)
    expected["## Routing Handoffs"] = _handoffs_body(handoffs)
    sections, blockers = NativeHeadings(content.decode()).section_bodies((*_INDEPENDENT_NATIVE_SECTIONS, "## Review Graph Envelope", "## Machine Evidence"))
    if blockers or sections is None or any(sections[key] != value for key, value in expected.items()):
        msg = "independent native evidence differs from its canonical payload"
        raise ValueError(msg)
    limitations = _native_field_values(sections["## Review Graph Envelope"], "Limitations")
    if limitations != ("; ".join(payload["limitations"]) or "none",):
        msg = "independent limitations differ from its canonical payload"
        raise ValueError(msg)


type EvidenceRecord = dict[str, Any] | VerifiedValidationRecord


@dataclass(frozen=True, slots=True)
class LoadedReviewSource:
    """One verified review artifact, with the matching dispatch and optional historical report."""

    expectation: ReviewEvidenceExpectation
    evidence: ReviewEvidence
    artifact_bytes: bytes
    report_json: str | None

    def to_document(self) -> dict[str, Any] | None:
        """Export an independent copy of the normalized report when the artifact has one."""
        return self.normalized_document() if self.report_json is not None else None

    def normalized_document(self) -> dict[str, Any]:
        """Export the normalized metadata required by journal and synthesis replay."""
        if self.report_json is None:
            msg = "review evidence requires compiler-derived normalized metadata"
            raise ValueError(msg)
        return parse_json_object(self.report_json)


type LoadedEvidenceSource = LoadedReviewSource | VerifiedValidationRecord


def _loaded_record(source: LoadedEvidenceSource) -> EvidenceRecord | None:
    """Keep validation evidence typed for policy and export passive review report fields."""
    return source.to_document() if isinstance(source, LoadedReviewSource) else source


def _record_document(record: EvidenceRecord) -> dict[str, Any]:
    """Export passive report fields; validation policy consumes the typed record."""
    return record.to_document() if isinstance(record, VerifiedValidationRecord) else record


_EVIDENCE_LOAD_STACK: ContextVar[tuple[str, ...]] = ContextVar("review_graph_evidence_load_stack", default=())


def _load_evidence_source(raw: dict[str, Any], *, require_normalized: bool = False) -> LoadedEvidenceSource:
    """Replay acyclic inheritance without treating historical reports as fresh reads."""
    path = str(Path(_required_text(raw, "metadata_path")).resolve())
    stack = _EVIDENCE_LOAD_STACK.get()
    if path in stack:
        msg = f"cyclic audit evidence inheritance: {path}"
        raise ValueError(msg)
    token = _EVIDENCE_LOAD_STACK.set((*stack, path))
    try:
        return _load_evidence_source_once(raw, require_normalized=require_normalized)
    finally:
        _EVIDENCE_LOAD_STACK.reset(token)


def _plan_evidence(source: dict[str, Any], plan: GraphPlan | None, *, require_normalized: bool = True) -> LoadedEvidenceSource:
    """Explicit evidence paths must respect the same recovery decision as journal discovery."""
    loaded = _load_evidence_source(source, require_normalized=require_normalized)
    if isinstance(loaded, VerifiedValidationRecord) and loaded.retained is not None:
        _require_preserved_validation(plan, loaded.to_document())
    return loaded


def _retained_execution(raw: object) -> RetainedExecution:
    """Parse the retained policy inputs only after verifying the boundary digest."""
    boundary = object_fields(raw, "validation boundary", required={"timing", "workspaces", "captures"})
    timing = object_fields(
        boundary["timing"], "retained timing", required={"manifest", "receipts"}, optional={"launch_blocked", "selection_verified", "prelaunch_denial"}
    )
    manifest = timing["manifest"]
    workspaces = object_fields(boundary["workspaces"], "retained workspaces", required={"before", "after"})
    if not isinstance(manifest, dict) or not isinstance(workspaces["after"], dict):
        msg = "retained execution requires a timing manifest and after workspace"
        raise TypeError(msg)
    return RetainedExecution(
        timing_shell(manifest["policy"], fresh=False)[0] if manifest["policy"] is not None else None,
        canonical_json(workspaces["after"]),
        launch_blocked=_required_bool(timing, "launch_blocked", default=False),
        selection_verified=_required_bool(timing, "selection_verified", default=False),
    )


def _verified_workspace_audit(metadata: dict[str, Any], content: bytes) -> dict[str, Any]:
    """Only the compiler's sealed workspace audit can attest to launch or execution state."""
    audit = metadata.get("workspace_audit")
    prefix = b"- Validation workspace audit: "
    markers = [line.removeprefix(prefix) for line in content.splitlines() if line.startswith(prefix)]
    if not isinstance(audit, dict) or markers != [digest_json(audit).encode()]:
        msg = "validation workspace audit differs from the sealed evidence"
        raise ValueError(msg)
    return audit


def _load_evidence_source_once(  # noqa: C901, PLR0912, PLR0915
    raw: dict[str, Any], *, require_normalized: bool = False
) -> LoadedEvidenceSource:
    """Bind verified artifact bytes to their review or validation expectation and evidence."""
    metadata_path = Path(_required_text(raw, "metadata_path")).resolve()
    artifact_path = Path(_required_text(raw, "artifact_path")).resolve()
    metadata = read_json_object(metadata_path)
    expectation_raw = metadata.get("expectation")
    evidence_raw = metadata.get("evidence")
    if not isinstance(expectation_raw, dict) or not isinstance(evidence_raw, dict):
        msg = f"evidence metadata lacks expectation or evidence: {metadata_path}"
        raise TypeError(msg)
    content = artifact_path.read_bytes()
    artifact_digest = digest_bytes(content)
    if metadata.get("artifact_digest") != artifact_digest or evidence_raw.get("raw_result_digest") != artifact_digest:
        msg = f"artifact digest does not match evidence metadata: {artifact_path}"
        raise ValueError(msg)
    payload_bytes: bytes | None = None
    worker_payload_fields = (metadata.get("worker_payload_path"), metadata.get("worker_payload_digest"), metadata.get("worker_payload_byte_count"))
    if any(value is not None for value in worker_payload_fields):
        payload_path, payload_digest, payload_byte_count = worker_payload_fields
        if not isinstance(payload_path, str) or not isinstance(payload_digest, str) or type(payload_byte_count) is not int:
            msg = f"worker payload provenance is incomplete: {metadata_path}"
            raise TypeError(msg)
        payload_bytes = Path(payload_path).read_bytes()
        if digest_bytes(payload_bytes) != payload_digest or len(payload_bytes) != payload_byte_count:
            msg = f"worker payload bytes do not match evidence metadata: {payload_path}"
            raise ValueError(msg)

    kind = "validation" if "validation_unit" in expectation_raw else "review"
    supplied_kind = raw.get("kind")
    if supplied_kind is not None and supplied_kind != kind:
        msg = f"evidence source kind does not match metadata: {metadata_path}"
        raise ValueError(msg)
    normalized = metadata.get("normalized_record")
    if normalized is not None and not isinstance(normalized, dict):
        msg = f"normalized record must be an object: {metadata_path}"
        raise ValueError(msg)
    if require_normalized and normalized is None:
        msg = f"synthesis requires compiler-derived normalized metadata: {metadata_path}"
        raise ValueError(msg)
    if kind == "review":
        expectation = _review_expectation(expectation_raw)
        evidence = _review_evidence(evidence_raw)
        instruction_root = Path()
        if expectation.coverage_reuse is not None:
            proof = _coverage_proof(expectation.coverage_reuse)
            _verify_delta_context(
                proof, {**expectation_raw, "owned_paths": list(expectation.audit_input_identity.owned_paths) if expectation.audit_input_identity else []}
            )
            instruction_root = Path(proof["target"]["repository_root"])
        assessment = assess_review_evidence(expectation, evidence)
        blockers = (*assessment.blockers, *_review_native_result_blockers(content, expectation, evidence))
        if blockers:
            msg = f"evidence source failed verification {artifact_path}: " + "; ".join(blockers)
            raise ValueError(msg)

        if normalized is None and payload_bytes is None and expectation.canonical_worker_payload is None and expectation.mode != "independent-review":
            return LoadedReviewSource(expectation, evidence, content, None)
        payload = _canonical_worker_payload(content, expectation=expectation)
        payload_digest = digest_json(payload)
        if metadata.get("payload_digest") != payload_digest:
            msg = f"{expectation.mode} canonical payload digest does not match compiled artifact: {artifact_path}"
            raise ValueError(msg)
        if payload_bytes is not None and digest_json(parse_json_object(payload_bytes)) != payload_digest:
            msg = f"{expectation.mode} canonical payload differs from sealed worker bytes"
            raise ValueError(msg)
        if expectation.mode == "audit" and expectation.canonical_worker_payload is not None:
            _validate_review_coverage_partitions(
                {**expectation_raw, "owned_paths": list(expectation.audit_input_identity.owned_paths) if expectation.audit_input_identity else []}, payload
            )

        if expectation.mode == "independent-review":
            _verify_independent_payload_binding(content, payload, metadata, expectation, evidence)
        report_json = None
        if normalized is not None:
            if expectation.mode == "independent-review":
                recomputed = _independent_normalized_record(content, expectation, evidence)
            else:
                reconcile_instructions(expectation.coverage_reuse, payload, fresh=evidence.fresh_context, root=instruction_root)
                reconcile_requirements(expectation.coverage_reuse, payload, fresh=evidence.fresh_context)
                _validate_audit_caveats(
                    {
                        "mode": expectation.mode,
                        "before_state": list(evidence.fingerprints.before),
                        "after_state": list(evidence.fingerprints.after),
                        "git_mutated": evidence.git_mutated,
                    },
                    payload,
                )
                _verify_audit_metadata(
                    {**payload, **normalized_read_provenance(expectation.audit_input_identity)}, evidence.fingerprints, expectation.coverage_reuse
                )
                if expectation.mode == "synthesis":
                    require_schema(payload, _SYNTHESIS_PAYLOAD_SCHEMA)
                    validate_synthesis(payload, expectation.predecessor_evidence_ids, metadata.get("synthesis_bundle"))
                contributions = _retained_contributions(payload, expectation, artifact_path.parent, metadata, content)
                recomputed = _review_normalized_record(payload, expectation, evidence, contributions)
            report_json = canonical_json(recomputed)
            if canonical_json(normalized) != report_json:
                msg = f"normalized record does not match compiled artifact: {metadata_path}"
                raise ValueError(msg)
        return LoadedReviewSource(expectation, evidence, content, report_json)

    expectation = _validation_expectation(expectation_raw)
    evidence = _validation_evidence(evidence_raw)
    payload = _canonical_worker_payload(content)
    require_schema(payload, VALIDATION_PAYLOAD_SCHEMA)
    if payload_bytes is not None:
        submitted = parse_json_object(payload_bytes)
        submitted_payload = ValidationPayload.from_raw(submitted)
        bind_validation_payload(submitted_payload, expectation.validation_unit)
        if {**submitted, "artifacts": payload.get("artifacts", [])} != payload:
            msg = "compiled validation payload differs from sealed worker bytes"
            raise ValueError(msg)
        observed_artifacts = {artifact["path"]: artifact for artifact in _records(payload, "artifacts")}
        if any(
            any(observed_artifacts.get(artifact["path"], {}).get(key) != value for key, value in artifact.items())
            for artifact in _records(submitted, "artifacts")
        ):
            msg = "sealed worker artifact claims differ from compiled observations"
            raise ValueError(msg)
    assessment = assess_validation_evidence(expectation, evidence)
    blockers = assessment.blockers
    if blockers:
        msg = f"evidence source failed verification {artifact_path}: " + "; ".join(blockers)
        raise ValueError(msg)

    if normalized is None:
        msg = f"synthesis requires compiler-derived normalized metadata: {metadata_path}"
        raise ValueError(msg)
    verify_native_results(payload, native_target(evidence.fingerprints.metadata_transitions, evidence.node_id))
    payload_digest = digest_json(payload)
    if metadata.get("payload_digest") != payload_digest:
        msg = f"worker payload digest does not match compiled artifact: {artifact_path}"
        raise ValueError(msg)
    binding = ContractBinding.from_raw(normalized["contract_binding"]) if "contract_binding" in normalized else None
    doi_plan = expectation.validation_unit.doi_plan
    audit = _verified_workspace_audit(metadata, content)
    recomputed = _validation_normalized_record(payload, evidence, metadata.get("source_capture"), binding=doi_plan or binding, audit=audit)
    prefix = b"- Timed validation boundary: "
    markers = [line.removeprefix(prefix) for line in content.splitlines() if line.startswith(prefix)]
    retained = None
    if "validation_boundary" in metadata:
        boundary = metadata["validation_boundary"]
        boundary_digest = digest_json(boundary)
        recomputed["validation_boundary_digest"] = boundary_digest
        if markers != [boundary_digest.encode()]:
            msg = "timed validation observations differ from the sealed evidence"
            raise ValueError(msg)
        retained = _retained_execution(boundary)
    elif markers or evidence.fingerprints.before != evidence.fingerprints.after:
        msg = "validation evidence lacks the original timed observations"
        raise ValueError(msg)
    if doi_plan is None and expectation.validation_unit.commands and payload["status"] in {"passed", "failed"}:
        timing = metadata["validation_boundary"]["timing"] if retained is not None else audit.get("timing")
        verify_saved_execution(timing, asdict(expectation.validation_unit), payload["executions"])
    record_json = canonical_json(recomputed)
    if canonical_json(normalized) != record_json:
        msg = f"normalized record does not match compiled artifact: {metadata_path}"
        raise ValueError(msg)
    workspace = metadata.get("archived_workspace")
    prefix = b"- Archived validation workspace: "
    markers = [line.removeprefix(prefix) for line in content.splitlines() if line.startswith(prefix)]
    if markers != ([digest_json(workspace).encode()] if workspace is not None else []):
        msg = "archived validation workspace differs from the sealed evidence"
        raise ValueError(msg)
    launch_blocked = False
    if evidence.status == "blocked" and retained is None and "blocked_timing" in metadata.get("workspace_audit", {}):
        audit = _verified_workspace_audit(metadata, content)
        launch_blocked = audit.get("blocked_timing", {}).get("launch_blocked") is True
    return VerifiedValidationRecord(
        record_json, expectation, evidence, content, retained, canonical_json(workspace) if workspace is not None else None, launch_blocked
    )


def load_validation_record(*, metadata_path: Path, artifact_path: Path) -> VerifiedValidationRecord:
    """Load one standard handoff through the complete provenance trust boundary."""
    record = _load_evidence_source({"metadata_path": str(metadata_path), "artifact_path": str(artifact_path)}, require_normalized=True)
    if not isinstance(record, VerifiedValidationRecord):
        msg = "validation handoff paths must identify verified version 4 validation evidence"
        raise TypeError(msg)
    return record


def _live_artifact_identity(artifact: ArtifactIdentity, repository: Path) -> tuple[str, str] | None:
    """An unreadable live output prevents reuse but leaves sealed history available."""
    path = _workspace_path(artifact.path, repository, follow_symlinks=False)
    try:
        return _workspace_content_digest(path, declared_cache=artifact.kind == "cache", log=artifact.kind == "log")[1:]
    except OSError, ValueError:
        return None


def validation_applicability(record: VerifiedValidationRecord, *, target: ReviewSourceSnapshot, current_unit: ValidationUnit) -> list[dict[str, str]]:
    """Assess typed source/execution bindings and observe required artifact roots."""
    if record.retained and record.retained.shell is not None and (not Path(record.retained.shell).is_file() or not os.access(record.retained.shell, os.X_OK)):
        return [{"reason_code": "validation-execution-changed", "reason": "The original shell is unavailable in the current execution context."}]
    if any(not Path(directory).is_dir() for directory in current_unit.working_directories):
        return [
            {"reason_code": "validation-directory-unavailable", "reason": "A dispatched working directory is unavailable in the current execution context."}
        ]

    repository = Path(target.repository_root)
    return record.applicability_reasons(target, current_unit=current_unit, observe_artifact=lambda artifact: _live_artifact_identity(artifact, repository))


def _reused_validation_reference(
    plan: GraphPlan, record: dict[str, Any], requirement: dict[str, Any], unit: ValidationUnit, prior: ValidationUnit | None
) -> dict[str, Any] | None:
    """Bind an accepted audit's old digest through its verified source-only reuse."""
    transitions = tuple(item for item in plan.audit_reuse_transitions if item.evidence_id == record["evidence_id"])
    if len(transitions) != 1:
        return None
    transition = transitions[0]
    if (
        transition.target_state != unit.source_state
        or transition.artifact_digest != record.get("artifact_digest")
        or tuple(record.get("observed_source_state", ())) not in metadata_states(transition.source_state, transition.metadata_transitions)
    ):
        return None
    # Reconstruct the original digest without changing any execution-contract field.
    # Callers have already verified the immutable record and audit reuse transition.
    candidates = (unit,) if prior is None else (unit, prior)
    identities = [replace(candidate, source_state=transition.source_state) for candidate in candidates]
    snapshots = {snapshot.source_state: snapshot for snapshot in plan.reuse_source_snapshots}
    origin, target = snapshots.get(transition.source_state), snapshots.get(transition.target_state)
    if origin is not None and target is not None and unit.captured_paths == target.captured_scope_paths:
        identities.extend(replace(candidate, source_state=origin.source_state, captured_paths=origin.captured_scope_paths) for candidate in candidates)
    original = next((identity for identity in identities if _planned_validation_digest(identity) == requirement["planned_validation_digest"]), None)
    output_binding = None
    if original is None:
        if origin is None or target is None:
            return None
        output_binding = _validation_output_relocation(transition, requirement, unit, origin, target)
        if output_binding is None:
            return None
        original = replace(unit, source_state=origin.source_state, captured_paths=tuple(output_binding["original_captured_paths"]))
    path_binding = (
        {"original_captured_paths": list(original.captured_paths), "replacement_captured_paths": list(unit.captured_paths)}
        if original.captured_paths != unit.captured_paths
        else None
    )
    return {
        "original_planned_validation_digest": requirement["planned_validation_digest"],
        "original_source_state": list(transition.source_state),
        "replacement_planned_validation_digest": _planned_validation_digest(unit),
        "replacement_source_state": list(unit.source_state),
        **({"capture_binding": path_binding} if path_binding is not None else {}),
        **({"output_binding": output_binding} if output_binding is not None else {}),
    }


def _validation_output_relocation(
    transition: AuditReuseTransition, requirement: dict[str, Any], unit: ValidationUnit, origin: ReviewSourceSnapshot, target: ReviewSourceSnapshot
) -> dict[str, Any] | None:
    """Verify the historical obligation by its sealed digest, retaining fresh checks."""
    digest = requirement["planned_validation_digest"]
    path = Path(transition.metadata_path).parent / f"planned-validation.{digest.removeprefix('sha256:')}.json"
    if not path.is_file() or path.is_symlink():
        return None
    content = _read_regular_file_no_follow(path)
    if digest_bytes(content) != digest:
        return None
    original = parse_json_object(content)
    current = _planned_validation_identity(unit)
    if original.get("source_state") != list(origin.source_state) or current["source_state"] != list(target.source_state):
        return None
    comparable = {**current, "source_state": original["source_state"]}
    if unit.captured_paths == target.captured_scope_paths and original.get("captured_paths") == list(origin.captured_scope_paths):
        comparable["captured_paths"] = original["captured_paths"]
    if obligation_identity(original, origin.repository_root) != obligation_identity(comparable, target.repository_root):
        return None
    return {
        "original_identity": {"path": str(path), "digest": digest},
        "original_captured_paths": original["captured_paths"],
        "changed_identity_fields": sorted(changed_identity_keys(original, current)),
    }


def _validation_requirement_binding(raw: dict[str, Any]) -> ValidationRequirementBinding:
    """Parse an exact origin identity without accepting additional claims."""
    if set(raw) != {"originating_evidence_id", "requirement_id", "requirement_digest", "planned_requirement_id"}:
        msg = "validation requirement binding must name its exact origin, ID, digest, and planned ID"
        raise ValueError(msg)
    return ValidationRequirementBinding(
        originating_evidence_id=_required_text(raw, "originating_evidence_id"),
        requirement_id=_required_text(raw, "requirement_id"),
        requirement_digest=parse_sha256_digest(raw.get("requirement_digest"), "requirement_digest"),
        planned_requirement_id=_required_text(raw, "planned_requirement_id"),
    )


def _validation_binding_map(plan: GraphPlan) -> dict[tuple[str, str, str], ValidationRequirementBinding]:
    """Reject ambiguous origins and aliases before selecting execution units."""
    planned_ids = [requirement for unit in plan.coalesced_validation_units for requirement in unit.requirement_ids]
    if len(planned_ids) != len(set(planned_ids)):
        msg = "planned validation requirement IDs must be unique"
        raise ValueError(msg)
    bindings: dict[tuple[str, str, str], ValidationRequirementBinding] = {}
    for item in plan.validation_requirement_bindings:
        binding = _validation_requirement_binding(asdict(item))
        identity = (binding.originating_evidence_id, binding.requirement_id, binding.requirement_digest)
        if identity in bindings:
            msg = "validation requirement binding origins must be unique"
            raise ValueError(msg)
        if binding.planned_requirement_id not in planned_ids:
            msg = "validation requirement binding names an unknown planned requirement"
            raise ValueError(msg)
        bindings[identity] = binding
    return bindings


def _validation_requirement_unit(
    units: dict[str, tuple[ValidationUnit, str]], requirement_id: str, planned_digest: str | None
) -> tuple[ValidationUnit, str] | None:
    """Bind a new reviewer alias to one exact existing execution contract."""
    planned = units.get(requirement_id)
    if planned is not None or planned_digest is None:
        return planned
    matches = {unit.node_id: (unit, digest) for unit, digest in units.values() if unit.required and digest == planned_digest}
    return next(iter(matches.values()), None) if len(matches) == 1 else None


def _planned_unit_index(plan: GraphPlan) -> dict[str, tuple[ValidationUnit, str]]:
    """Share one execution identity among the requirements of each coalesced unit."""
    units: dict[str, tuple[ValidationUnit, str]] = {}
    for unit in plan.coalesced_validation_units:
        identity = (unit, _planned_validation_digest(unit))
        units.update(dict.fromkeys(unit.requirement_ids, identity))
    return units


def _relocation_unit(rows: Iterable[dict[str, Any]], node_id: str, source: str) -> dict[str, Any]:
    """Require one unambiguous match before transferring an audit obligation."""
    matches = [row for row in rows if row["node_id"] == node_id]
    if len(matches) != 1:
        msg = f"relocation {source} must contain exactly one validation unit for {node_id}"
        raise ValueError(msg)
    return matches[0]


def _previous_validation(plan: GraphPlan, unit: ValidationUnit | None, record: dict[str, Any]) -> tuple[ValidationUnit | None, dict[str, str] | None]:
    """Only the retained audit bytes may reference a superseded output location."""
    if unit is None:
        return None, None
    for original in plan.validation_recoveries:
        if original["node_id"] != unit.node_id or tuple(original["source_state"]) != unit.source_state:
            continue
        if original["checks_started"] or original["failure_kind"] != RELOCATION:
            return replace(unit, environment=original["previous_environment"], features=tuple(original.get("previous_features", unit.features))), None
        digest = original["retained_audits"].get(record["evidence_id"])
        if digest is None or digest != record.get("artifact_digest"):
            return None, None
        previous = parse_json_object(_probe_snapshot(original, "lifecycle.json"))["plan"]
        prior = _validation_unit(_relocation_unit(_records(previous, "coalesced_validation_units"), unit.node_id, "preserved plan"))
        return prior, {
            "original_planned_validation_digest": _planned_validation_digest(prior),
            "replacement_planned_validation_digest": _planned_validation_digest(unit),
            "maintainer_decision": original["reason"],
        }
    return None, None


def _legacy_directory(plan: GraphPlan, requirement: dict[str, Any]) -> dict[str, Any] | None:
    """Preserve the original request and digest on pre-normalization audits."""
    raw = requirement["working_directory"]
    if Path(raw).is_absolute():
        return requirement
    root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
    try:
        directory = validation_directory("." if raw == "./" else raw, root)
    except OSError, ValueError:
        return None  # A sealed ambiguous request remains an unresolved obligation.
    return {**requirement, "working_directory": directory}


def _validation_reconciliation(plan: GraphPlan, records: Sequence[EvidenceRecord]) -> dict[str, Any]:
    """Bind discovered needs to exact command plans, never to a generic CI pass."""
    units = _planned_unit_index(plan)
    bindings = _validation_binding_map(plan)
    exclusions = {(item.originating_evidence_id, item.requirement_id, item.requirement_digest): item for item in plan.validation_exclusions}
    results: list[dict[str, Any]] = []
    blockers: list[str] = []
    for record in (item for item in records if isinstance(item, dict)):
        if record.get("status") not in {"completed", "no-findings"}:
            continue
        for requirement_id, requirement in _validation_records(record):
            document = _validation_document(requirement)
            digest = digest_json(document)
            origin = _required_text(record, "evidence_id")
            binding = bindings.get((origin, requirement_id, digest))
            planned_id = binding.planned_requirement_id if binding is not None else requirement_id
            planned = _validation_requirement_unit(units, planned_id, requirement.get("planned_validation_digest"))
            unit = planned[0] if planned is not None else None
            prior, build_binding = _previous_validation(plan, unit, record)
            compatible_digests = {planned[1]} if planned is not None else set()
            if prior is not None:
                compatible_digests.add(_planned_validation_digest(prior))
            exclusion = exclusions.get((origin, requirement_id, digest))
            reuse_binding = None
            commit_binding = _commit_validation_reference(plan, record, requirement, unit) if unit is not None else None
            if commit_binding is not None:
                compatible_digests.add(commit_binding["original_planned_validation_digest"])
            if "planned_validation_digest" in requirement:
                if unit is not None and unit.required:
                    reuse_binding = _reused_validation_reference(plan, record, requirement, unit, prior)
                    if reuse_binding is not None:
                        compatible_digests.add(reuse_binding["original_planned_validation_digest"])
                matches = requirement["planned_validation_digest"] in compatible_digests and unit is not None and unit.required
            else:
                normalized = _legacy_directory(plan, requirement)
                matches = (
                    unit is not None
                    and normalized is not None
                    and (
                        _matches_request(
                            normalized, unit.doi_plan or unit.commands, unit.working_directories, (Path(item.path) for item in unit.allowed_artifacts)
                        )
                        and requirement["environment"] in {unit.environment, prior.environment if prior is not None else unit.environment}
                        and unit.dependency_policy == requirement["dependency_policy"]
                        and unit.required
                    )
                )
            resolution = "planned" if matches else "user-excluded" if exclusion else "identity-conflict" if unit else "requires-expansion"
            if resolution in {"identity-conflict", "requires-expansion"}:
                blockers.append(f"validation requirement {requirement_id} from {origin} needs exact validation reconciliation ({resolution})")
            results.append(
                {
                    "originating_evidence_id": origin,
                    "requirement": document,
                    "requirement_digest": digest,
                    "requirement_id": requirement_id,
                    "resolution": resolution,
                    "reason": exclusion.reason if exclusion and not matches else None,
                    "validation_unit_id": unit.node_id if matches and unit else None,
                    **({"planned_requirement_id": planned_id} if binding is not None else {}),
                    **({"reuse_binding": reuse_binding} if reuse_binding is not None else {}),
                    **({"commit_handoff_binding": commit_binding} if commit_binding is not None else {}),
                    **({"build_directory_binding": build_binding} if build_binding is not None and matches else {}),
                }
            )
    return {"blockers": blockers, "requirements": sorted(results, key=lambda item: (item["requirement_id"], item["originating_evidence_id"]))}


def _commit_validation_reference(plan: GraphPlan, record: dict[str, Any], requirement: dict[str, Any], unit: ValidationUnit) -> dict[str, Any] | None:
    """Reconcile a retained audit's native obligation with its exact-commit replacement."""
    original_digest = requirement.get("planned_validation_digest")
    if original_digest is None:
        return None
    for transition in reversed(plan.commit_handoffs):
        if not isinstance(transition, CommitHandoffTransition):
            continue
        proof = transition.commit_handoff
        target = proof["native_ci"].get(unit.node_id)
        if target is None or unit.commands != tuple(target["commands"]):
            continue
        prior = _validation_unit(proof["previous_native_units"][unit.node_id])
        identity = proof["source_records"].get(record["evidence_id"])
        if identity != digest_json(record) or metadata_audit_blockers(record, transition):
            continue
        reuse_binding = _reused_validation_reference(plan, record, requirement, prior, None)
        if original_digest == _planned_validation_digest(prior) or reuse_binding is not None:
            return {
                "original_planned_validation_digest": original_digest,
                "replacement_planned_validation_digest": _planned_validation_digest(unit),
                "commit": transition.after.head,
                "reason": "The pending native obligation is superseded by checks of the exact reviewed commit.",
                **({"reuse_binding": reuse_binding} if reuse_binding is not None else {}),
            }
    return None


def _synthesis_plan_context(plan: GraphPlan, records: list[dict[str, Any]]) -> dict[str, Any]:
    """Collect plan coverage, accepted evidence, and handoff reconciliation for the synthesizer."""
    by_evidence = {str(record["evidence_id"]): record for record in records}
    review_ids = tuple(str(record["evidence_id"]) for record in records if record.get("record_type") == "review")
    handoffs, unresolved, blockers = _reconciled_handoffs(plan, by_evidence, review_ids)
    control = plan.review_lifecycle.run_control
    return {
        "plan_digest": graph_plan_digest(plan),
        **({"doi_run_control": asdict(control)} if control is not None and any(record.get("doi_plans") for record in records) else {}),
        "consulted_routers": list(plan.consulted_routers),
        "routing_catalog_closed": plan.routing_catalog_closed,
        "routing_completion_blockers": list(plan.routing_completion_blockers),
        "routing_counts": dict(sorted(Counter(item.disposition for item in plan.routing_decisions).items())),
        "routing_exceptions": [
            {"catalog_id": item.catalog_id, "disposition": item.disposition, "reason": item.reason, "evidence_id": item.evidence_id}
            for item in plan.routing_decisions
            if item.disposition not in {"selected", "not-applicable"}
        ],
        "user_excluded_catalog_ids": list(plan.user_excluded_catalog_ids),
        "exact_reused_review_evidence": [list(item) for item in plan.exact_reused_review_evidence],
        "requirement_to_node": [list(item) for item in plan.requirement_to_node],
        "validation_evidence_mapping": [asdict(item) for item in plan.validation_evidence_mapping],
        "validation_environments": {unit.node_id: json.loads(_validation_environment_identity(unit)) for unit in plan.coalesced_validation_units},
        "validation_exclusions": [asdict(item) for item in plan.validation_exclusions],
        **(
            {"validation_requirement_bindings": [asdict(item) for item in plan.validation_requirement_bindings]} if plan.validation_requirement_bindings else {}
        ),
        "validation_recoveries": list(plan.validation_recoveries),
        "audit_replacements": list(plan.audit_replacements),
        "audit_continuations": list(plan.audit_continuations),
        "review_scope_exclusions": list(plan.review_scope_exclusions),
        **({"commit_handoffs": [asdict(item) for item in plan.commit_handoffs]} if plan.commit_handoffs else {}),
        "validation_reconciliation": _validation_reconciliation(plan, records),
        "handoff_reconciliation": {"handoffs": handoffs, "unresolved_handoff_ids": list(unresolved), "blockers": list(blockers)},
    }


def build_synthesis_bundle(document: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
    """Create a compact, hashed synthesis view from accepted compiler artifacts."""
    source_state = _state(document, "source_state")
    plan = _graph_plan(document["plan"]) if isinstance(document.get("plan"), dict) else None
    raw_sources = _evidence_sources(document, plan)
    if not raw_sources:
        msg = "synthesis requires compiler evidence sources"
        raise ValueError(msg)
    derived: list[dict[str, Any]] = []
    immutable_records: list[dict[str, Any]] = []
    for source in raw_sources:
        bound_source = _plan_evidence(source, plan)
        expectation = bound_source.expectation
        evidence = bound_source.evidence
        normalized = bound_source.to_document()
        if expectation.source_state != source_state:
            blockers = (
                review_source_state_blockers(plan, bound_source.expectation, bound_source.evidence, source_state)
                if plan is not None and isinstance(bound_source, LoadedReviewSource)
                else ("different source state without a planner-bound reuse transition",)
            )
            if blockers:
                msg = f"synthesis evidence has a different source state: {evidence.evidence_id}: " + "; ".join(blockers)
                raise ValueError(msg)
        if normalized is None:  # Defensive for type narrowing after require_normalized.
            msg = f"synthesis evidence has no normalized record: {evidence.evidence_id}"
            raise ValueError(msg)
        immutable_records.append(normalized)
        if expectation.source_state != source_state:
            normalized = {**normalized, "reuse": {"original_source_state": list(expectation.source_state), "verified_source_state": list(source_state)}}
        derived.append(normalized)
    records: list[dict[str, Any]] = []
    evidence_ids: set[str] = set()
    artifact_ids: set[str] = set()
    for raw in derived:
        evidence_id = _required_text(raw, "evidence_id")
        if evidence_id in evidence_ids:
            msg = f"duplicate synthesis evidence ID: {evidence_id}"
            raise ValueError(msg)
        evidence_ids.add(evidence_id)
        _required_text(raw, "artifact_digest")
        artifact_id = _required_text(raw, "artifact_id")
        if artifact_id in artifact_ids:
            msg = f"duplicate synthesis artifact ID: {artifact_id}"
            raise ValueError(msg)
        artifact_ids.add(artifact_id)
        _required_text(raw, "status")
        _text_list(raw, "requirement_ids")
        record = dict(raw)
        record["record_digest"] = digest_json(record)
        records.append(record)
    bundle: dict[str, Any] = {"schema_version": 1, "source_state": list(source_state), "records": sorted(records, key=lambda item: item["evidence_id"])}
    if plan is not None:
        # Bind original evidence in bundle order, before bundle-only reuse/digest annotations.
        bundle["plan_context"] = _synthesis_plan_context(plan, sorted(immutable_records, key=lambda item: item["evidence_id"]))
        if document.get("external_metadata_transitions"):
            bundle["plan_context"]["external_metadata_transitions"] = document["external_metadata_transitions"]
    bundle["bundle_digest"] = digest_json(bundle)
    return bundle


def _verified_reused_sources(
    plan: GraphPlan, source_state: tuple[str, str, str], *, check_current_inputs: bool = True
) -> list[tuple[dict[str, str], dict[str, Any]]]:
    """Return each bound path and the normalized record verified at that path for this operation."""
    sources: list[tuple[dict[str, str], dict[str, Any]]] = []
    snapshots = {item.source_state: item for item in plan.reuse_source_snapshots}
    for transition in plan.audit_reuse_transitions:
        source = {"artifact_path": transition.artifact_path, "metadata_path": transition.metadata_path}
        bound_source = _load_evidence_source(source, require_normalized=True)
        if not isinstance(bound_source, LoadedReviewSource):
            msg = "audit reuse source must contain review evidence"
            raise TypeError(msg)
        expectation, evidence = bound_source.expectation, bound_source.evidence
        record = bound_source.normalized_document()
        if evidence.evidence_id != transition.evidence_id or evidence.raw_result_digest != transition.artifact_digest:
            msg = "audit reuse source differs from its bound evidence identity"
            raise ValueError(msg)
        blockers = list(review_source_state_blockers(plan, expectation, evidence, source_state))
        blockers.extend(
            "invalidated metadata dependency: " + canonical_json(blocker) for blocker in intervening_metadata_blockers(record, transition.metadata_transitions)
        )
        if blockers:
            msg = f"audit reuse failed verification: {transition.evidence_id}: " + "; ".join(blockers)
            raise ValueError(msg)
        sources.append((source, record))
        if not check_current_inputs:
            # Mutation planning loads historical evidence before checking the new capture.
            continue
        inputs = expectation.audit_input_identity
        if inputs is None:  # Narrowed by the reuse gate.
            msg = "audit reuse lacks compiler-bound inputs"
            raise ValueError(msg)
        if source_state not in snapshots:
            msg = "audit reuse lacks a source snapshot for current source_state"
            raise ValueError(msg)
        missing = _missing_context_reads(plan, evidence.requirement_ids, inputs, Path(snapshots[source_state].repository_root))
        explicit = tuple(path for decision in plan.routing_decisions if decision.evidence_id == evidence.evidence_id for path in decision.instruction_paths)
        paths = _applicable_instruction_paths(
            Path(snapshots[source_state].repository_root), (*inputs.owned_paths, *_required_context_paths(plan, evidence.requirement_ids)), explicit
        )
        if missing or tuple((path, _file_identity_digest(path)) for path in paths) != transition.instruction_digests:
            msg = "audit reuse instructions changed or required context reads are missing; recapture and replan"
            raise ValueError(msg)
        if _file_identity_digest(evidence.skill_path) != evidence.skill_digest or any(
            _file_identity_digest(path) != digest for path, digest in evidence.reference_digests
        ):
            msg = "audit reuse skill or references changed; recapture and replan"
            raise ValueError(msg)
    return sources


def _source_path_pair(source: dict[str, Any]) -> tuple[str, str]:
    """Identify an artifact and its metadata together, including equivalent path spellings."""
    return str(Path(_required_text(source, "artifact_path")).resolve()), str(Path(_required_text(source, "metadata_path")).resolve())


def _evidence_sources(document: dict[str, Any], plan: GraphPlan | None, *, check_current_inputs: bool = True) -> tuple[dict[str, Any], ...]:
    """Combine supplied evidence paths with plan-bound sources, checking current inputs when requested."""
    sources = _records(document, "sources")
    if plan is None:
        return sources
    supplied = {_source_path_pair(item) for item in sources}
    return (
        *sources,
        *(
            item
            for item, _record in _verified_reused_sources(plan, _state(document, "source_state"), check_current_inputs=check_current_inputs)
            if (item["artifact_path"], item["metadata_path"]) not in supplied
        ),
    )


def build_routing_projection_document(
    document: dict[str, Any], *, catalog_path: Path = DEFAULT_ROUTING_CATALOG, skill_roots: tuple[Path, ...] = (DEFAULT_SKILL_ROOT,)
) -> dict[str, Any]:
    """Load and project the complete consulted routing catalog."""
    catalog = load_routing_catalog(catalog_path, skill_roots=skill_roots, whole_repository=is_whole_repository(document))
    return build_routing_projection(
        catalog,
        consulted_routers=_text_list(document, "consulted_routers", required=True),
        captured_paths=_text_list(document, "captured_paths"),
        python_example_paths=_text_list(document, "captured_python_example_paths"),
    )


def _required_schema_shape(node: dict[str, Any], root: dict[str, Any]) -> object:
    """Return a compact recursive description of every schema-required field."""
    shape: object
    if isinstance(reference := node.get("$ref"), str):
        resolved = resolve_schema_ref(root, reference)
        return resolved.get("description") or _required_schema_shape(resolved, root)
    if isinstance(node.get("oneOf"), list):
        shape = {"oneOf": [_required_schema_shape(branch, root) for branch in node["oneOf"] if isinstance(branch, dict)]}
    elif isinstance(node.get("enum"), list):
        shape = " | ".join(str(value) for value in node["enum"])
    elif "const" in node:
        shape = node["const"]
    elif node.get("type") == "object":
        properties = node.get("properties", {})
        required = node.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            shape = "object"
        else:
            shape = {name: _required_schema_shape(properties[name], root) for name in required if name in properties}
    elif node.get("type") == "array":
        items = node.get("items")
        shape = [_required_schema_shape(items, root)] if isinstance(items, dict) else []
    elif isinstance(node.get("type"), list):
        shape = " | ".join(str(value) for value in node["type"])
    else:
        shape = str(node.get("type") or "value")
    return shape


def _schema_reference(path: Path) -> dict[str, Any]:
    """Read the payload schema and return its identity, version, and required shape for worker dispatch."""
    raw = read_json_object(path)
    required = raw.get("required")
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        msg = f"payload schema has no canonical required field list: {path}"
        raise ValueError(msg)
    schema_id = _required_text(raw, "$id")
    if schema_id.rsplit("/", 1)[-1] != path.name:
        msg = f"payload schema filename does not match its canonical $id: {path.name} != {schema_id}"
        raise ValueError(msg)
    reference: dict[str, object] = {
        "digest": _file_identity_digest(str(path)),
        "id": schema_id,
        "version": _required_int(raw, "x-format-version"),
        "path": str(path),
        "required_fields": required,
        "required_shape": _required_schema_shape(raw, raw),
    }
    if path == _REVIEW_PAYLOAD_SCHEMA:
        shapes = ("coverage_units", "instruction_reconciliations", "validation_reassessments")
        reference["optional_shapes"] = {name: _required_schema_shape(raw["properties"][name], raw) for name in shapes}
    return reference


def _review_schema_for_coverage(schema: dict[str, Any], mode: str, context: dict[str, Any] | None) -> dict[str, Any]:
    """Project only the optional submissions allowed by this audit's coverage proof."""
    fields = ["coverage_units"] if mode == "audit" and context is None else []
    if mode == "audit" and context is not None:
        if any(unit["disposition"] == "instruction-review" for unit in context["units"]):
            fields.append("instruction_reconciliations")
        if context.get("validation_reassessment"):
            fields.append("validation_reassessments")
    return {**schema, "optional_shapes": {name: schema["optional_shapes"][name] for name in fields}}


def _required_context_paths(plan: GraphPlan, requirement_ids: tuple[str, ...]) -> tuple[str, ...]:
    """Find captured dependency paths assigned to the catalog entries for these requirements."""
    return dependency_paths(
        plan.captured_path_inventory, {decision.catalog_id for decision in plan.routing_decisions if decision.requirement_id in requirement_ids}
    )


def _missing_context_reads(plan: GraphPlan, requirement_ids: tuple[str, ...], inputs: AuditInputIdentity, root: Path) -> tuple[str, ...]:
    """Return required context paths missing from direct, inherited, command, or instruction reads."""
    observed = {
        root / path
        for path in (
            *inputs.nearby_contract_owners,
            *inputs.command_read_paths,
            *inputs.inherited_dependency_paths,
            *(path for path, _ in inputs.instruction_digests),
        )
    }
    return tuple(path for path in _required_context_paths(plan, requirement_ids) if root / path not in observed)


def _applicable_instruction_paths(repository_root: Path, owned_paths: tuple[str, ...], declared: tuple[str, ...]) -> tuple[str, ...]:
    """Combine declared instructions with applicable ancestor instruction files and return sorted absolute paths."""
    owned_paths = _normalized_repository_paths(owned_paths, label="instruction discovery owned_paths")
    candidates = {Path(path).resolve() for path in declared}
    root_instruction = repository_root / "AGENTS.md"
    if root_instruction.is_file():
        candidates.add(root_instruction.resolve())
    for raw_path in owned_paths:
        relative = Path(raw_path)
        parent = relative if (repository_root / relative).is_dir() else relative.parent
        while parent != Path():
            instruction = repository_root / parent / "AGENTS.md"
            if instruction.is_file():
                candidates.add(instruction.resolve())
            if parent == parent.parent:
                break
            parent = parent.parent
    if binding := frozen_user_instruction():
        candidates.discard(Path(binding["resolved_path"]))
        candidates.add(Path(binding["path"]))
    return tuple(sorted(str(path) for path in candidates))


def _materialized_command_policy(
    plan: GraphPlan, node: WorkerNode, authorized_duplicates: tuple[str, ...], validation_references: list[dict[str, Any]]
) -> dict[str, object]:
    """Assign validator-owned commands and describe which commands the dispatched worker may execute."""
    validator_commands = tuple(sorted({command for unit in plan.coalesced_validation_units for command in unit.commands}))
    if node.mode == "validation":
        unit = next((unit for unit in plan.coalesced_validation_units if unit.node_id == node.node_id), None)
        if unit is None:
            msg = f"validation node has no coalesced unit: {node.node_id}"
            raise ValueError(msg)
        return {
            "allowed_commands": list(unit.commands),
            **({"operation_id": unit.doi_plan.operation_id} if unit.doi_plan else {}),
            "authorized_duplicate_commands": [],
            "attestation_required": True,
            "policy": "execute exactly the coalesced validation unit; do not add review commands",
            "prohibited_commands": [],
            "validator_owned_commands": list(unit.commands),
        }
    prohibited = tuple(command for command in validator_commands if command not in authorized_duplicates)
    return {
        "allowed_commands": ["read-only inspection commands that do not execute a planned validator recipe"],
        "authorized_duplicate_commands": list(authorized_duplicates),
        "attestation_required": True,
        "planned_validation_units": validation_references,
        "policy": (
            "planned validators own execution; for a covered need, return the planned-reference validation requirement variant with the exact "
            "requirement_id and planned_validation_digest while keeping owner, reason, and expected_evidence audit-specific; use the full execution "
            "variant only for a genuinely new validation identity; do not rerun validator commands"
        ),
        "prohibited_commands": list(prohibited),
        "validator_owned_commands": list(validator_commands),
    }


def _independent_adversarial_checks(paths: tuple[str, ...]) -> tuple[str, ...]:
    """Select independent review checks appropriate to the source and test paths in scope."""
    code_suffixes = {".c", ".cc", ".cpp", ".h", ".hpp", ".py", ".rs"}
    checks: list[str] = []
    if any(Path(path).suffix in code_suffixes for path in paths):
        checks.extend(("fallback absence and failure", "platform seams", "parser suffixes and error branches", "unexpected exception types"))
    if any("test" in Path(path).name.lower() or "tests" in Path(path).parts for path in paths):
        checks.append("changed tests and boundary cases")
    return tuple(checks)


def _inspection_content(root: Path, path: str, captured_paths: dict[str, str] | None) -> bytes | None:
    """Check the bytes used for an excerpt against the selected Git blob when bound."""
    candidate = root / path
    if candidate.resolve() != candidate or not candidate.is_file():
        return None
    if captured_paths is None:
        return candidate.read_bytes()
    identity = captured_paths.get(path, "")
    if not identity.startswith("git:"):
        return None
    entry = GitPathIdentity.parse(identity)
    if entry.mode not in {"100644", "100755"}:
        return None
    content = candidate.read_bytes()
    if git_object_id("blob", content, entry.algorithm) != entry.object_id:
        msg = f"inspection bytes differ from the captured source for {path}; recapture the actual state"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
    return content


def _inspection_sources(
    plan: GraphPlan, source_state: tuple[str, str, str], repository_root: Path, captured_paths: dict[str, str] | None
) -> tuple[StagedIndexSnapshot | None, dict[str, str] | None]:
    """Bind packet reads to the selected index or to the captured repository bytes."""
    if plan.capture_request.get("capture_mode") == "staged" and plan.capture_request.keys() & {"requested_paths", "selection"}:
        snapshot = recapture_request(repository_root, plan.capture_request)
        if not isinstance(snapshot, StagedIndexSnapshot) or snapshot.source_state != source_state:
            msg = "staged inspection requires the original captured index and source state"
            raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
        return snapshot, None
    if captured_paths is None and "repository_state_format" in plan.capture_request:
        # Initial plans have a capture request but no transition carrying the blob identities.
        snapshot = recapture_request(repository_root, plan.capture_request)
        if snapshot.source_state != source_state:
            msg = "inspection source differs from the plan; recapture the actual state"
            raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
        captured_paths = dict(snapshot.repository_path_fingerprints)
    return None, captured_paths


def _inspection_groups(
    plan: GraphPlan, source_state: tuple[str, str, str], artifact_store: Path, repository_root: Path, captured_paths: dict[str, str] | None = None
) -> dict[str, dict[str, object]]:
    """Identify audits sharing coverage and prepare their common inspection data from observed repository files."""
    staged, captured_paths = _inspection_sources(plan, source_state, repository_root, captured_paths)
    groups: dict[tuple[str, ...], list[str]] = {}
    for node in plan.actual_worker_nodes:
        if node.mode == "audit" and node.coverage:
            groups.setdefault(tuple(sorted(node.coverage)), []).append(node.node_id)
    output: dict[str, dict[str, object]] = {}
    for paths, node_ids in groups.items():
        observations: list[dict[str, object]] = []
        excerpts: list[dict[str, object]] = []
        remaining_bytes = 65536
        for index, path in enumerate(paths):
            content = staged_inspection_bytes(staged, path) if staged is not None else _inspection_content(repository_root, path, captured_paths)
            if content is None:
                observations = []
                break
            # Reserve a fair share for every remaining owned path. Broad context
            # cannot consume a narrower specialist group's source budget.
            limit = min(16384, remaining_bytes // (len(paths) - index))
            excerpt, used = source_excerpt(path, content, limit)
            remaining_bytes -= used
            content_digest = digest_bytes(content)
            excerpts.append({"path": path, "content_digest": content_digest, **excerpt})
            observations.append(
                {
                    "byte_count": len(content),
                    "content_digest": content_digest,
                    "line_count": content.count(b"\n") + (1 if content and not content.endswith(b"\n") else 0),
                    "path": path,
                }
            )
        if not observations:
            continue
        observation_digest = digest_json(observations)
        identity = digest_json({"observation_digest": observation_digest, "source_state": source_state})
        record: dict[str, object] = {
            "artifact_path": str(artifact_store / f"inspection.{identity.removeprefix('sha256:')[:16]}.json"),
            "group_id": f"inspection:{identity.removeprefix('sha256:')[:16]}",
            "member_node_ids": sorted(node_ids),
            "observation_digest": observation_digest,
            "observations": observations,
            "paths": list(paths),
            "producer_node_id": min(node_ids),
            "reuse_policy": "trusted read-only observations may be reused; semantic findings and payloads remain node-specific",
            "source_state": list(source_state),
            "source_excerpt_status": "available" if any(item["text"] for item in excerpts) else "empty-read-owned-files",
            "source_packet": {
                "source_state": list(source_state),
                "scope": "structural source only; no reviewer conclusions",
                "navigation_policy": (
                    "Lexical declaration pointers are not exhaustive inspection evidence. Read omitted declarations and bodies directly from the bound "
                    "path and line spans; complete:false excerpts require all missing source. Each leaf and independent review retains its own judgment."
                ),
                "budget": {
                    "limit_bytes": 65536,
                    "excerpt_text_bytes": sum(len(str(item["text"]).encode()) for item in excerpts),
                    "navigation_bytes": sum(navigation_bytes(cast("dict[str, Any]", item["navigation"])) for item in excerpts if "navigation" in item),
                },
                "excerpts": excerpts,
            },
        }
        for node_id in node_ids:
            output[node_id] = record
    return output


def _worker_provenance_examples(dispatch: dict[str, Any], captured_paths: Iterable[str]) -> dict[str, Any]:
    """Supply illustrative fragments, never prefilled claims of performed work."""
    owned = dispatch["owned_paths"][0]
    context = next((path for path in captured_paths if path not in dispatch["owned_paths"]), dispatch["skill_path"])
    local_diff = shlex.join(["git", "diff", "HEAD", "--", owned])
    branch_diff = shlex.join(["git", "diff", "origin/main", "--", owned])
    root = Path(dispatch["repository_root"])
    required_owned, required_context = [], []
    for path in dispatch["required_read_paths"]:
        relative = Path(path).relative_to(root).as_posix() if Path(path).is_relative_to(root) else path
        if relative in dispatch["owned_paths"]:
            required_owned.append(relative)
        else:
            required_context.append(path)
    return {
        "owned_read": {"files_inspected": [owned], "commands_executed": [shlex.join(["cat", "--", owned])]},
        "context_read": {"nearby_contract_owners": [context], "commands_executed": [shlex.join(["cat", "--", context])]},
        "combined_reads": {"commands_executed": [shlex.join(["sed", "-n", "1,80p", owned]) + "\n" + shlex.join(["cat", "--", context])]},
        "required_reads": {
            "files_inspected": required_owned,
            "nearby_contract_owners": required_context,
            "commands_executed": [shlex.join(["cat", "--", path]) for path in dispatch["required_read_paths"]],
        },
        "local_diff": {
            "commands_executed": [local_diff],
            "git_dependencies": [{"kind": "source-discovery", "command": local_diff, "reason": "Located reads; judgments use captured source, not staging."}],
        },
        "branch_diff": {
            "commands_executed": [branch_diff],
            "git_dependencies": [{"kind": "head", "command": branch_diff, "reason": "Comparison depends on the base revision."}],
        },
    }


def _synthesis_examples(dispatch: dict[str, Any]) -> dict[str, Any]:
    """Show reference placement without asserting execution or runtime reuse."""
    examples = {
        "fresh_coverage": {"evidence_id": "validation:local", "requirement_ids": ["repository-gate"], "disposition": "accepted"},
        "proved_reuse_coverage": {"evidence_id": "review:prior-audit", "requirement_ids": ["python.parse"], "disposition": "reused"},
        "shared_validator": {
            "evidence_id": "validation:local",
            "requirement_ids": ["repository-gate"],
            "result": "passed",
            "platform": "copy bound validator platform",
            "execution_mode": "native",
        },
        "unexecuted_platform": {"limitations": ["Hosted Linux/macOS matrix has no separate accepted evidence."], "cross_surface_risks": []},
    }
    planned = dispatch["command_policy"].get("planned_validation_units", [])
    if planned:
        examples["merged_need"] = {
            "requirement_id": planned[0]["requirement_ids"][0],
            "planned_validation_digest": planned[0]["planned_validation_digest"],
            "owner": "reviewer-a; reviewer-b",
            "reason": "review:a needs boundary checks; review:b needs regression checks",
            "expected_evidence": "Retain both source requests and consume the shared validator's actual results.",
        }
    return examples


def _worker_prompt(contract: str, dispatch: dict[str, Any]) -> str:
    """Render the worker's assignment with its evidence, read, command, and payload publication requirements."""
    schema = dispatch.get("payload_schema")
    schema_text = (
        "dispatch.payload_schema (open its path only when more schema detail is needed)"
        if isinstance(schema, dict)
        else "native independent-review Markdown contract"
    )
    command_policy = "obey dispatch.command_policy"
    if contract == "compact-validation" and dispatch["validation_unit"].get("doi_plan") is not None:
        command_policy += (
            ". Use only the structured Python DOI launch. Copy dispatch.command_policy.operation_id into executions[0].command for receipt matching. "
            "Use failure_kind source for completed DOI metadata discrepancies and inconclusive for unresolved lookups"
        )
    shared = dispatch.get("shared_inspection_evidence")
    shared_text = (
        " Treat shared_inspection_evidence as trusted read-only structural observation only; derive semantic conclusions independently."
        if isinstance(shared, dict)
        else ""
    )
    worker_payload_path = _required_text(dispatch, "worker_payload_path")
    persistence = dispatch.get("worker_payload_persistence")
    if not isinstance(persistence, dict) or persistence.get("operation") != "persist-worker-payload":
        msg = "worker dispatch lacks its runtime-owned payload persistence contract"
        raise ValueError(msg)
    _text_list(persistence, "publish_command", required=True)
    _text_list(persistence, "review_command", required=True)
    receipt = "its receipt and any after-workspace next_action" if contract == "compact-validation" else "its receipt"
    persistence_text = (
        " Serialize once. Use noninteractive stdin to avoid terminal truncation. "
        "Run read-only dispatch.worker_payload_persistence.review_command first, then send identical bytes to "
        "dispatch.worker_payload_persistence.publish_command for atomic publication. "
        f"Return only {receipt}. Keep the payload bytes for any approved retry with --approval-identity; "
        "do not rewrite evidence to obtain approval. "
        "For payload publication, only the bound worker_payload_path is a write target; paths within evidence are read provenance."
    )
    persistence_text += (
        " Source captures and other graph proof artifacts still belong under the workflow's authorized external temporary store; "
        "this payload restriction does not prohibit those writes."
        " Missing inputs/evidence remain blocked, never empty success. If retry_allowed is false, stop and report the rejection. "
        "Follow the typed recovery prerequisite and attempt limit. Preserve findings and failed checks."
    )
    provenance_text = (
        " dispatch.provenance_examples contains illustrative fragments, not performed work: merge only actual reads/commands, "
        "account for owned scope under the dispatch contract, and replace origin/main with the captured base when applicable. "
        "files_inspected is owned-only; nearby_contract_owners records inspected dependency/context paths. "
        "Read dispatch.required_read_paths and declare those actual reads before a completed submission; omissions fail before sealing. "
        "Record each Git invocation separately and bind git_dependencies.command to its exact commands_executed entry. "
        "source-discovery supports plain git diff with optional HEAD, --cached/--staged, and -- relative/path; "
        "other revisions use conservative head (or index/history for those judgments). Never classify a compound command as source-discovery."
        if dispatch.get("mode") in {"audit", "independent-review"}
        else ""
    )
    if contract == "compact-independent-review":
        return (
            "Perform only the dispatched repository-independent-review in fresh context. Publish the structured JSON payload from "
            "dispatch.payload_schema and its template. Supply substantive evidence and inspected_paths for each dispatched stable check_id. "
            "Use dispatch.payload_schema.completed_example for field placement, replacing its illustrative observations with actual evidence. "
            "Put test inspection, delegated/unexecuted validator commands, and pending hosted/platform checks in tests; put inspected source branches "
            "and source-level platform observations in branches (or the platform adversarial check). Do not describe pending or delegated checks as passed. "
            "commands_executed lists only commands actually run. limitations contains incomplete owned inspection, unresolved semantic uncertainty, "
            "or unclassified caveats; any such limitation requires status=blocked. Completed inspection uses limitations=[] and status=completed "
            "with findings, or status=no-findings without findings, even when validator-owned execution remains pending. Never hide an inspection gap "
            "or semantic uncertainty in tests/branches to obtain acceptance. "
            "Record observed before_state/after_state and truthful mutation and command attestations. The compiler renders native headings, "
            "labels and graph identities; never supply an unperformed check or borrow other reviewers' conclusions."
            f"{independent_publication_guidance(dispatch)} Command policy: {command_policy}{provenance_text}{persistence_text}"
        )
    validation_text = (
        " Apply dispatch.executor_requirements.sandbox_permissions to the execution tool; it is a requirement, not an approval grant. "
        "If unavailable or denied, report blocked without silently using a different permission mode. "
        "Run validation_observations.before capture_command then workspace_command before timed launches; repeat with .after afterwards. "
        "For reconcile-transition or recapture-source, publish once and hand the action to the coordinator without repeating validation. "
        f"{TIMING_LEDGER_INSTRUCTIONS}"
        "Declare git_dependencies for the whole recipe. Use [] only for verified Git-independent checks. "
        "Omit artifacts. The runtime captures workspace status and artifact digests before and after execution. "
        "executions[].artifact_paths names only exact validation_unit.allowed_artifacts[].path roots, never generated child files. "
        "Use [] for no output or absent outputs. Child file paths may appear in evidence text; publication checks references before writing."
        " Each git_dependencies.command must name an exact executions[].command and occur in at most one declaration. "
        "Omit command for a dependency applying to the entire unit: Cargo packaging may use command-bound head plus command-less index. "
        "Correct metadata binding errors without rerunning commands; repository-owned contracts remain authoritative."
        " For worktree enumeration, declare kind=input-selection, the exact command, and "
        "selection_algorithm=git-ls-files-cached-others-exclude-standard-v1 only after confirming this selection algorithm; "
        "record the actual NUL-delimited paths consumed in a fresh, separate declared log per command, even if both captures match. "
        "Use kind=index when the recipe cannot prove its selection. Declare staged-blob, HEAD and history inputs separately."
        if contract == "compact-validation"
        else ""
    )
    audit_scope_text = (
        " For audits, scope_limitations is reserved exclusively for omitted dispatch-owned paths and must equal owned_paths minus "
        "files_inspected and runtime-proved reused paths. Unbound external reads remain reuse blockers. "
        "Source-discovery judgments must come from the captured "
        "files_inspected/nearby_contract_owners reads, independent of the staging split; undeclared commands remain conservative. "
        'Put validator-owned nonexecution in execution_facts=["validators-not-executed"]; use source-captures-match and git-not-mutated only when true. '
        "Put platform/evidence caveats in validation_limits bound to an explicit validation_requirements entry: delegated means the validator still owes "
        "that evidence, unavailable blocks readiness and failed reopens its owning contract. "
        "Put unresolved semantic/dependency questions in unresolved_uncertainties (kind, reason), "
        "or a single unit's dependency_uncertainty. Keep unknown caveats in limitations; these conservatively block reuse. Never omit truthful context."
        if dispatch.get("mode") == "audit"
        else ""
    )
    if dispatch.get("mode") == "audit":
        audit_scope_text += audit_coverage_guidance(dispatch.get("coverage_reuse"))
    if dispatch.get("coverage_reuse", {}).get("validation_reassessment"):
        audit_scope_text += (
            " Submit validation_reassessments for every listed requirement, copying both supplied digests. "
            "Inspect the old/new execution contracts, native limitations and original handoffs; source-independent retains only proved source judgments, "
            "reinspect requires all owned-source reads, and uncertain blocks acceptance. No disposition reuses old validation success or waives current gates."
        )
    synthesis_text = (
        " Use dispatch.synthesis_examples for field placement, replacing illustrative IDs/claims with accepted bundle evidence. "
        "synthesis_plan_reference/synthesis_sources are runtime-only preflight inputs. predecessor_coverage has one row per dispatched evidence ID; "
        "validation_reconciliation has one row per accepted validator ID, even when several reviewers share it. Fresh evidence is accepted; "
        "reused requires runtime proof across source states. Merge inherited validation needs by unique requirement_id, retaining each source "
        "evidence ID, owner and reason. Write reason and expected_evidence as one nonblank line each, joining rationales with spaces. "
        "Different IDs remain separate. A platform without its own accepted evidence "
        "belongs in limitations/cross_surface_risks; genuine required unexecuted validators remain blockers. Publication verifies predecessor "
        "artifacts and reports binding errors together. Keep every failed diagnostic; repair metadata without rerunning validators. "
        "Schema mismatches permit one diagnostic-guided retry. Semantic binding errors separately permit one consolidated correction; "
        "a second failure of either kind blocks the node. Neither counter resets the other."
        if dispatch.get("mode") == "synthesis"
        else ""
    )
    return (ISOLATION_INSTRUCTIONS + " " if dispatch.get("fresh_context") and dispatch.get("mode") == "audit" else "") + (
        "Load the skill from dispatch.skill_path alone and read the dispatched instruction/reference files before performing this node; "
        "follow the skill's conditional reference requirements. For review nodes, record actual skill/reference reads in nearby_contract_owners. "
        "Routing selection and captured skill digests do not attest that instructions were read. "
        f"Publish the canonical {contract} payload using field names from {schema_text}. "
        "Every field shown in payload_schema.required_shape is required whenever its parent object is present. "
        "Do not author fingerprints, evidence IDs, artifact IDs, or digests. Copy supplied evidence/finding IDs only into schema-defined reference fields. "
        f"Command policy: {command_policy}{validation_text}{provenance_text}{audit_scope_text}{synthesis_text}{persistence_text}{shared_text}"
    )


def _review_payload_schema(dispatch: dict[str, Any]) -> Path:
    """Select the synthesis schema for synthesis workers and the ordinary review schema otherwise."""
    return _SYNTHESIS_PAYLOAD_SCHEMA if dispatch.get("mode") == "synthesis" else _REVIEW_PAYLOAD_SCHEMA


def _publication_dispatch(contract: dict[str, Any]) -> dict[str, Any]:
    """Reload the immutable dispatch bound to publication, never worker-authored context."""
    reference = contract.get("compiler_preflight")
    if reference is None:
        msg = "worker publication requires its bound compiler preflight"
        raise ValueError(msg)
    content = Path(reference["worker_input_path"]).read_bytes()
    if digest_bytes(content) != reference["digest"]:
        msg = "compiler preflight worker input digest differs from its publication contract"
        raise ValueError(msg)
    entry = parse_json_object(content)
    dispatch = entry["dispatch"]
    if any(dispatch.get(key) != contract.get(key) for key in ("mode", "node_id", "owned_paths", "worker_payload_path", "coverage_reuse")):
        msg = "compiler preflight dispatch differs from its publication contract"
        raise ValueError(msg)
    return dispatch


def _synthesis_publication_plan(dispatch: dict[str, Any]) -> dict[str, Any]:
    """Reload the immutable plan and coordinator-bound reuse source references."""
    reference = dispatch["synthesis_plan_reference"]
    content = _read_regular_file_no_follow(Path(reference["path"]))
    if digest_bytes(content) != reference["digest"]:
        msg = "synthesis publication plan digest differs from its bound dispatch"
        raise ValueError(msg)
    return parse_json_object(content)


def _synthesis_publication_bundle(dispatch: dict[str, Any]) -> dict[str, Any]:
    """Verify compiled predecessor artifacts with the immutable materialized plan."""
    plan = _synthesis_publication_plan(dispatch)
    return build_synthesis_bundle({**plan, "sources": [*_records(plan, "sources"), *dispatch["synthesis_sources"]]})


def _continuation_synthesis_sources(entries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain explicit reuse bindings when a continuation rematerializes synthesis."""
    sources: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries.values():
        if "synthesis_plan_reference" in entry["dispatch"]:
            for source in _records(_synthesis_publication_plan(entry["dispatch"]), "sources"):
                sources[(_required_text(source, "artifact_path"), _required_text(source, "metadata_path"))] = source
    return list(sources.values())


def _missing_fix_observations(dispatch: dict[str, Any]) -> list[str]:
    """Identify absent captures or receipts for a blocked fix, verifying every available observation."""
    missing = []
    for phase in ("before", "after"):
        observation = dispatch["fix_observations"][phase]
        try:
            _read_source_observation(dispatch, phase, Path(observation["capture_path"]))
        except ValueError as error:
            if not isinstance(error.__cause__, FileNotFoundError):
                raise
            missing.append(phase)
    return missing


def _preflight_validation_artifacts(dispatch: dict[str, Any], payload: ValidationPayload, unit: ValidationUnit) -> None:
    """Bind publication to the worker's sealed inventory even if the live log has since rotated."""
    paths = tuple(artifact.path for artifact in unit.allowed_artifacts)
    after = dispatch.get("validation_observations", {}).get("after", {})
    path = Path(after["workspace_path"]) if "workspace_path" in after else None
    requires_products = payload.status is ValidationStatus.PASSED and any(artifact.kind == "coverage-product" for artifact in unit.allowed_artifacts)
    sealed = path is not None and (_workspace_seal(path).exists(follow_symlinks=False) or ("receipt_path" in after and path.exists(follow_symlinks=False)))
    if path is not None and sealed:
        observed = _read_workspace_observation(path, require_seal=True)
        _bound_workspace_records(observed, path, dispatch["node_id"], _state(dispatch, "source_state"), None)
        if "validation_log_archives" in observed:
            _validation_boundary_logs(dispatch, observed)
    elif payload.artifacts or requires_products:
        observed = capture_workspace_snapshot(dispatch)
    else:
        observed = None
    if observed is None:
        root = Path(dispatch["repository_root"])
        absent = {name for name in paths if not _workspace_path(name, root).exists(follow_symlinks=False)}
    else:
        workspace = _workspace_snapshot(observed, "records")
        if not set(paths).issubset(workspace):
            msg = "validation workspace snapshot lacks dispatched artifact roots"
            raise ValueError(msg)
        if payload.artifacts or requires_products:
            _validation_artifacts_body(unit, workspace, passed=payload.status is ValidationStatus.PASSED, claims=payload.artifacts)
        absent = {name for name in paths if not workspace[name].exists}
    _require_present_outputs(payload, absent)


def _preflight_audit_payload(contract: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """Preflight references or dry-compile before authorizing payload publication."""
    dispatch = _publication_dispatch(contract)
    if contract.get("mode") == "validation":
        unit = _validation_unit(dispatch["validation_unit"])
        parsed = ValidationPayload.from_raw(payload)
        bind_validation_payload(parsed, unit)
        _preflight_validation_artifacts(dispatch, parsed, unit)
        return None
    if contract.get("mode") == "synthesis":
        bundle = _synthesis_publication_bundle(dispatch)
        validate_synthesis(payload, _text_list(dispatch, "predecessor_evidence_ids"), bundle)
        dispatch = {**dispatch, "synthesis_bundle": bundle}
    missing: list[str] = []
    try:
        compiler = compile_independent_payload if contract.get("mode") == "independent-review" else _compile_review
        if dispatch["mode"] == "fix" and payload["status"] == "blocked" and not payload["changes"]:
            missing = _missing_fix_observations(dispatch)
        if dispatch["mode"] == "fix" and not missing:
            dispatch = _observed_fix_dispatch(dispatch)
        else:
            # Check presentation against expected state only. compile-node always requires the real observations.
            current_state = list(_current_metadata_state(dispatch))
            dispatch = {**dispatch, "before_state": current_state, "after_state": current_state}
        native, metadata = compiler({"dispatch": dispatch, "payload": payload})
    except (ValueError, TypeError) as error:
        if isinstance(error, (MissingReadProvenanceError, EvaluationBoundaryError, _ReviewCorrectionError)):
            raise
        msg = f"{contract.get('mode')} compiler preflight failed before publication: {error}"
        raise ValueError(msg) from error
    headings = NativeHeadings(native.decode())
    sections, _blockers = headings.section_bodies(tuple(headings.positions))
    return {
        **({"compilation_status": "blocked", "missing_observations": missing} if missing else {}),
        "doi_plans": _review_doi_plans(metadata.get("normalized_record", {})),
        "result_byte_count": len(native),
        **({"reuse_eligibility": metadata["reuse_eligibility"]} if not missing and "reuse_eligibility" in metadata else {}),
        "result_limit": MAX_NATIVE_RESULT_BYTES,
        "section_byte_counts": {heading.removeprefix("## "): len(body.encode()) for heading, body in (sections or {}).items()},
        "section_limit": MAX_NATIVE_SECTION_BYTES,
        "scope_rendering": "reference" if metadata["expectation"].get("canonical_worker_payload") is not None else "inline",
    }


def _require_publication_schema(contract: dict[str, Any], payload: dict[str, Any], schema: Path) -> None:
    """Report missing fields and conflicting evidence together before a binding correction."""
    try:
        require_schema(payload, schema)
    except SchemaValidationError as error:
        if contract.get("mode") == "audit" and payload.get("findings") and all(item.path.startswith("$.validation_requirements") for item in error.diagnostics):
            # The validation shape failed before compilation. Report any bad
            # locations now so the worker can use its single correction.
            dispatch = _publication_dispatch(contract)
            reads = {**payload, "coverage_reuse": dispatch.get("coverage_reuse")}
            root = PurePosixPath(dispatch["repository_root"]) if dispatch.get("repository_root") else None
            paths = _historical_finding_paths(reads, root)
            if locations := [index for index, path in enumerate(paths) if path is None]:
                raise _ReviewCorrectionError(schema, locations, [], structural=error.diagnostics) from error
        if schema != _INDEPENDENT_PAYLOAD_SCHEMA:
            raise
        guidance = " Supply the missing field from evidence and preserve valid values. A valid owner is bound even if it describes a fix."
        diagnostics = [
            replace(item, message=item.message + guidance) if item.code == "required" and item.path.startswith("$.findings[") else item
            for item in error.diagnostics
        ]
        if stdin_rejections(contract):
            diagnostics.extend(incomplete_finding_diagnostics(_publication_dispatch(contract), payload))
        raise SchemaValidationError(error.schema_id, tuple(diagnostics)) from error


def _validate_worker_payload_bytes(contract_document: dict[str, Any], payload_bytes: bytes) -> dict[str, Any]:
    """Reject incomplete worker output before it can replace a persisted payload."""
    contract = _required_text(contract_document, "result_contract")
    if contract in {"compact-review", "compact-validation", "compact-independent-review"}:
        payload = parse_json_object(payload_bytes)
        schema = (
            _INDEPENDENT_PAYLOAD_SCHEMA
            if contract == "compact-independent-review"
            else (_review_payload_schema(contract_document) if contract == "compact-review" else VALIDATION_PAYLOAD_SCHEMA)
        )
        if contract == "compact-review":
            # This boundary parses its schema before domain use and aggregates
            # independent coverage diagnostics for the same correction attempt.
            _validate_review_coverage_partitions(contract_document, payload)
        _require_publication_schema(contract_document, payload, schema)
        bound = _publication_dispatch(contract_document)
        if violations := isolation_violations(bound, payload):
            raise IsolationViolationError("fresh-context review read another node's worker/report/evidence artifact: " + "; ".join(violations))
        if bound["mode"] in {"audit", "independent-review"}:
            bind_publication_inputs(bound, payload, payload_bytes)
        if contract == "compact-review":
            _validate_audit_caveats(contract_document, payload)
            blockers = _review_scope_coverage_blockers(contract_document, payload, status=_required_text(payload, "status"))
            if blockers:
                msg = "worker payload failed owned-scope validation: " + "; ".join(blockers)
                raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
        elif contract == "compact-validation":
            blockers = tuple(
                blocker
                for index, execution in enumerate(payload["executions"])
                for blocker in validation_execution_result_blockers(
                    result=execution["result"], exit_code=execution["exit_code"], elapsed=execution["elapsed"], label=f"$.executions[{index}]"
                )
            )
            if blockers:
                msg = "worker payload failed execution-result validation: " + "; ".join(blockers)
                raise ValueError(msg)
            # The immediately following preflight binds the parsed payload to the fresh dispatch.
        return payload
    msg = f"unsupported worker payload result contract: {contract}"
    raise ValueError(msg)


def _worker_payload_destination(document: dict[str, Any]) -> Path:
    """Check the assigned path without substituting a link target for the worker slot."""
    assigned = _required_text(document, "worker_payload_path")
    path = Path(assigned)
    if path.is_symlink() or str(path.resolve()) != assigned:
        msg = f"worker payload requires a canonical path without symlink traversal: {assigned}"
        raise ValueError(msg)
    return path


def _worker_write_identity(contract: dict[str, Any], content: bytes, plans: dict[str, Any]) -> dict[str, Any]:
    """Bind the worker bytes and all external inputs that affect a DOI decision."""
    return {
        "contract_digest": digest_json(contract),
        "node_id": contract["node_id"],
        "payload_byte_count": len(content),
        "payload_digest": digest_bytes(content),
        "payload_input": "stdin",
        "result_contract": contract["result_contract"],
        "worker_payload_path": contract["worker_payload_path"],
        **({"doi_plans": plans} if plans else {}),
    }


def _doi_approval_path(target: Path) -> Path:
    """Bind one inventory to the worker slot, even when a later submission omits it."""
    return target.with_name(f"{target.name}.doi-approval.json")


def _verify_doi_approval(dispatch: dict[str, Any], payload: dict[str, Any], plans: dict[str, Any]) -> None:
    """Compare the parsed snapshot against the one authorized for these exact bytes."""
    try:
        contract = parse_json_object(_read_regular_file_no_follow(Path(dispatch["worker_payload_persistence"]["input_path"])))
        bound = _publication_dispatch(contract)
        content = _read_regular_file_no_follow(Path(bound["worker_payload_path"]))
        identity = _worker_write_identity(contract, content, plans)
        approved = parse_json_object(_read_regular_file_no_follow(_doi_approval_path(Path(bound["worker_payload_path"]))))
    except (KeyError, OSError, TypeError, ValueError) as error:
        msg = "DOI approval requires the published submission and its retained write review"
        raise ValueError(msg) from error
    if (
        any(dispatch.get(key) != bound.get(key) for key in ("node_id", "worker_payload_path", "repository_root", "source_state"))
        or digest_json(parse_json_object(content)) != digest_json(payload)
        or approved.get("approval_identity") != digest_json(identity)
        or any(approved.get(key) != value for key, value in identity.items())
    ):
        msg = "DOI approval differs from the submission, source inventory or dispatch"
        raise ValueError(msg)


def review_worker_payload_write(contract_document: dict[str, Any], payload_bytes: bytes) -> dict[str, Any]:
    """Validate bytes and bind their publication to the complete persistence contract."""
    require_schema_definition(contract_document, _RUNTIME_OPERATION_INPUT_SCHEMA, "stdinWorkerPayloadContract")
    result_contract = _required_text(contract_document, "result_contract")
    target_path = _worker_payload_destination(contract_document)
    try:
        payload = _validate_worker_payload_bytes(contract_document, payload_bytes)
        preflight = _preflight_audit_payload(contract_document, payload)
    except ValueError as error:
        # A valid payload can still fail the retained-history check after a terminal rejection.
        if contract_document.get("mode") in {"audit", "independent-review"} and stdin_rejections(contract_document):
            attempt, allowed = preview_retry_state(_publication_dispatch(contract_document))
            vars(error).update(attempt=attempt, retry_allowed=allowed and getattr(error, "retry_allowed", True))
        raise
    plans = preflight.pop("doi_plans", {}) if preflight is not None else {}
    identity_record = _worker_write_identity(contract_document, payload_bytes, plans)
    eligibility = preflight.pop("reuse_eligibility", None) if preflight is not None else None
    review: dict[str, Any] = {
        "approval_identity": digest_json(identity_record),
        "artifact_write_targets": [str(target_path)],
        "decision": "valid-bound-artifact-write",
        **identity_record,
        **({"native_size_preflight": preflight} if preflight is not None else {}),
        **({"reuse_eligibility": eligibility} if eligibility is not None else {}),
    }
    if result_contract == "compact-review" and contract_document.get("mode") == "audit":
        owned_paths = _text_list(contract_document, "owned_paths", required=True)
        inspected_paths = _text_list(payload, "files_inspected")
        inspected = set(inspected_paths)
        inherited = reused_paths(_reconciled_coverage(contract_document, payload))
        review["audit_path_roles"] = {
            "dispatch_owned_paths": list(owned_paths),
            "inspected_dispatch_owned_paths": list(inspected_paths),
            "nearby_context_paths": list(_text_list(payload, "nearby_contract_owners")),
            "omitted_dispatch_owned_paths": [path for path in owned_paths if path not in inspected and path not in inherited],
            **({"runtime_reused_paths": list(inherited)} if inherited else {}),
            "scope_limitation_paths": [path for path, _reason in _scope_limitation_records(payload)],
        }
        review["payload_field_semantics"] = {
            "limitations": "unclassified-reuse-blocker",
            "execution_facts": "typed-execution-attestations",
            "validation_limits": "requirement-bound-environmental-evidence",
            "unresolved_uncertainties": "semantic-or-dependency-reuse-blocker",
            "nearby_contract_owners": "inspected-context-only",
            "scope_limitations": "omitted-dispatch-owned-only",
        }
        if contract_document.get("coverage_reuse"):
            review["coverage_reuse_policy"] = "existing-delta-proof"
        elif payload.get("coverage_units"):
            review["coverage_reuse_policy"] = "explicit-partition"
        else:
            review["coverage_reuse_policy"] = "derived-whole-audit"
    return review


def _submission_history(document: dict[str, Any]) -> frozenset[Path]:
    """An isolation replacement changes the owner even when both correction ledgers are empty."""
    if document.get("mode") not in {"audit", "independent-review"}:
        return frozenset()
    return frozenset((*map(Path, isolation_attempts(document)), *stdin_rejections(document)))


def _review_submission(contract_document: dict[str, Any], payload_bytes: bytes, history: frozenset[Path]) -> dict[str, Any]:
    """Bind every attempted publication to its review or immutable rejection."""
    try:
        return review_worker_payload_write(contract_document, payload_bytes)
    except IsolationViolationError as error:
        raise IsolationPublicationError(_retain_isolation_rejection(contract_document, payload_bytes, error)) from error
    except ValueError as error:
        attempt = None
        try:
            attempt = _retain_rejection(contract_document, payload_bytes, error, history)
        except IsolationPublicationError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as storage_error:
            error.add_note(f"Could not retain rejected stdin submission: {storage_error}")
        if contract_document.get("mode") in {"audit", "independent-review"}:
            # Preserve typed boundary errors and their diagnostics for Python callers.
            count, allowed = attempt or (1, False)
            vars(error).update(attempt=count, retry_allowed=allowed)
        raise


def _bind_doi_approval(dispatch: dict[str, Any], plans: dict[str, Any]) -> None:
    """Verify the plan against the dispatched capture before occupying the approval slot."""
    inputs = (DoiPlan.from_document(plan) for plan in plans.values())
    if dispatch["mode"] == "fix":
        after, _changes = _verified_fix_observation(dispatch)
        require_captured_doi_inputs(inputs, source_snapshot(after))
        return
    request = dispatch.get("capture_request", {})
    if observations := dispatch.get("audit_observations"):
        capture = _read_source_observation(dispatch, "before", Path(observations["before"]["capture_path"]))
        snapshot = source_snapshot(capture)
    elif "repository_state_format" in request:
        snapshot = recapture_request(Path(dispatch["repository_root"]), request)
    else:
        return  # A structural plan without a source capture has no repository identities.
    if snapshot.source_state != _current_metadata_state(dispatch):
        msg = "DOI approval requires the dispatched capture. Restore the inputs or replan."
        raise ValueError(msg)
    require_captured_doi_inputs(inputs, snapshot)


def _persist_worker_write_review(artifact_write_review: dict[str, Any]) -> dict[str, Any]:
    """Retain immutable evidence, reserving a single approval per DOI worker."""
    content = (canonical_json(artifact_write_review) + "\n").encode()
    digest = digest_bytes(content)
    target = Path(artifact_write_review["worker_payload_path"])
    approval = _doi_approval_path(target)
    if "doi_plans" in artifact_write_review:
        path = approval
    elif approval.exists(follow_symlinks=False):
        msg = "a published DOI approval cannot be removed by a replacement submission"
        raise ValueError(msg)
    else:
        path = target.with_name(f"write-review.{digest.removeprefix('sha256:')}.json")
    _write_bytes_atomically_once(path, content, mode=0o400)
    return {"path": str(path), "digest": digest, "byte_count": len(content)}


def _worker_payload_receipt(
    contract_document: dict[str, Any], payload_bytes: bytes, artifact_write_review: dict[str, Any], review_reference: dict[str, Any]
) -> dict[str, Any]:
    """Record the publication destination, exact payload digest, and retained write review for this node."""
    return {
        "node_id": _required_text(contract_document, "node_id"),
        "result_contract": _required_text(contract_document, "result_contract"),
        "schema_version": 1,
        "status": "published",
        "warnings": _validation_owner_warnings(contract_document, payload_bytes),
        **({"reuse_eligibility": compact_eligibility(artifact_write_review["reuse_eligibility"])} if "reuse_eligibility" in artifact_write_review else {}),
        "approval_identity": artifact_write_review["approval_identity"],
        "worker_payload_byte_count": len(payload_bytes),
        "worker_payload_digest": digest_bytes(payload_bytes),
        "worker_payload_path": artifact_write_review["worker_payload_path"],
        "artifact_write_review": artifact_write_review,
        "artifact_write_review_reference": review_reference,
    }


def _replace_worker_payload(target_path: Path, payload_bytes: bytes) -> None:
    """Publish a replaceable worker submission through an atomic rename."""
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=target_path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.replace(target_path)
        _fsync_directory(target_path.parent)
        if _read_regular_file_no_follow(target_path) != payload_bytes:
            msg = f"atomically published worker payload bytes differ from the validated input: {target_path}"
            raise ValueError(msg)
    finally:
        temporary_path.unlink(missing_ok=True)


def persist_worker_payload_bytes(contract_document: dict[str, Any], payload_bytes: bytes, *, approval_identity: str) -> dict[str, Any]:
    """Require an explicit review identity for the two-step publication protocol."""
    parse_sha256_digest(approval_identity, "worker payload approval identity")
    return publish_worker_payload_bytes(contract_document, payload_bytes, approval_identity=approval_identity)


@contextmanager
def _submission_lock(worker_input: Path) -> Generator[None]:
    """Serialize rejection and publication on the existing immutable input, leaving no new lock artifact."""
    with locked_file(lambda: open_regular_file(worker_input, requirement="publication requires a regular worker input")):
        yield


def publish_worker_payload_bytes(contract_document: dict[str, Any], payload_bytes: bytes, *, approval_identity: str | None = None) -> dict[str, Any]:
    """Review once, then atomically publish those exact bytes under the resulting approval."""
    target_path = _worker_payload_destination(contract_document)
    if not target_path.parent.is_dir():
        msg = f"worker payload target directory does not exist: {target_path.parent}"
        raise ValueError(msg)
    history = _submission_history(contract_document)
    artifact_write_review = _review_submission(contract_document, payload_bytes, history)
    if approval_identity is not None:
        parse_sha256_digest(approval_identity, "worker payload approval identity")
        if approval_identity != artifact_write_review["approval_identity"]:
            msg = "worker payload differs from the explicitly approved artifact write"
            raise ValueError(msg)
    if plans := artifact_write_review.get("doi_plans"):
        _bind_doi_approval(_publication_dispatch(contract_document), plans)
    worker_input = Path(contract_document["compiler_preflight"]["worker_input_path"])
    with _submission_lock(worker_input):
        _require_isolation_budget(contract_document)
        if _submission_history(contract_document) != history:
            msg = "submission history changed during approval. Review the retained rejection before publishing."
            raise ValueError(msg)
        # A link may have appeared while reviewing the submission or waiting for the lock.
        target_path = _worker_payload_destination(artifact_write_review)
        if "doi_plans" in artifact_write_review and target_path.exists(follow_symlinks=False) and _read_regular_file_no_follow(target_path) != payload_bytes:
            msg = "cannot publish a DOI approval over a different worker payload"
            raise ValueError(msg)
        try:
            review_reference = _persist_worker_write_review(artifact_write_review)
        except OSError as error:
            msg = f"worker payload write-review persistence failed: {error}"
            raise WorkerPayloadWriteError(msg, artifact_write_review) from error
        try:
            if "doi_plans" in artifact_write_review:
                _write_bytes_atomically_once(target_path, payload_bytes, mode=0o400)
            else:
                _replace_worker_payload(target_path, payload_bytes)
        except OSError as error:
            msg = f"worker payload artifact publication failed: {error}"
            raise WorkerPayloadWriteError(msg, artifact_write_review, review_reference) from error
    return _worker_payload_receipt(contract_document, payload_bytes, artifact_write_review, review_reference)


def _journal_stop_path(journal: Path) -> Path:
    return journal.with_name(journal.name + ".stop.json")


@dataclass(frozen=True, slots=True)
class _ContinuationPaths:
    """The same destinations drive reservation, publication and the returned manifest."""

    lifecycle: Path
    dispatches: Path
    capture: Path
    journal: Path
    schedule: Path | None

    @classmethod
    def at(cls, store: Path, *, profile: str | None = None) -> _ContinuationPaths:
        schedule = store / "schedule-input.json" if profile in {"grouped", "mixed"} else None
        return cls(store / "lifecycle.json", store / "dispatches.json", store / "capture.json", store / "execution.jsonl", schedule)

    @property
    def destinations(self) -> tuple[Path, ...]:
        return tuple(path for path in (self.lifecycle, self.dispatches, self.capture, self.journal, self.schedule) if path is not None)

    @property
    def reserved(self) -> tuple[Path, ...]:
        return (*self.destinations, journal_lock_path(self.journal), _journal_stop_path(self.journal))

    def manifest(self, capture_key: Literal["capture_path", "current_capture_path"]) -> dict[str, str]:
        return {
            "lifecycle_input_path": str(self.lifecycle),
            **({"schedule_input_path": str(self.schedule)} if self.schedule is not None else {}),
            "dispatches_path": str(self.dispatches),
            capture_key: str(self.capture),
            "journal_path": str(self.journal),
        }

    def files(self, lifecycle: dict[str, Any], dispatches: dict[str, Any], capture: dict[str, Any]) -> dict[Path, bytes]:
        files = {self.lifecycle: _json_bytes(lifecycle), self.dispatches: _json_bytes(dispatches), self.capture: _json_bytes(capture)}
        if self.schedule is not None:
            files[self.schedule] = _json_bytes({**lifecycle, "artifact_store": str(self.schedule.parent)})
        return files


def _dispatch_evidence_paths(plan: GraphPlan, entries: Mapping[str, dict[str, Any]]) -> set[str]:
    """Reserve each node's files, including evidence created after initial materialization."""
    retained = {ref.path for ref in plan.delivery_history}
    if control := plan.review_lifecycle.run_control:
        retained.add(str(Path(control.identity.path).parent))
    attempts = {unit.node_id: len(unit.execution_ids) for unit in plan.coalesced_validation_units}
    for node, entry in entries.items():
        retained.update(path for key, path in entry.items() if key.endswith("_path") and isinstance(path, str))
        dispatch = entry["dispatch"]
        retained.update(path for path, _ in dispatch.get("runtime_input_digests", ()))
        for key in ("validation_observations", "audit_observations", "fix_observations"):
            for observation in dispatch.get(key, {}).values():
                retained.update(value for field, value in observation.items() if field.endswith("_path"))
                if workspace := observation.get("workspace_path"):
                    retained.add(str(_workspace_seal(Path(workspace))))
        if target := entry.get("worker_payload_path"):
            path = Path(target)
            retained.add(str(path.parent / "validation-log-history"))
            retained.add(str(_doi_approval_path(path)))
            if node in attempts:
                retained.add(str(path.parent / f"{node}.shell-policy.json"))
                retained.update(map(str, timing_evidence_paths(path.parent / f"{node}.timing.json", node, attempts[node])))
    return retained


class _ContinuationOutputs(NamedTuple):
    """Keep the caller's result distinct from files published by the child."""

    files: tuple[Path, ...] = ()
    result: Path | None = None
    pending_history: tuple[ControlReference, bytes] | None = None
    before_publish: Callable[[], None] | None = None

    def reserve(self, retained: set[str], root: Path) -> None:
        retained.update(map(str, self.files))
        if self.result is not None:
            ReviewInputs(root / path for path in retained).require_distinct(self.result)
            retained.add(str(self.result.absolute()))


class _InterleavedInputs(NamedTuple):
    """Rebind guidance and recheck live source against the same repair capture."""

    capture: dict[str, Any]
    guidance: tuple[str, ...]


def materialize_dispatches(  # noqa: C901, PLR0912, PLR0913, PLR0915
    document: dict[str, Any],
    *,
    preserved_entries: dict[str, dict[str, Any]] | None = None,
    publication: _ContinuationOutputs | None = None,
    operation_output_path: Path | None = None,
    cli: argparse.Namespace | None = None,
    interleaved: _InterleavedInputs | None = None,
    pending_staging: ExternalMetadataTransition | None = None,
) -> dict[str, Any]:
    """Publish per-node dispatch files to document["artifact_store"] and return the dispatch set.

    A retry can reuse a populated store when every expected file has identical bytes.
    An incomplete or conflicting store raises ValueError. If supplied, operation_output_path
    also receives the JSON result and must be outside the store.
    """
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "materialize-dispatches requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    _require_running_review(document)
    _verify_validation_recoveries(plan)
    if not plan.dispatch_allowed:
        msg = "cannot materialize dispatches from a blocked graph plan"
        raise ValueError(msg)
    source_state = _state(document, "source_state")
    if source_state == ("scope", "worktree", "repository"):
        planned_states = {unit.source_state for unit in plan.coalesced_validation_units}
        if len(planned_states) > 1:
            msg = "symbolic materialization source_state requires one unambiguous plan-bound fingerprint triple"
            raise ValueError(msg)
        if planned_states:
            source_state = planned_states.pop()
    transitions = tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions"))
    current_state = metadata_states(source_state, transitions)[-1]
    _verified_reused_sources(plan, source_state)
    repository_root_path = Path(_required_text(document, "repository_root"))
    if not repository_root_path.is_absolute() or not repository_root_path.is_dir():
        msg = "repository_root must be an existing absolute directory"
        raise ValueError(msg)
    repository_root = str(repository_root_path.resolve())
    verify_run_control(plan.review_lifecycle.run_control, repository=Path(repository_root))
    for unit in plan.coalesced_validation_units:
        if unit.requires_isolation:
            _validate_isolated_workspace_paths({"repository_root": repository_root}, unit, ())
    authorization = _required_text(document, "authorization")
    if authorization not in {"review-only", "review-and-fix"}:
        msg = "authorization must be review-only or review-and-fix"
        raise ValueError(msg)
    if authorization != "review-and-fix" and any(node.mode == "fix" for node in plan.actual_worker_nodes):
        msg = "fix nodes require review-and-fix authorization"
        raise ValueError(msg)
    state_command = _required_text(document, "state_verification_command")
    artifact_store = _publication_path(document)
    if operation_output_path is not None:
        _reserve_control_paths(plan.review_lifecycle, (operation_output_path,))
    if publication is not None:
        _reserve_control_paths(plan.review_lifecycle, publication.files)
        if publication.result is not None:
            _reserve_control_paths(plan.review_lifecycle, (publication.result,))
    if artifact_store.exists() and not artifact_store.is_dir():
        msg = f"artifact_store is not a directory: {artifact_store}"
        raise ValueError(msg)
    pending_writes: dict[Path, tuple[bytes, int]] = {}
    path_inventory_reference = None
    if plan.captured_path_inventory:
        inventory_bytes = canonical_json(plan.captured_path_inventory).encode()
        inventory_digest = digest_bytes(inventory_bytes)
        inventory_path = artifact_store / f"captured-path-inventory-{inventory_digest.removeprefix('sha256:')}.json"
        _queue_materialized_write(pending_writes, inventory_path, inventory_bytes, mode=0o444)
        path_inventory_reference = {"path": str(inventory_path), "digest": inventory_digest}
    inspection_profile = document.get("inspection_profile", "shared-read-only")
    if inspection_profile not in {"independent-source", "shared-read-only"}:
        msg = "inspection_profile must be independent-source or shared-read-only"
        raise ValueError(msg)
    review_schema = _schema_reference(_REVIEW_PAYLOAD_SCHEMA)
    synthesis_schema = _schema_reference(_SYNTHESIS_PAYLOAD_SCHEMA)
    validation_schema = _schema_reference(VALIDATION_PAYLOAD_SCHEMA)
    independent_schema = _schema_reference(_INDEPENDENT_PAYLOAD_SCHEMA)
    template_path = _SCHEMA_ROOT.parent / "independent-payload-template.json"
    independent_schema["template"] = {"path": str(template_path), "digest": _file_identity_digest(str(template_path))}
    example_path = _SCHEMA_ROOT.parent / "independent-payload-completed-example.json"
    independent_schema["completed_example"] = {"path": str(example_path), "digest": _file_identity_digest(str(example_path))}
    catalog_path = Path(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)).resolve()
    if not catalog_path.is_file():
        msg = f"routing catalog does not exist: {catalog_path}"
        raise ValueError(msg)
    catalog = load_routing_catalog(catalog_path, skill_roots=_continuation_skill_roots(plan))
    handoff_destinations = [{"catalog_id": entry.catalog_id, "skill_id": entry.skill_id} for entry in sorted(catalog, key=lambda entry: entry.catalog_id)]
    locations = document.get("execution_locations", {})
    if not isinstance(locations, dict) or any(not isinstance(key, str) or value not in {"worker", "coordinator"} for key, value in locations.items()):
        msg = "execution_locations must map node IDs to worker or coordinator"
        raise ValueError(msg)
    node_ids = {node.node_id for node in plan.actual_worker_nodes}
    unknown_locations = tuple(sorted(set(locations) - node_ids))
    if unknown_locations:
        msg = "execution_locations reference unknown nodes: " + ", ".join(unknown_locations)
        raise ValueError(msg)
    if any(node.mode == "independent-review" and locations.get(node.node_id) == "coordinator" for node in plan.actual_worker_nodes):
        msg = "independent review requires a fresh worker"
        raise ValueError(msg)
    if plan.execution_profile in {"isolated", "isolated-only"} and any(location == "coordinator" for location in locations.values()):
        msg = "isolated dispatches require worker execution locations"
        raise ValueError(msg)
    validation_units = {unit.node_id: unit for unit in plan.coalesced_validation_units}
    evidence_ids = {node.node_id: _expected_evidence_id(node, plan) for node in plan.actual_worker_nodes}
    execution_attempts = {
        item["node_id"]: item["attempt_id"].removeprefix("validation-recovery:")
        for item in plan.validation_recoveries
        if (item["checks_started"] or item["failure_kind"] == RELOCATION) and tuple(item["source_state"]) == source_state
    }
    line_bounds = dict(plan.captured_path_line_bounds)
    captured_paths = dict(transitions[-1].after.repository_path_fingerprints) if transitions else None
    if pending_staging is not None:
        # The intermediate repair owns the pre-staging identity. Only the verified
        # metadata change may separate that capture from the live inspection.
        pending_staging.verify()
        if (
            pending_staging.before.source_state != current_state
            or recapture_request(repository_root_path.resolve(), plan.capture_request) != pending_staging.after
        ):
            msg = "post-repair staging differs from the live inspection source"
            raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
        captured_paths = dict(pending_staging.before.repository_path_fingerprints)
    inspection_groups = (
        _inspection_groups(plan, current_state, artifact_store, repository_root_path.resolve(), captured_paths)
        if inspection_profile == "shared-read-only"
        else {}
    )
    for record in {str(record["artifact_path"]): record for record in inspection_groups.values()}.values():
        packet_bytes = (canonical_json(record.pop("source_packet")) + "\n").encode()
        packet_path = Path(cast("str", record["artifact_path"])).with_suffix(".source.json")
        _queue_materialized_write(pending_writes, packet_path, packet_bytes, mode=0o444)
        record["source_packet_path"] = str(packet_path)
        record["source_packet_digest"] = digest_bytes(packet_bytes)
        observation_bytes = _json_bytes(record)
        _queue_materialized_write(pending_writes, Path(cast("str", record["artifact_path"])), observation_bytes, mode=0o444)
        record["artifact_digest"] = digest_bytes(observation_bytes)
    raw_duplicate_authorizations = document.get("duplicate_command_authorizations", {})
    if not isinstance(raw_duplicate_authorizations, dict) or any(
        not isinstance(node_id, str)
        or not isinstance(commands, list)
        or any(not isinstance(command, str) or not command.strip() or "\n" in command for command in commands)
        for node_id, commands in raw_duplicate_authorizations.items()
    ):
        msg = "duplicate_command_authorizations must map node IDs to command arrays"
        raise ValueError(msg)
    unknown_authorizations = tuple(sorted(set(raw_duplicate_authorizations) - node_ids))
    if unknown_authorizations:
        msg = "duplicate command authorizations reference unknown nodes: " + ", ".join(unknown_authorizations)
        raise ValueError(msg)
    validator_commands = {command for unit in plan.coalesced_validation_units for command in unit.commands}
    validation_references: list[dict[str, Any]] = []
    for unit in sorted(plan.coalesced_validation_units, key=lambda item: item.node_id):
        identity = _planned_validation_identity(unit)
        identity_bytes = canonical_json(identity).encode()
        digest = digest_bytes(identity_bytes)
        identity_path = artifact_store / f"planned-validation.{digest.removeprefix('sha256:')}.json"
        _queue_materialized_write(pending_writes, identity_path, identity_bytes, mode=0o444)
        validation_references.append(
            {
                "planned_validation_digest": digest,
                "requirement_ids": list(unit.requirement_ids),
                "validation_unit_id": unit.node_id,
                "execution_identity_reference": {"path": str(identity_path), "digest": digest},
                "execution_summary": _validation_identity_summary(identity),
            }
        )
    synthesis_plan_reference = None
    if plan.synthesis_nodes:
        reused_ids = {evidence_id for _requirement, evidence_id in plan.exact_reused_review_evidence}
        reuse_sources = []
        for source in _records(document, "sources"):
            evidence = _load_evidence_source(source, require_normalized=True).evidence
            if evidence.evidence_id in reused_ids:
                reuse_sources.append(source)
        plan_bytes = canonical_json(
            {
                "plan": asdict(plan),
                "source_state": list(source_state),
                "sources": reuse_sources,
                **({"external_metadata_transitions": document["external_metadata_transitions"]} if document.get("external_metadata_transitions") else {}),
            }
        ).encode()
        plan_path = artifact_store / "synthesis-publication-plan.json"
        _queue_materialized_write(pending_writes, plan_path, plan_bytes, mode=0o444)
        synthesis_plan_reference = {"path": str(plan_path), "digest": digest_bytes(plan_bytes)}
    dispatches: list[dict[str, Any]] = []
    snapshot_reference = verify_current_snapshot()
    renderer = materialization_renderer(snapshot_reference)
    snapshot_root = Path(snapshot_reference["path"]).parent if snapshot_reference is not None else None
    frozen_input_digests: set[tuple[str, str]] = set()

    def dispatch_input_digest(path: str) -> str:
        """Retain every observed identity for a frozen input, even if nodes saw different bytes."""
        digest = _file_identity_digest(path)
        if snapshot_root is not None and (input_path := Path(path)).is_relative_to(snapshot_root):
            frozen_input_digests.add((input_path.relative_to(snapshot_root).as_posix(), digest))
        return digest

    instruction_contexts: dict[tuple[str, ...], dict[str, Any]] = {}
    isolation_entries = {
        node.node_id: (preserved_entries or {}).get(node.node_id)
        or {
            "artifact_path": str(artifact_store / f"{node.node_id}.{'validation' if node.mode == 'validation' else 'review'}.md"),
            **{
                field: str(artifact_store / f"{node.node_id}.{suffix}")
                for field, suffix in (
                    ("metadata_path", "evidence.json"),
                    ("worker_input_path", "worker-input.json"),
                    ("worker_execution_path", "execution.json"),
                    ("worker_payload_path", "worker-payload.json"),
                    ("worker_payload_contract_path", "worker-payload-contract.json"),
                )
            },
        }
        for node in plan.actual_worker_nodes
    }
    independent_history = _independent_history_artifacts(plan, publication)
    contracts: dict[str, dict[str, Any]] = {}
    for node in plan.actual_worker_nodes:
        if preserved_entries is not None and node.node_id in preserved_entries:
            if node.mode == "independent-review":
                _independent_execution(preserved_entries[node.node_id]["dispatch"])
            dispatches.append(preserved_entries[node.node_id])
            continue
        compiler_operation = _COMPILER_BY_MODE.get(node.mode)
        if compiler_operation is None:
            msg = f"no deterministic compiler is registered for planned node mode {node.mode}: {node.node_id}"
            raise ValueError(msg)
        location = locations.get(node.node_id, "coordinator" if node.mode == "fix" else "worker")
        paths = isolation_entries[node.node_id]
        worker_payload_path = paths["worker_payload_path"]
        worker_payload_contract_path = Path(paths["worker_payload_contract_path"])
        worker_payload_command_prefix = runtime_command(
            Path(__file__), "persist-worker-payload", "--input", str(worker_payload_contract_path), "--payload-stdin"
        )
        worker_payload_review_command = runtime_command(Path(__file__), "review-worker-payload-write", "--input", str(worker_payload_contract_path))
        context_paths = _required_context_paths(plan, node.requirement_ids) if node.mode == "audit" else ()
        instruction_paths = _applicable_instruction_paths(repository_root_path.resolve(), (*node.coverage, *context_paths), node.instruction_paths)
        if instruction_paths not in instruction_contexts:
            context, instruction_writes = instruction_context(instruction_paths, artifact_store)
            instruction_contexts[instruction_paths] = context
            for path, content in instruction_writes.items():
                _queue_materialized_write(pending_writes, path, content, mode=0o444)
        authorized_duplicates = tuple(sorted(set(raw_duplicate_authorizations.get(node.node_id, ()))))
        if node.mode == "validation" and authorized_duplicates:
            msg = f"duplicate command authorization applies only to review nodes: {node.node_id}"
            raise ValueError(msg)
        unknown_commands = tuple(command for command in authorized_duplicates if command not in validator_commands)
        if unknown_commands:
            msg = f"duplicate command authorization for {node.node_id} is not validator-owned: " + ", ".join(unknown_commands)
            raise ValueError(msg)
        common = {
            "artifact_id": f"artifact://{node.node_id}" + (f"/{execution_attempts[node.node_id]}" if node.node_id in execution_attempts else ""),
            "authorization": authorization,
            "evidence_id": evidence_ids[node.node_id],
            "execution_location": location,
            "execution_profile": plan.execution_profile,
            "fresh_context": location == "worker",
            "command_policy": _materialized_command_policy(plan, node, authorized_duplicates, validation_references),
            "handoff_catalog_digest": dispatch_input_digest(str(catalog_path)),
            "handoff_destinations": handoff_destinations,
            "instruction_digests": [[path, dispatch_input_digest(path)] for path in instruction_paths],
            "instruction_paths": list(instruction_paths),
            "instruction_context": instruction_contexts[instruction_paths],
            "mode": node.mode,
            "selection_reason": "; ".join(node.selection_reasons) or f"planner selected {node.skill_id}",
            "node_id": node.node_id,
            "owned_paths": list(node.coverage),
            "reference_paths": list(node.static_references),
            "repository_root": repository_root,
            "requirement_ids": list(node.requirement_ids),
            "skill_id": node.skill_id,
            "skill_path": node.skill_path,
            "source_state": list(source_state),
            "state_verification_command": state_command,
            "capture_request": plan.capture_request,
            "worker_payload_path": str(worker_payload_path),
            "worker_payload_persistence": {
                "command": worker_payload_command_prefix,
                "input_mode": "stdin",
                "input_path": str(worker_payload_contract_path),
                "operation": "persist-worker-payload",
                "review_command": worker_payload_review_command,
                "publish_command": runtime_command(Path(__file__), "publish-worker-payload", "--input", str(worker_payload_contract_path)),
            },
            "worker_created": location == "worker",
        }
        if (execution_context := current_execution_context()) is not None:
            common["execution_context"] = execution_context
        if snapshot_reference is not None:
            common["runtime_snapshot"] = snapshot_reference
        if node.mode == "synthesis" and path_inventory_reference is not None:
            common["captured_path_inventory_reference"] = path_inventory_reference
        if node.mode == "fix":
            common["fix_observations"] = source_observations(common, worker_payload_contract_path)
        if node.mode in {"audit", "independent-review"}:
            if observations := audit_observations(common, worker_payload_contract_path):
                common["audit_observations"] = observations
                common["source_discovery"] = discovery_context(common, current_state=current_state)
                common["artifact_read_command"] = artifact_command(common)
            common["fresh_context_forbidden_artifacts"] = group_artifacts(
                {
                    *forbidden_artifacts(node.node_id, isolation_entries),
                    *(independent_history if node.mode == "independent-review" else ()),
                    *(path for replacement in (*plan.audit_replacements, *plan.audit_continuations) for path in replacement["forbidden_artifacts"]),
                }
            )
        if document.get("external_metadata_transitions"):
            common["external_metadata_transitions"] = document["external_metadata_transitions"]
        if exclusions := [item for item in plan.review_scope_exclusions if item["catalog_id"] in node.requirement_ids]:
            common["review_scope_exclusions"] = exclusions
        deltas = [item for item in plan.audit_delta_reviews if item["node_id"] == node.node_id]
        if deltas:
            if len(deltas) != 1:
                msg = "delta audit requires exactly one bound coverage context"
                raise ValueError(msg)
            _verify_delta_context(deltas[0], common)
            proof_bytes = canonical_json(deltas[0]).encode()
            proof_path = artifact_store / f"{node.node_id}.coverage-proof.json"
            _queue_materialized_write(pending_writes, proof_path, proof_bytes, mode=0o444)
            common["coverage_reuse"] = coverage_execution_view(deltas[0], {"path": str(proof_path), "digest": digest_bytes(proof_bytes)})
            if location == "coordinator" and needs_fresh_judgment(common):
                msg = "coverage reconciliation requires a fresh worker"
                raise ValueError(msg)
        elif plan.captured_path_inventory and node.mode == "audit" and node.skill_id == "rust-style-hygiene":
            common["coverage_unit_candidates"] = {
                "groups": rust_style_candidates(node.coverage),
                "instructions": (
                    "Inspect each group's actual naming and import contracts. Split or merge groups as needed. "
                    "In coverage_units, assign each finding once and list all dependencies in each group that uses them, including shared policy. "
                    "Omit coverage_units for whole-audit verification when boundaries are uncertain."
                ),
            }
        if node.node_id in inspection_groups:
            # Keep shared observations in one immutable artifact, not every wrapper.
            common["shared_inspection_evidence"] = {
                key: value
                for key, value in inspection_groups[node.node_id].items()
                if key not in {"observations", "member_node_ids", "paths", "producer_node_id"}
            }
        if node.mode == "validation":
            unit = validation_units.get(node.node_id)
            if unit is None:
                msg = f"validation node has no coalesced unit: {node.node_id}"
                raise ValueError(msg)
            if unit.source_state != source_state:
                msg = f"validation unit source state differs from dispatch state: {node.node_id}"
                raise ValueError(msg)
            common["validation_unit"] = json.loads(canonical_json(asdict(unit)))
            common["executor_requirements"] = {"sandbox_permissions": executor_permissions(unit.features)}
            common["timing_prerequisite"] = timing_prerequisite(worker_payload_contract_path, node.node_id, doi=unit.doi_plan is not None)
            common["validation_observations"] = validation_observations(common, worker_payload_contract_path)
            recovery = next(
                (item for item in plan.validation_recoveries if item["node_id"] == node.node_id and tuple(item["source_state"]) == source_state), None
            )
            if recovery is not None:
                recovery_key = "execution_recovery" if recovery["checks_started"] else "launch_recovery"
                common[recovery_key] = {key: recovery[key] for key in ("failure_kind", "reason", "remedy", "environment", "permission_change")}
                if recovery["failure_kind"] == "tool-probe-timeout":
                    workspace = parse_json_object(_probe_snapshot(recovery, "after-workspace.json"))
                    common[recovery_key]["reserved_workspace_digest"] = digest_json(workspace["records"])
            common["payload_schema"] = validation_schema
            common["workspace_policy"] = {
                "allowed_artifacts": [asdict(artifact) for artifact in unit.allowed_artifacts],
                "expected_workspace_effects": list(unit.expected_workspace_effects),
                "isolation_root": unit.isolation_root,
                "requires_isolation": unit.requires_isolation,
                "snapshots_required": unit.needs_workspace_snapshots,
            }
            contract = "compact-validation"
        else:
            common.update(
                {
                    "mode": node.mode,
                    "predecessor_evidence_ids": [
                        *(evidence_ids[predecessor] for predecessor in node.predecessors),
                        *_synthesis_reused_evidence_ids(plan, node.node_id),
                    ],
                    "selection_reason": "; ".join(node.selection_reasons) or f"planner selected {node.skill_id}",
                }
            )
            if node.mode in {"fix", "independent-review"}:
                common["change_target"] = node.change_target
                common["planned_paths"] = list(node.coverage)
            if node.mode == "independent-review":
                missing_bounds = tuple(path for path in node.coverage if path not in line_bounds)
                if missing_bounds:
                    msg = f"independent-review node {node.node_id} lacks captured line bounds: " + ", ".join(missing_bounds)
                    raise ValueError(msg)
                common["planned_path_line_bounds"] = [[path, line_bounds[path]] for path in node.coverage]
                common["adversarial_checks"] = list(_independent_adversarial_checks(node.coverage))
                common["adversarial_check_ids"] = [key for key, label in CHECK_LABELS.items() if label in common["adversarial_checks"]]
                contract = "compact-independent-review"
                common["payload_schema"] = independent_schema
            else:
                common["payload_schema"] = (
                    synthesis_schema if node.mode == "synthesis" else _review_schema_for_coverage(review_schema, node.mode, common.get("coverage_reuse"))
                )
                contract = "compact-review"
            if node.mode == "synthesis":
                common["synthesis_plan_reference"] = synthesis_plan_reference
                common["synthesis_sources"] = [
                    {key: isolation_entries[predecessor][key] for key in ("artifact_path", "metadata_path")} for predecessor in node.predecessors
                ]
                common["synthesis_examples"] = _synthesis_examples(common)
        if node.mode in {"audit", "independent-review"} and common["owned_paths"]:
            if context := common.get("coverage_reuse"):
                inherited_context = {
                    repository_root_path / path for unit in context["units"] if unit["disposition"] == "reused" for path in unit["dependency_paths"]
                }
                pending_context = {
                    repository_root_path / path for unit in context["units"] if unit["disposition"] != "reused" for path in unit["dependency_paths"]
                }
                context_paths = tuple(path for path in context_paths if repository_root_path / path not in inherited_context - pending_context)
            common["required_read_paths"] = sorted(
                {node.skill_path, *instruction_paths, *node.static_references, *(str(repository_root_path / path) for path in context_paths)}
            )
            common["provenance_examples"] = _worker_provenance_examples(common, line_bounds)
            # Source context retains captured path types and source-read provenance;
            # it is not a planner-owned runtime file (and may be a symlink/gitlink).
            runtime_paths = {node.skill_path, *instruction_paths, *node.static_references, str(common["payload_schema"]["path"])}
            if node.mode == "independent-review":
                runtime_paths.add(str(_SCHEMA_ROOT.parent / "typed-results.md"))
            if binding := frozen_user_instruction():
                runtime_paths.add(binding["resolved_path"])
            if shared := common.get("shared_inspection_evidence"):
                runtime_paths.update((shared["source_packet_path"], shared["artifact_path"]))
            common["runtime_input_digests"] = [
                [path, digest_bytes(pending_writes[Path(path)][0]) if Path(path) in pending_writes else user_read_identity(path) or dispatch_input_digest(path)]
                for path in sorted(runtime_paths)
            ]
            # These files are written atomically below; their exact bytes are bound
            # during compilation, after the publication contract verifies dispatch.
            common["protocol_input_paths"] = [
                str(artifact_store / f"{node.node_id}.worker-input.json"),
                str(artifact_store / f"{node.node_id}.execution.json"),
                str(worker_payload_contract_path),
            ]
        contracts[node.node_id] = {
            **({"coverage_reuse": common["coverage_reuse"]} if "coverage_reuse" in common else {}),
            "mode": node.mode,
            "node_id": node.node_id,
            "owned_paths": list(node.coverage),
            "result_contract": contract,
            "schema_version": 1,
            "worker_payload_path": str(worker_payload_path),
        }
        entry = {
            **paths,
            "compiler_operation": compiler_operation,
            "dispatch": common,
            "journal_operation": "journal-append",
            "node_id": node.node_id,
            "result_contract": contract,
            "worker_prompt": _worker_prompt(contract, common),
        }
        dispatches.append(entry)

    # Finish allocating every proof destination before authorizing any validator writes.
    retained = _dispatch_evidence_paths(plan, {entry["node_id"]: entry for entry in dispatches})
    retained.update(map(str, pending_writes))
    if publication is not None:
        publication.reserve(retained, Path(repository_root))
    retained.update(plan.retained_review_paths)
    if operation_output_path is not None:
        result = operation_output_path.absolute()
        retained.update((str(result), str(result.with_suffix(".launch.json"))))
    ownership = plan_validation_outputs(validation_units, Path(repository_root), retained=retained)
    if conflicts := sorted({problem for errors in ownership.blockers.values() for problem in errors}):
        raise ValueError("; ".join(conflicts))
    # Seal the same grants in worker inputs and launches. Archived log links may rotate later.
    for reference in validation_references:
        reference["output_paths"] = list(ownership.grants[reference["validation_unit_id"]])
    reserved: dict[str, set[str]] = {}
    for entry in dispatches:
        store = report_path_key(Path(entry["worker_payload_path"]).parent)
        reserved.setdefault(store, set()).update(_review_prefixes(entry["node_id"]))
    for grants in ownership.grants.values():
        for output in grants:
            destination = Path(output).resolve()
            if destination.name.casefold().startswith(tuple(reserved.get(report_path_key(destination.parent), ()))):
                msg = f"Output {output} would overwrite retained review evidence. Choose a distinct path."
                raise ValueError(msg)
    for entry in dispatches:
        node_id = entry["node_id"]
        if node_id not in contracts:
            continue
        common = entry["dispatch"]
        if node_id in validation_units and validation_units[node_id].doi_plan is None:
            common["timing_prerequisite"]["write_paths"] = ownership.grants[node_id]
        worker_input_path = Path(entry["worker_input_path"])
        worker_payload_contract_path = Path(entry["worker_payload_contract_path"])
        persistence_contract = contracts[node_id]
        bind_execution_instructions(entry, renderer=renderer)
        worker_input_bytes = _json_bytes(entry)
        persistence_contract["compiler_preflight"] = {"worker_input_path": str(worker_input_path), "digest": digest_bytes(worker_input_bytes)}
        _queue_materialized_write(pending_writes, worker_payload_contract_path, _json_bytes(persistence_contract), mode=0o444)
        _queue_materialized_write(pending_writes, worker_input_path, worker_input_bytes, mode=0o444)
        _queue_materialized_write(pending_writes, Path(entry["worker_execution_path"]), execution_view_bytes(entry, worker_input_bytes), mode=0o444)
    output: dict[str, Any] = {"dispatches": dispatches, "plan_digest": graph_plan_digest(plan), "schema_version": 1, "source_state": list(source_state)}
    if path_inventory_reference is not None:
        output["captured_path_inventory_reference"] = path_inventory_reference
    instruction_demand = read_demand([entry["dispatch"]["instruction_paths"] for entry in dispatches])
    output["instruction_preflight"] = instruction_preflight(instruction_demand)
    worker_input_size = worker_execution_size = 0
    for entry in dispatches:
        input_path = Path(entry["worker_input_path"])
        if input_path in pending_writes:
            worker_input_size += len(pending_writes[input_path][0])
            worker_execution_size += len(pending_writes[Path(entry["worker_execution_path"])][0])
        else:
            # Preserved entries were materialized by a previous batch.
            content = _json_bytes(entry)
            worker_input_size += len(content)
            worker_execution_size += len(execution_view_bytes(entry, content))
    waves = None
    if "concurrent_worker_limit" in document:
        scheduling = _scheduling_nodes(
            plan.actual_worker_nodes, plan.pre_review_validation_nodes, independent_review_after_audits=plan.independent_review_after_audits
        )
        waves = projected_waves((asdict(node) for node in scheduling), document["concurrent_worker_limit"])
    output["telemetry"] = {
        "instruction_demand": instruction_demand,
        "protocol_read_demand": read_demand(
            [
                sorted({entry["dispatch"]["skill_path"], *entry["dispatch"]["reference_paths"]} - set(entry["dispatch"]["instruction_paths"]))
                for entry in dispatches
            ],
            strict=False,
        ),
        "worker_input_bytes": worker_input_size,
        "worker_prompt_bytes": sum(len(entry["worker_prompt"].encode()) for entry in dispatches),
        "worker_execution_bytes": worker_execution_size,
        "shared_source_packets": len({str(record["artifact_path"]) for record in inspection_groups.values()}),
        "publication_invocations_per_worker": 1,
        "nodes": len(dispatches),
        "nodes_by_mode": dict(Counter(node.mode for node in plan.actual_worker_nodes)),
        "source_demand": source_demand([asdict(node) for node in plan.actual_worker_nodes], repository_root_path.resolve()),
        "concurrent_worker_limit": document.get("concurrent_worker_limit"),
        "projected_waves": waves,
        "observed_worker_reads": None,
        "observed_review_seconds": None,
        "measurement_scope": (
            "Serialized context and planned demand; waves assume equal durations and serialize validation/fixes. Unknown observations remain null."
        ),
    }
    output["dispatch_set_digest"] = digest_json(output)
    if interleaved is not None:
        fingerprints = interleaved.capture["repository_path_fingerprints"]
        rebound_inputs = {str(repository_root_path / path): GitPathIdentity.parse(fingerprints[path]) for path in interleaved.guidance}
        for entry in dispatches:
            dispatch = entry["dispatch"]
            for path in rebound_inputs.keys() & set(dispatch["instruction_paths"]):
                _verify_guidance_binding(dispatch, path, rebound_inputs[path], pending=pending_writes)
    if snapshot_reference is not None:
        manifest = verify_snapshot(snapshot_reference)
        if mismatches := frozen_input_digests.difference(manifest.files):
            msg = f"dispatch input differs from frozen runtime: {min(mismatches)[0]}"
            raise ValueError(msg)
    if operation_output_path is not None:
        if interleaved is not None:
            verify_live_source(interleaved.capture)
        _publish_materialization_with_result(artifact_store, pending_writes, operation_output_path, output, cli)
    elif interleaved is not None:
        _publish_materialized_writes(artifact_store, pending_writes, before_publish=lambda: verify_live_source(interleaved.capture))
    elif publication is not None and publication.before_publish is not None:
        _publish_materialized_writes(artifact_store, pending_writes, before_publish=publication.before_publish)
    else:
        _publish_materialized_writes(artifact_store, pending_writes)
    return output


def _epoch_scoped_plan(plan: GraphPlan, epoch: int, *, suffix: str = "") -> GraphPlan:
    """Give every executable identity a repair-epoch namespace."""
    prefix = f"repair-epoch-{epoch:03d}{suffix}-"
    node_ids = {node.node_id: prefix + node.node_id for node in plan.actual_worker_nodes}

    def mapped(node_id: str | None) -> str | None:
        """Translate a node ID into the epoch namespace while preserving absent or unmapped IDs."""
        return node_ids.get(node_id, node_id) if node_id is not None else None

    nodes = tuple(
        replace(
            node,
            node_id=node_ids[node.node_id],
            predecessors=tuple(node_ids[predecessor] for predecessor in node.predecessors),
            synthesis_dependency=mapped(node.synthesis_dependency),
        )
        for node in plan.actual_worker_nodes
    )
    units = tuple(replace(unit, node_id=node_ids[unit.node_id]) for unit in plan.coalesced_validation_units)
    return replace(
        plan,
        audit_delta_reviews=tuple({**item, "node_id": node_ids[item["node_id"]]} for item in plan.audit_delta_reviews),
        actual_worker_nodes=nodes,
        coalesced_validation_units=units,
        current_epoch_node_ids=tuple(node_ids[node_id] for node_id in plan.current_epoch_node_ids),
        execution_epochs=tuple(replace(item, node_ids=tuple(node_ids[node_id] for node_id in item.node_ids)) for item in plan.execution_epochs),
        requirement_to_node=tuple((requirement_id, node_ids[node_id]) for requirement_id, node_id in plan.requirement_to_node),
        selected_validation_units=tuple(node_ids[node_id] for node_id in plan.selected_validation_units),
        pre_review_validation_nodes=tuple(node_ids[node_id] for node_id in plan.pre_review_validation_nodes),
        synthesis_nodes=tuple(node_ids[node_id] for node_id in plan.synthesis_nodes),
        validation_evidence_mapping=tuple(
            replace(mapping, validation_unit_id=node_ids[mapping.validation_unit_id]) for mapping in plan.validation_evidence_mapping
        ),
        routing_decisions=tuple(replace(decision, synthesis_dependency=mapped(decision.synthesis_dependency)) for decision in plan.routing_decisions),
    )


def _capture_path_fingerprints(capture: dict[str, Any]) -> dict[str, str]:
    """Verify a current capture before using its per-path identities for a repair."""
    return dict(source_snapshot(capture).repository_path_fingerprints)


def _observed_mutation_paths(
    document: dict[str, Any], previous: dict[str, Any], current: dict[str, Any], interleaved: InterleavedRepairTransition | None = None
) -> tuple[str, ...]:
    """Derive the changed source paths from verified captures at the same Git boundary."""
    previous_state = _capture_fingerprints(previous)
    if previous_state != _current_metadata_state(document):
        msg = "previous_capture must match the immediately prior plan source_state"
        raise ValueError(msg)
    for field in ("repository_root", "capture_mode", "base_ref", "merge_base", "requested_paths", "head", "branch"):
        if previous.get(field) != current.get(field):
            msg = f"mutation captures differ in {field}; repair epochs cannot change capture boundaries or Git state"
            raise ValueError(msg)
    old_index = _required_text(previous, "index_fingerprint")
    new_index = _required_text(current, "index_fingerprint")
    if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in (old_index, new_index)):
        msg = "mutation captures require SHA-256 index_fingerprint identities"
        raise ValueError(msg)
    if old_index != new_index and interleaved is None:
        msg = "repair epoch mutated the Git index; for attributed interleaved maintainer staging, supply interleaved_staging with the two actual captures"
        raise ValueError(msg)
    before = _capture_path_fingerprints(previous)
    after = _capture_path_fingerprints(current)
    changed = tuple(sorted(changed_identity_keys(before, after)))
    captured = set(_text_list(previous, "captured_scope_paths")) | set(_text_list(current, "captured_scope_paths"))
    if not set(changed) <= captured:
        msg = "repair changed paths outside both captured scopes: " + ", ".join(sorted(set(changed) - captured))
        raise ValueError(msg)
    return changed


def _mutation_path_delta(
    document: dict[str, Any], previous: dict[str, Any], current: dict[str, Any], interleaved: InterleavedRepairTransition | None = None
) -> tuple[str, ...]:
    """Reconcile paths declared for a repair epoch with the observed changes."""
    changed = _observed_mutation_paths(document, previous, current, interleaved)
    declared = _normalized_repository_paths(_text_list(document, "changed_paths", required=True), label="changed_paths")
    if set(declared) != set(changed):
        msg = "changed_paths differs from the immediately prior capture delta: " + ", ".join(changed)
        raise ValueError(msg)
    return changed


def _unique_mutation_sources(sources: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
    """Merge path aliases without discarding explicit evidence-kind constraints."""
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for source in sources:
        key = _source_path_pair(source)
        previous = unique.get(key, {})
        kinds = {item["kind"] for item in (previous, source) if item.get("kind") is not None}
        if len(kinds) > 1:
            msg = f"mutation sources contain contradictory kinds: {key}"
            raise ValueError(msg)
        unique[key] = {"artifact_path": key[0], "metadata_path": key[1], **({"kind": next(iter(kinds), None)} if kinds else {})}
    return tuple(unique.values())


def _journal_snapshot(
    journal: Path, plan: GraphPlan, state: tuple[str, str, str], *, already_locked: bool = False, inflight_error: str | None = None
) -> tuple[tuple[dict[str, Any], ...], dict[str, str], str | None]:
    """Wait for an in-progress publication or rollback before selecting evidence."""
    with nullcontext() if already_locked else exclusive_regular_lock(journal_lock_path(journal)):
        events, statuses, head = read_execution_journal(journal, plan=plan, source_state=state)
    if inflight_error is not None and "in-flight" in statuses.values():
        raise ValueError(inflight_error)
    return events, statuses, head


def _mutation_evidence_sources(
    document: dict[str, Any], plan: GraphPlan, *, include_blocked: bool = False, journal_locked: bool = False
) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]], str | None]:
    """Return verified historical evidence and the journal head used to select it."""
    if ("journal_path" in document) != ("dispatches_path" in document):
        msg = "repair history requires journal_path and dispatches_path together"
        raise EvaluationBoundaryError(RejectionKind.MISSING_INPUT, msg)
    journal_head = None
    if document.get("journal_path") and document.get("dispatches_path"):
        state = _state(document, "source_state")
        events, _, journal_head = _journal_snapshot(
            Path(document["journal_path"]), plan, state, already_locked=journal_locked, inflight_error="repair transition requires quiescent execution"
        )
        entries = _dispatches_by_node(read_json_object(Path(document["dispatches_path"])), plan=plan, source_state=state)
        accepted = _accepted_journal_sources(plan, state, events, entries, include_blocked=include_blocked, check_current_inputs=False).sources
        document = {**document, "sources": [*_records(document, "sources"), *accepted.values()]}
    by_id = {node.node_id: node for node in plan.actual_worker_nodes}
    result: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    reused_ids = {evidence_id for _, evidence_id in plan.exact_reused_review_evidence}
    for source in _unique_mutation_sources(_evidence_sources(document, plan, check_current_inputs=False)):
        loaded = _load_evidence_source(source, require_normalized=True)
        evidence = loaded.evidence
        normalized = loaded.to_document()
        node = by_id.get(evidence.node_id)
        if (node is None and evidence.evidence_id not in reused_ids) or evidence.node_id in result:
            msg = f"mutation sources contain an unknown or duplicate node: {evidence.node_id}"
            raise ValueError(msg)
        if node is not None:
            _verified_journal_evidence(source, plan=plan, node=node, source_state=_state(document, "source_state"), loaded=loaded)
        elif isinstance(loaded, LoadedReviewSource):
            blockers = review_source_state_blockers(plan, loaded.expectation, loaded.evidence, _state(document, "source_state"))
            if blockers:
                msg = "prior reused audit is not valid for the preceding capture: " + "; ".join(blockers)
                raise ValueError(msg)
        if normalized is None:
            msg = f"mutation source lacks normalized evidence: {evidence.node_id}"
            raise ValueError(msg)
        result[evidence.node_id] = (source, _record_document(normalized))
    return result, journal_head


def _mutation_invalidated_nodes(
    plan: GraphPlan, replacement: GraphPlan, changed_paths: tuple[str, ...], repository_root: Path, sources: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> tuple[str, ...]:
    """Invalidate path owners, inspected dependencies, and their downstream nodes."""
    changed = set(changed_paths)
    units = {unit.node_id: unit for unit in plan.coalesced_validation_units}
    roots: set[str] = set()
    for node in plan.actual_worker_nodes:
        paths = set(units[node.node_id].captured_paths if node.node_id in units else node.coverage)
        for raw in (node.skill_path, *node.instruction_paths, *node.static_references):
            path = Path(raw)
            if not path.is_absolute():
                paths.add(raw)
            elif path.is_relative_to(repository_root):
                paths.add(path.relative_to(repository_root).as_posix())
        if node.node_id in sources:
            _source, record = sources[node.node_id]
            for raw in (*_text_list(record, "files_inspected"), *_text_list(record, "nearby_contract_owners")):
                path = Path(raw)
                paths.add(path.relative_to(repository_root).as_posix() if path.is_absolute() and path.is_relative_to(repository_root) else raw)
        replacements = tuple(
            candidate
            for candidate in replacement.actual_worker_nodes
            if candidate.skill_id == node.skill_id and candidate.mode == node.mode and set(candidate.requirement_ids).intersection(node.requirement_ids)
        )
        routing_changed = node.mode == "audit" and not any(
            (candidate.coverage, candidate.skill_digest, candidate.reference_digests, candidate.instruction_paths)
            == (node.coverage, node.skill_digest, node.reference_digests, node.instruction_paths)
            for candidate in replacements
        )
        instruction_changed = any(
            Path(path).name == "AGENTS.md" and any(Path(owned).is_relative_to(Path(path).parent) for owned in node.coverage) for path in changed
        )
        if changed & paths or instruction_changed or routing_changed or node.mode in {"fix", "revalidation"}:
            roots.add(node.node_id)
    affected = set(roots)
    while True:
        expanded = affected | {node.node_id for node in plan.actual_worker_nodes if affected.intersection(node.predecessors)}
        if expanded == affected:
            break
        affected = expanded
    return tuple(node.node_id for node in plan.actual_worker_nodes if node.node_id in affected)


def _expire_mutation_reuse(planning_input: dict[str, Any]) -> None:
    """A new global source triple cannot inherit old exact-reuse assertions."""
    for field in ("routing_overrides", "routing_decisions"):
        records = []
        for record in _records(planning_input, field):
            updated = dict(record)
            if updated.get("disposition") == "exact-evidence-reused":
                updated.update({"disposition": "selected", "reason": "recaptured source state requires fresh verification"})
                updated.pop("evidence_id", None)
            records.append(updated)
        if field in planning_input:
            planning_input[field] = records
    planning_input["validation_requirements"] = [{**record, "evidence_id": None} for record in _records(planning_input, "validation_requirements")]


def _compact_reuse_overrides(plan: GraphPlan, reused_requirements: dict[str, str]) -> list[dict[str, Any]]:
    """Preserve routing choices in schema-valid JSON while replacing audited leaves."""
    overrides = []
    for decision in plan.routing_decisions:
        if decision.requirement_id in reused_requirements:
            decision = replace(decision, disposition="exact-evidence-reused", evidence_id=reused_requirements[decision.requirement_id])
        overrides.append({key: value for key, value in asdict(decision).items() if key in _COMPACT_ROUTING_OVERRIDE_FIELDS and value is not None})
    return json.loads(canonical_json(overrides))


def _audit_reuse_blocker(record: dict[str, Any], *, invalidated: bool) -> tuple[str, str] | None:
    """Return the reason an audit cannot be reused, or None when it passes these eligibility checks."""
    if record.get("mode") != "audit" or record.get("status") not in {"completed", "no-findings"}:
        return "ineligible-evidence", "Only completed audit leaves can be reused across captures."
    if record.get("scope_limitations"):
        return "coverage-limitations", "The audit declares incomplete owned-path coverage."
    if record.get("limitations"):
        return "unclassified-limitations", "Free-text caveats cannot prove independence from changed inputs or prior validation."
    if record.get("unresolved_uncertainties"):
        return "unresolved-uncertainty", "The audit declares unresolved semantic or dependency uncertainty."
    return ("invalidated-inputs", "Owned inputs, routing, or a predecessor changed.") if invalidated else None


def _failed_validation_limits(record: dict[str, Any]) -> tuple[str, str] | None:
    """Retain actual failures as owning dispositions after assessing source deltas."""
    failed = [_required_text(limit, "requirement_id") for limit in _records(record, "validation_limits") if limit["status"] == "failed"]
    return ("validation-evidence-failed", "Recheck the owning contract for failed requirements: " + ", ".join(failed)) if failed else None


def _carry_forward_audits(  # noqa: C901, PLR0912, PLR0913, PLR0915 - preserve provenance and report every reuse rejection.
    document: dict[str, Any],
    old_plan: GraphPlan,
    candidate_plan: GraphPlan,
    planning_input: dict[str, Any],
    *,
    invalidated: tuple[str, ...],
    sources: dict[str, tuple[dict[str, Any], dict[str, Any]]],
    observed_metadata_transition: MetadataTransition | None = None,
) -> tuple[GraphPlan, list[dict[str, Any]]]:
    """Convert only proven unchanged leaves into non-executable routed reuse."""
    decisions: dict[str, dict[str, Any]] = {
        node.node_id: {"node_id": node.node_id, "disposition": "not-reused", "reason_code": "missing-evidence", "reason": "No accepted source was supplied."}
        for node in old_plan.actual_worker_nodes
    }

    def decision(node_id: str, code: str, reason: str) -> None:
        """Record the node's reuse decision, reason code, and explanation in the continuation result."""
        decisions[node_id] = {"node_id": node_id, "disposition": "reused" if code == "verified" else "not-reused", "reason_code": code, "reason": reason}

    previous, current = document["previous_capture"], document["new_capture"]
    target = source_snapshot(current)
    snapshots = {item.source_state: item for item in old_plan.reuse_source_snapshots}
    for item in _records(document, "external_metadata_transitions"):
        transition = metadata_transition(item)
        snapshots.update({transition.before.source_state: transition.before, transition.after.source_state: transition.after})
    origin = source_snapshot(previous)
    snapshots[origin.source_state] = origin
    snapshots[target.source_state] = target
    root = Path(target.repository_root)
    transitions: list[AuditReuseTransition] = []
    records: list[tuple[ReviewEvidenceExpectation, ReviewEvidence]] = []
    reused_requirements: dict[str, str] = {}
    for node_id, (source, record) in sources.items():
        blocker = _audit_reuse_blocker(record, invalidated=node_id in invalidated)
        if blocker is not None:
            decision(node_id, *blocker)
            continue
        bound_source = _load_evidence_source(source, require_normalized=True)
        if not isinstance(bound_source, LoadedReviewSource):
            decision(node_id, "ineligible-evidence", "The source is not typed review evidence.")
            continue
        expectation, evidence = bound_source.expectation, bound_source.evidence
        inputs = expectation.audit_input_identity
        origin = snapshots.get(expectation.source_state)
        if inputs is None or origin is None or evidence.predecessor_evidence_ids or expectation.execution_profile != candidate_plan.execution_profile:
            decision(node_id, "unproven-inputs", "Bound origin/inputs, predecessor independence, or the execution profile do not permit reuse.")
            continue
        candidates = tuple(
            node
            for node in candidate_plan.actual_worker_nodes
            if node.mode == "audit"
            and not node.predecessors
            and node.requirement_ids == evidence.requirement_ids
            and (node.skill_id, node.skill_path, node.skill_digest, node.reference_digests, node.coverage)
            == (evidence.skill_id, evidence.skill_path, evidence.skill_digest, evidence.reference_digests, inputs.owned_paths)
        )
        if len(candidates) != 1:
            decision(node_id, "routing-identity-changed", "No unique unchanged audit leaf owns the same requirements and inputs.")
            continue
        candidate = candidates[0]
        if missing := _missing_context_reads(candidate_plan, candidate.requirement_ids, inputs, root):
            decision(node_id, "required-context-changed", "New required context lacks accepted read evidence: " + ", ".join(missing))
            continue
        instructions = _applicable_instruction_paths(
            root, (*candidate.coverage, *_required_context_paths(candidate_plan, candidate.requirement_ids)), candidate.instruction_paths
        )
        transition = AuditReuseTransition(
            evidence_id=evidence.evidence_id,
            source_state=expectation.source_state,
            target_state=target.source_state,
            artifact_digest=evidence.raw_result_digest,
            artifact_path=str(Path(_required_text(source, "artifact_path")).resolve()),
            metadata_path=str(Path(_required_text(source, "metadata_path")).resolve()),
            instruction_digests=tuple((path, _file_identity_digest(path)) for path in instructions),
            metadata_transitions=_metadata_chain_from(document, origin.source_state),
        )
        metadata_blockers = intervening_metadata_blockers(record, transition.metadata_transitions)
        if metadata_blockers:
            decision(node_id, "metadata-dependencies-changed", canonical_json(metadata_blockers))
            continue
        try:
            verify_reuse_inputs(origin, target, inputs, transition)
        except ValueError as error:
            # Incomplete/changed inputs are ordinary fresh review work, not reuse.
            decision(node_id, "input-proof-failed", str(error))
            if isinstance(error, ReuseInputError):
                decisions[node_id]["rejected_inputs"] = error.rejected_inputs
            continue
        if failed := _failed_validation_limits(record):
            decision(node_id, *failed)
            continue
        reconciliation = _validation_reconciliation(
            replace(candidate_plan, audit_reuse_transitions=(transition,), reuse_source_snapshots=(origin, target)), [record]
        )
        if reconciliation["blockers"]:
            decision(node_id, "validation-requirements-changed", "; ".join(reconciliation["blockers"]))
            continue
        decision(node_id, "verified", "Complete audit inputs and dependencies are unchanged.")
        transitions.append(transition)
        records.append((expectation, evidence))
        reused_requirements.update(dict.fromkeys(evidence.requirement_ids, evidence.evidence_id))
    if not transitions:
        return candidate_plan, list(decisions.values())
    planning_input.pop("routing_decisions", None)
    planning_input["routing_overrides"] = _compact_reuse_overrides(candidate_plan, reused_requirements)
    require_schema(planning_input, PLANNING_SCHEMA)
    routed = plan_from_document(
        planning_input,
        catalog_path=Path(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)),
        skill_roots=_continuation_skill_roots(old_plan),
        repository_root=root,
        delivery_profile=old_plan.delivery_profile,
        observed_metadata_transition=observed_metadata_transition,
    )
    needed_states = {state for transition in transitions for state in (transition.source_state, transition.target_state)}
    routed = replace(
        routed,
        audit_reuse_transitions=tuple(sorted(transitions, key=lambda item: item.evidence_id)),
        reuse_source_snapshots=tuple(snapshots[state] for state in sorted(needed_states)),
    )
    for expectation, evidence in records:
        blockers = review_source_state_blockers(routed, expectation, evidence, target.source_state)
        if blockers:
            msg = "rerouted audit reuse is inconsistent: " + "; ".join(blockers)
            raise ValueError(msg)
    return routed, list(decisions.values())


def _check_coverage_proof(proof: dict[str, Any]) -> None:
    """Check the inline evidence shape before replay against retained artifacts."""
    if "proof_reference" in proof:
        msg = "coverage proof artifact must contain a complete inline proof object"
        raise ValueError(msg)
    required_fields = {
        "node_id": str,
        "evidence_id": str,
        "artifact_path": str,
        "metadata_path": str,
        "artifact_digest": str,
        "origin": dict,
        "target": dict,
        "units": list,
        "original_findings": list,
        "original_validation_requirements": list,
        "original_handoffs": list,
        "instruction_digests": list,
        "metadata_transitions": list,
    }
    required_fields.update({field: dict for field in ("original_audit_context", "original_git_context", "partial_audit") if field in proof})
    for field, expected_type in required_fields.items():
        if field not in proof:
            msg = f"coverage proof {field} is required"
            raise ValueError(msg)
        if not isinstance(proof.get(field), expected_type):
            msg = f"coverage proof {field} must be a {expected_type.__name__}"
            raise TypeError(msg)
    node_id = _required_text(proof, "node_id")
    for field in ("evidence_id", "artifact_path", "metadata_path"):
        _required_text(proof, field)
    parse_sha256_digest(proof["artifact_digest"], "artifact_digest")
    try:
        source_snapshot(proof["origin"])
        source_snapshot(proof["target"])
    except ValueError as error:
        msg = f"coverage proof snapshots cannot support verified unit decisions: {error}"
        raise ValueError(msg) from error
    _string_pairs(proof, "instruction_digests")
    for transition in _records(proof, "metadata_transitions"):
        metadata_transition(transition)
    _check_coverage_history(proof, node_id)


def _check_coverage_history(proof: dict[str, Any], node_id: str) -> None:
    """Require usable inherited findings, obligations, and partition decisions."""
    for _ordinal, finding in _finding_records({"findings": proof["original_findings"]}, node_id):
        _required_text(finding, "finding_id")
    _validation_records({"validation_requirements": proof["original_validation_requirements"]})
    for _ordinal, handoff in _handoff_records({"handoffs": proof["original_handoffs"]}, node_id):
        _required_text(handoff, "handoff_id")
    units = _records(proof, "units")
    for unit in units:
        _check_delta_unit(unit)
    paths = tuple(path for unit in units for path in unit["owned_paths"])
    if not units:
        msg = "coverage proof must contain at least one unit"
        raise ValueError(msg)
    try:
        validate_coverage_units({"coverage_units": list(units), "findings": proof["original_findings"]}, paths)
    except ValueError as error:
        msg = f"coverage proof differs from verified unit decisions: {error}"
        raise ValueError(msg) from error
    if "partial_audit" in proof:
        scope_exclusions(proof["partial_audit"].get("review_scope_exclusions"))
    if _records(proof, "validation_reassessment"):
        try:
            verify_reassessment_candidates(proof, repository_root=proof["target"]["repository_root"])
        except (KeyError, TypeError, AttributeError) as error:
            msg = "coverage proof validation_reassessment requires complete execution identities"
            raise ValueError(msg) from error


def _check_delta_unit(unit: dict[str, Any]) -> None:
    """Require the partition fields used to project and replay an inherited judgment."""
    _required_text(unit, "unit_id")
    _text_list(unit, "owned_paths", required=True)
    if "dependency_paths" not in unit or not isinstance(unit.get("dependency_uncertainty"), str):
        msg = "coverage proof unit requires dependency_paths and dependency_uncertainty"
        raise ValueError(msg)
    _text_list(unit, "dependency_paths")
    indices = unit.get("finding_indices")
    if not isinstance(indices, list) or any(type(index) is not int or index < 1 for index in indices):
        msg = "coverage proof finding_indices must be one-based indices"
        raise ValueError(msg)
    if unit.get("disposition") not in ("reused", "recheck", "instruction-review"):
        msg = "coverage proof unit must contain a known disposition"
        raise ValueError(msg)
    for delta in _records(unit, "input_deltas"):
        _required_text(delta, "path")
        if any(not isinstance(delta.get(field), str) for field in ("before", "after")):
            msg = "coverage proof input_deltas require before and after text"
            raise ValueError(msg)


def _coverage_proof(context: dict[str, Any]) -> dict[str, Any]:
    """Load a digest-bound full proof and reject a divergent worker projection."""
    reference = context.get("proof_reference")
    if not isinstance(reference, dict) or set(reference) != {"path", "digest"}:
        msg = "coverage proof reference requires only path and digest"
        raise ValueError(msg)
    path = Path(_required_text(reference, "path"))
    if not path.is_absolute():
        msg = "coverage proof reference requires an absolute artifact path"
        raise ValueError(msg)
    content = _read_regular_file_no_follow(path)
    if digest_bytes(content) != _required_text(reference, "digest"):
        msg = "coverage proof digest differs from its bound execution view"
        raise ValueError(msg)
    proof = parse_json_object(content)
    _check_coverage_proof(proof)
    try:
        expected = coverage_execution_view(proof, reference)
    except (KeyError, TypeError, AttributeError) as error:
        msg = "coverage proof artifact lacks complete execution context"
        raise ValueError(msg) from error
    if {key: value for key, value in context.items() if key not in {"instruction_reconciliations", "validation_reassessments"}} != expected:
        msg = "coverage execution view differs from original immutable findings or verified unit decisions"
        raise ValueError(msg)
    return proof


def _verify_delta_requirements(context: dict[str, Any], dispatch: dict[str, Any]) -> None:
    """Bind reassessment to the source proof and the current dispatched validator."""
    if not context.get("validation_reassessment"):
        return
    origin, target = source_snapshot(context["origin"]), source_snapshot(context["target"])
    verify_reassessment_candidates(context, repository_root=target.repository_root)
    for candidate in context.get("validation_reassessment", []):
        before, after = candidate["original_execution_identity"], candidate["replacement_execution_identity"]
        if (before["source_state"], before["captured_paths"], after["source_state"], after["captured_paths"]) != (
            list(origin.source_state),
            list(origin.captured_scope_paths),
            list(target.source_state),
            list(target.captured_scope_paths),
        ):
            msg = "validation reassessment differs from its captured source identities"
            raise ValueError(msg)
        if "command_policy" in dispatch:
            current = [
                item for item in _records(dispatch["command_policy"], "planned_validation_units") if candidate["requirement_id"] in item["requirement_ids"]
            ]
            if len(current) != 1 or current[0]["planned_validation_digest"] != candidate["replacement_planned_validation_digest"]:
                msg = "validation reassessment differs from the current dispatched requirement"
                raise ValueError(msg)


def _verify_delta_context(context: dict[str, Any], dispatch: dict[str, Any]) -> None:
    """Replay the original immutable partition proof at materialization and acceptance."""
    if dispatch.get("mode") != "audit":
        msg = "delta coverage applies only to audit mode"
        raise ValueError(msg)
    origin, target = source_snapshot(context["origin"]), source_snapshot(context["target"])
    _verify_delta_requirements(context, dispatch)
    if target.source_state != _state(dispatch, "source_state"):
        msg = "delta coverage target differs from the dispatched source state"
        raise ValueError(msg)
    bound_source = _load_evidence_source(context, require_normalized=True)
    record = bound_source.to_document()
    if not isinstance(bound_source, LoadedReviewSource) or bound_source.expectation.audit_input_identity is None or record is None:
        msg = "delta coverage requires compiler-bound audit input identities"
        raise ValueError(msg)
    inputs = bound_source.expectation.audit_input_identity
    expectation, evidence = bound_source.expectation, bound_source.evidence
    partial = context.get("partial_audit")
    if not partial and (_audit_reuse_blocker(record, invalidated=False) is not None or _failed_validation_limits(record) is not None):
        msg = "delta coverage origin must have complete verified coverage without unresolved limitations"
        raise ValueError(msg)
    exclusions = scope_exclusions(partial["review_scope_exclusions"]) if partial else ()
    excluded = excluded_paths(exclusions, evidence.requirement_ids)
    if (
        origin.source_state,
        tuple(path for path in inputs.owned_paths if path not in excluded),
        evidence.skill_id,
        evidence.skill_path,
        evidence.requirement_ids,
    ) != (expectation.source_state, _text_list(dispatch, "owned_paths"), dispatch["skill_id"], dispatch["skill_path"], _text_list(dispatch, "requirement_ids")):
        msg = "delta coverage changes original routing, ownership, or source identity"
        raise ValueError(msg)
    transition = AuditReuseTransition(
        evidence.evidence_id,
        origin.source_state,
        target.source_state,
        evidence.raw_result_digest,
        context["artifact_path"],
        context["metadata_path"],
        _string_pairs(context, "instruction_digests"),
        tuple(metadata_transition(item) for item in _records(context, "metadata_transitions")),
    )
    retained_after = {delta["path"]: delta["after"] for unit in context["units"] for delta in unit.get("input_deltas", [])}
    if partial:
        if origin != target or transition.metadata_transitions:
            msg = "partial audit continuation requires identical captured inputs"
            raise ValueError(msg)
        _validate_continuation_exclusions(exclusions, inputs, evidence)
        decisions = partial_coverage_units(record, inputs.owned_paths, excluded)
        completed = tuple(sorted(set(inputs.inspected_paths) | set(inputs.inherited_paths)))
        verify_reuse_inputs(origin, target, replace(inputs, owned_paths=completed), transition)
    else:
        decisions = coverage_decisions(record, origin, target, inputs, transition, retained_after=retained_after)
    if (
        context["units"] != decisions
        or context["original_findings"] != record["findings"]
        or context["original_validation_requirements"] != record["validation_requirements"]
        or context["original_handoffs"] != record["handoffs"]
        or context["evidence_id"] != evidence.evidence_id
        or context["artifact_digest"] != evidence.raw_result_digest
        or context.get("original_audit_context", {})
        != {key: record[key] for key in ("execution_facts", "validation_limits", "unresolved_uncertainties") if key in record}
        or context.get("original_git_context", {}) != audit_git_context(record)
    ):
        msg = "delta coverage differs from original immutable findings or verified unit decisions"
        raise ValueError(msg)
    if not any(unit["disposition"] in {"reused", "instruction-review"} for unit in context["units"]):
        msg = "delta coverage has no reusable units"
        raise ValueError(msg)


def _blocked_coverage_reviews(record: dict[str, Any], candidate: GraphPlan) -> list[dict[str, Any]] | None:
    """Expose why a partition, or an audit without one, cannot support reuse."""
    blocker = _audit_reuse_blocker(record, invalidated=False)
    if blocker is None:
        return None
    decision = {"disposition": "recheck", "reason_code": blocker[0], "reason": blocker[1]}
    return [
        {
            "node_id": node.node_id,
            "evidence_id": record["evidence_id"],
            **decision,
            "units": [{**unit, **decision} for unit in record.get("coverage_units", [])],
        }
        for node in candidate.actual_worker_nodes
        if node.mode == "audit" and node.requirement_ids == tuple(record["requirement_ids"])
    ]


def _plan_delta_audits(  # noqa: C901 - keep source and validation eligibility gates together before publishing a reuse proof.
    document: dict[str, Any], previous: GraphPlan, candidate: GraphPlan, sources: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> tuple[GraphPlan, list[dict[str, Any]]]:
    """Retain full specialist ownership while dispatching only stale partitions for reads."""
    origin, target = (source_snapshot(document[field]) for field in ("previous_capture", "new_capture"))
    snapshots = {item.source_state: item for item in previous.reuse_source_snapshots}
    snapshots[origin.source_state] = origin
    for item in _records(document, "external_metadata_transitions"):
        transition = metadata_transition(item)
        snapshots.update({transition.before.source_state: transition.before, transition.after.source_state: transition.after})
    contexts = []
    reviews = []
    for source, record in sources.values():
        blocked = _blocked_coverage_reviews(record, candidate)
        if blocked is not None:
            reviews.extend(blocked)
            continue
        bound_source = _load_evidence_source(source, require_normalized=True)
        if not isinstance(bound_source, LoadedReviewSource) or bound_source.expectation.audit_input_identity is None:
            continue
        expectation, evidence = bound_source.expectation, bound_source.evidence
        for node in candidate.actual_worker_nodes:
            if node.mode != "audit" or node.predecessors or node.requirement_ids != evidence.requirement_ids:
                continue
            inputs = bound_source.expectation.audit_input_identity
            chain = _metadata_chain_from(document, expectation.source_state)
            audit_origin = snapshots.get(expectation.source_state)
            if audit_origin is None or (node.skill_digest, node.reference_digests, node.coverage) != (
                evidence.skill_digest,
                evidence.reference_digests,
                inputs.owned_paths,
            ):
                continue
            if _missing_context_reads(candidate, node.requirement_ids, inputs, Path(target.repository_root)):
                # Newly declared context has no proven unit partition; inspect it
                # before accepting any inherited judgments for this leaf.
                continue
            instructions = _applicable_instruction_paths(
                Path(target.repository_root), (*node.coverage, *_required_context_paths(candidate, node.requirement_ids)), node.instruction_paths
            )
            transition = AuditReuseTransition(
                evidence.evidence_id,
                origin.source_state,
                target.source_state,
                evidence.raw_result_digest,
                source["artifact_path"],
                source["metadata_path"],
                tuple((path, _file_identity_digest(path)) for path in instructions),
                chain,
            )
            transition = replace(transition, source_state=audit_origin.source_state)
            units = coverage_decisions(record, audit_origin, target, inputs, transition)
            if failed := _failed_validation_limits(record):
                units = [
                    {**resolved_unit(unit, "recheck"), "reason_code": failed[0], "reason": failed[1]}
                    if unit["disposition"] in {"reused", "instruction-review"}
                    else unit
                    for unit in units
                ]
            reconciliation = _validation_reconciliation(
                replace(candidate, audit_reuse_transitions=(transition,), reuse_source_snapshots=(audit_origin, target)), [record]
            )
            reassessment = (
                reassessment_candidates(
                    record["validation_requirements"],
                    {requirement: _planned_validation_identity(unit) for unit in previous.coalesced_validation_units for requirement in unit.requirement_ids},
                    {requirement: _planned_validation_identity(unit) for unit in candidate.coalesced_validation_units for requirement in unit.requirement_ids},
                    target.repository_root,
                )
                if reconciliation["blockers"]
                else None
            )
            if reconciliation["blockers"] and reassessment is None:
                reviews.append(
                    {
                        "node_id": node.node_id,
                        "evidence_id": evidence.evidence_id,
                        "disposition": "recheck",
                        "reason_code": "validation-requirements-changed",
                        "reason": "; ".join(reconciliation["blockers"]),
                        "units": [],
                    }
                )
                continue
            reviews.append(
                {
                    "node_id": node.node_id,
                    "evidence_id": evidence.evidence_id,
                    "units": coverage_decision_report(units, audit_origin, target),
                    "owned_path_counts": {
                        status: sum(len(unit["owned_paths"]) for unit in units if unit["disposition"] == status)
                        for status in ("reused", "recheck", "instruction-review")
                    },
                    **(
                        {"reason_code": "validation-reassessment-required", "reason": "Fresh contract reassessment is required before accepting source reuse."}
                        if reassessment is not None
                        else {}
                    ),
                }
            )
            if not any(unit["disposition"] in {"reused", "instruction-review"} for unit in units):
                continue
            context = {
                **source,
                "node_id": node.node_id,
                "origin": asdict(audit_origin),
                "target": asdict(target),
                "units": units,
                "evidence_id": evidence.evidence_id,
                "artifact_digest": evidence.raw_result_digest,
                "original_findings": record["findings"],
                "original_validation_requirements": record["validation_requirements"],
                "original_handoffs": record["handoffs"],
                "original_audit_context": {key: record[key] for key in ("execution_facts", "validation_limits", "unresolved_uncertainties") if key in record},
                "original_git_context": audit_git_context(record),
                "instruction_digests": list(transition.instruction_digests),
                "metadata_transitions": [asdict(item) for item in chain],
                **({"validation_reassessment": reassessment} if reassessment is not None else {}),
            }
            contexts.append(json.loads(canonical_json(context)))
    return replace(candidate, audit_delta_reviews=tuple(contexts)), reviews


def _verify_audit_metadata(payload: dict[str, Any], fingerprints: FingerprintEvidence, coverage_reuse: dict[str, Any] | None = None) -> None:
    """Apply the same dependency/read proof at compilation and artifact verification."""
    if not fingerprints.metadata_transitions:
        return
    latest = fingerprints.metadata_transitions[-1]
    blockers = metadata_audit_blockers(
        {**payload, "coverage_reuse": coverage_reuse}, latest, fresh_current=fingerprints.before == fingerprints.after == latest.after.source_state
    )
    if blockers:
        msg = "Audit must be rechecked entirely on the current metadata state: " + canonical_json(blockers)
        raise ValueError(msg)


def _metadata_chain_from(document: dict[str, Any], state: tuple[str, str, str]) -> tuple[MetadataTransition, ...]:
    """Return the suffix of metadata transitions starting at the supplied source state, or an empty tuple."""
    transitions = tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions"))
    for reuse in _records(document.get("plan", {}), "audit_reuse_transitions"):
        if _state(reuse, "source_state") == state:
            inherited = tuple(metadata_transition(item) for item in _records(reuse, "metadata_transitions"))
            tail = inherited[-1].after.source_state if inherited else state
            for ordinal, transition in enumerate(transitions):
                if transition.before.source_state == tail:
                    return (*inherited, *transitions[ordinal:])
                if transition.before.source_state == _state(reuse, "target_state"):
                    snapshots = tuple(source_snapshot(item) for item in _records(document["plan"], "reuse_source_snapshots"))
                    origin = inherited[-1].after if inherited else next((snapshot for snapshot in snapshots if snapshot.source_state == state), None)
                    if origin is not None:
                        bridge = metadata_transition({"before": asdict(origin), "after": asdict(transition.before), "observed_source_only": True})
                        return (*inherited, bridge, *transitions[ordinal:])
            return inherited
    for ordinal, transition in enumerate(transitions):
        if transition.before.source_state == state:
            return transitions[ordinal:]
    return ()


def _current_metadata_state(document: dict[str, Any]) -> tuple[str, str, str]:
    """Resolve the latest source state reached by the document's recorded metadata transitions."""
    transitions = tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions"))
    return metadata_states(_state(document, "source_state"), transitions)[-1]


def _historical_gate(record: EvidenceRecord, reasons: list[dict[str, str]], transition: MetadataTransition) -> bool:
    """Recheck all scheduling-only conditions without converting the result to current proof."""
    return (
        isinstance(record, VerifiedValidationRecord)
        and {reason["reason_code"] for reason in reasons} == {"validation-contract-unavailable"}
        and record.historical_source_gate(transition.after)
        and all(
            _live_artifact_identity(artifact, Path(transition.after.repository_root)) == (artifact.digest, artifact.digest_mode)
            for artifact in record.record.payload.artifacts
        )
    )


def _preserved_validations(document: dict[str, Any]) -> set[tuple[str, str]]:
    """A return to an earlier index does not make a carried result a fresh execution."""
    history = _records(document.get("plan", {}), "delivery_history")
    for reference in reversed(history):
        latest = _read_delivery_history(ControlReference.from_document(reference))
        # An audit replacement records the superseded reviews without changing validation applicability.
        if latest.get("transition_kind") != "audit-replacement":
            return {
                (item["node_id"], item["artifact_digest"])
                for item in latest["observations"]
                if item["mode"] == "validation" and item["disposition"] == "preserved"
            }
    return set()


def _metadata_evidence_blockers(document: dict[str, Any], records: Sequence[EvidenceRecord], *, scheduling_plan: GraphPlan | None = None) -> list[str]:
    """Identify accepted evidence that cannot be carried across the recorded metadata change."""
    if not document.get("external_metadata_transitions"):
        return []
    current = _current_metadata_state(document)
    transition = metadata_transition(document["external_metadata_transitions"][-1])
    preserved = _preserved_validations(document)
    blockers = []
    for record in records:
        report = _record_document(record)
        carried = isinstance(record, VerifiedValidationRecord) and (
            record.evidence.fingerprints.before != record.evidence.fingerprints.after or (record.record.node_id, record.record.artifact_digest) in preserved
        )
        if (carried or tuple(report.get("observed_source_state", ())) != current) and (
            reasons := _metadata_node_reasons(report.get("mode", "validation"), (), record, transition)
        ):
            if scheduling_plan and report["node_id"] in scheduling_plan.pre_review_validation_nodes and _historical_gate(record, reasons, transition):
                continue
            blockers.append(f"Evidence requires revalidation after Git context changed: {report['evidence_id']}: {canonical_json(reasons)}")

    transitions = tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions"))
    for item in records:
        record = _record_document(item)
        if record.get("mode") == "validation":
            try:
                verify_native_results(record, native_target(transitions, record["node_id"]))
            except ValueError as error:
                blockers.append(str(error))
    return blockers


def _external_source_node_reasons(
    mode: str, predecessors: tuple[str, ...], record: dict[str, Any], transition: ExternalSourceTransition | PostHandoffVerification
) -> list[dict[str, str]]:
    """Require complete dependency proof before retaining a source judgment."""
    if (
        mode != "audit"
        or predecessors
        or any(record.get(key) for key in ("limitations", "scope_limitations", "unresolved_uncertainties"))
        or any(unit.get("dependency_uncertainty") for unit in record.get("coverage_units", []))
    ):
        return [{"reason_code": "external-source-review", "reason": "Dependent review or incomplete dependency evidence requires a current judgment."}]
    return metadata_audit_blockers(
        {
            **record,
            "nearby_contract_owners": sorted(
                {*record.get("nearby_contract_owners", []), *(path for unit in record.get("coverage_units", []) for path in unit["dependency_paths"])}
            ),
        },
        transition,
    )


def _metadata_node_reasons(mode: str, predecessors: tuple[str, ...], record: EvidenceRecord, transition: MetadataTransition) -> list[dict[str, str]]:  # noqa: PLR0911 - separate variant-specific applicability gates.
    """Keep fresh review, execution, and synthesis policies separate from audit dependencies."""
    if isinstance(record, VerifiedValidationRecord):
        reasons = validation_applicability(record, target=transition.after, current_unit=record.expectation.validation_unit)
        if isinstance(transition, CommitHandoffTransition) and record.evidence.node_id in transition.commit_handoff["native_ci"]:
            reasons.append({"reason_code": "native-exact-commit", "reason": "Hosted CI must attest to the new exact commit."})
        return reasons
    if mode == "validation":
        return [{"reason_code": "validation-unverified", "reason": "Validation applicability requires a verified version 4 record from the evidence loader."}]
    if isinstance(transition, (ExternalSourceTransition, PostHandoffVerification)):
        return _external_source_node_reasons(mode, predecessors, record, transition)
    if isinstance(transition, CommitHandoffTransition):
        return commit_node_reasons(mode, record, transition)
    if mode in {"audit", "independent-review"} and (
        transition.before.captured_scope_paths != transition.after.captured_scope_paths
        or (transition.before.base_ref, transition.before.merge_base) != (transition.after.base_ref, transition.after.merge_base)
    ):
        return [{"reason_code": "review-comparison-changed", "reason": "Review scope or comparison base changed; a current review is required."}]
    if (
        transition.before.head != transition.after.head
        and not isinstance(transition, CommitHandoffTransition)
        and (mode == "independent-review" or any(item.get("kind") == "source-discovery" for item in record.get("git_dependencies", [])))
    ):
        return [{"reason_code": "review-head-changed", "reason": "The comparison-based review must inspect the new Git context."}]
    if (
        mode == "independent-review"
        and record.get("status") in {"completed", "no-findings"}
        and "commands_executed" in record
        and not record.get("limitations")
    ):
        return metadata_audit_blockers(record, transition)
    policies = {
        "independent-review": "Fresh independent review must inspect the current change target.",
        "validation": "Validation execution and workspace evidence must bind to the current metadata state.",
        "synthesis": "Synthesis must consume the current accepted evidence bundle.",
    }
    if mode != "audit" or predecessors:
        return [{"reason_code": f"{mode}-policy", "reason": policies.get(mode, "Dependent evidence requires a current-state review.")}]
    return metadata_audit_blockers(record, transition)


def _metadata_resume_decisions(
    plan: GraphPlan, lifecycle: dict[str, str], records: dict[str, EvidenceRecord], transition: MetadataTransition, *, require_current_validation: bool = False
) -> list[dict[str, Any]]:
    """Explain both preserved evidence and work awaiting a current-state execution."""
    decisions = []
    records_by_node = ChainMap(records, {context["node_id"]: {"coverage_reuse": context} for context in plan.audit_delta_reviews})
    for node in plan.actual_worker_nodes:
        trusted = records_by_node.get(node.node_id, {})
        reasons = _metadata_node_reasons(node.mode, node.predecessors, trusted, transition)
        record = _record_document(trusted)
        status = lifecycle.get(node.node_id, "pending")
        historical_gate = (
            not require_current_validation
            and node.node_id in plan.pre_review_validation_nodes
            and status in {"accepted", "in-flight"}
            and _historical_gate(trusted, reasons, transition)
        )
        launch_blocked = (
            isinstance(transition, ExternalMetadataTransition)
            and isinstance(trusted, VerifiedValidationRecord)
            and trusted.blocked_before_start
            and status in {"in-flight", "blocked"}
        )
        if launch_blocked:
            reasons = [{"reason_code": "validation-launch-blocked", "reason": "The command never started. Retain the launch failure for bounded recovery."}]
        if status not in {"accepted", "blocked", "in-flight"}:
            reasons.append({"reason_code": "no-active-evidence", "reason": f"Node lifecycle is {status}; no accepted or active review to preserve."})
        decisions.append(
            {
                "node_id": node.node_id,
                "mode": node.mode,
                "prior_status": status,
                "disposition": "preserved" if historical_gate or launch_blocked or not reasons else "recheck",
                **({"launch_blocked": True} if launch_blocked else {}),
                **({"scheduling_gate": "historical-source-pass", "formal_reuse": "unproven", "automatic_reexecution": False} if historical_gate else {}),
                "reasons": reasons
                or [
                    {
                        "reason_code": "pending-payload-verification" if status == "in-flight" else "unchanged-source-inputs",
                        "reason": "Compiler will verify actual dependencies and reads."
                        if status == "in-flight"
                        else "Source reads and combined content are unchanged.",
                    }
                ],
                **({"discovery_reconciliation": discovery_reconciliation(record, transition)} if not reasons and record else {}),
                **(
                    {"reconciliation_policy": transition.commit_handoff["preserved_evidence"].get(record.get("evidence_id"))}
                    if isinstance(transition, CommitHandoffTransition) and not reasons
                    else {}
                ),
            }
        )
    return decisions


def _reconcile_metadata_reviews(
    plan: GraphPlan, records: Sequence[EvidenceRecord], transition: MetadataTransition, catalog_path: Path, decisions: list[dict[str, Any]]
) -> tuple[GraphPlan, set[str]]:
    """Reconcile active decisions and restore stale review evidence as fresh routed work."""
    discarded_coverage: set[str] = {item["node_id"] for item in decisions if any("evidence_id" in reason for reason in item["reasons"])}
    plan = replace(plan, audit_delta_reviews=tuple(context for context in plan.audit_delta_reviews if context["node_id"] not in discarded_coverage))
    records = [item for item in records if isinstance(item, dict)]
    reused_ids = {evidence_id for _requirement_id, evidence_id in plan.exact_reused_review_evidence}
    stale = {
        record["evidence_id"]: reasons
        for record in records
        if record["evidence_id"] in reused_ids
        if (reasons := _metadata_node_reasons(record.get("mode", "validation"), (), record, transition))
    }
    if any(item["mode"] == "audit" and item["disposition"] == "recheck" for item in decisions) or any(
        identity.mode == "audit" and identity.evidence_id in stale for identity in plan.reused_review_identities
    ):
        _apply_restarted_audit_barrier(plan, decisions, stale)
    plan, restarted = _restore_reused_reviews(plan, stale, catalog_path)
    decisions.extend(restarted)
    return plan, discarded_coverage


def _restore_reused_reviews(plan: GraphPlan, stale: dict[str, list[dict[str, str]]], catalog_path: Path) -> tuple[GraphPlan, list[dict[str, Any]]]:
    """Replace stale reuse with fresh routed nodes, retaining the independent review's original target."""
    if not stale:
        return plan, []
    reused_ids = {evidence_id for _requirement_id, evidence_id in plan.exact_reused_review_evidence}
    routing = tuple(replace(item, disposition="selected", evidence_id=None) if item.evidence_id in stale else item for item in plan.routing_decisions)
    requirement_sources = {requirement_id: evidence_id for requirement_id, evidence_id in plan.exact_reused_review_evidence if evidence_id in stale}
    selected = tuple(item for item in routing if item.requirement_id in requirement_sources)
    catalog = load_routing_catalog(catalog_path, skill_roots=_continuation_skill_roots(plan))
    requirements = review_requirements_from_routing(catalog, selected)
    reserved = tuple(node.node_id for node in plan.actual_worker_nodes) + tuple(evidence_id.removeprefix("review:") for evidence_id in reused_ids)
    audits, mappings = coalesce_review_requirements(requirements, reserved_node_ids=reserved)
    targets = {item.change_target for item in plan.reused_review_identities if item.mode == "independent-review" and item.evidence_id in stale}
    target = next(iter(targets), None) if len(targets) == 1 else None
    independent = independent_nodes_from_routing(catalog, selected, change_target=target or "", reserved_node_ids=reserved)
    mappings = (*mappings, *((key, node.node_id) for node in independent for key in node.requirement_ids))
    if {key for key, _ in mappings} != set(requirement_sources):
        msg = "continuation cannot restore the invalidated reused review routing; replan required"
        raise ValueError(msg)
    fresh = tuple(_bind_worker_node_provenance(node) for node in (*audits, *independent))
    connected = []
    for node in plan.actual_worker_nodes:
        if node.mode == "synthesis":
            restored = tuple(
                review.node_id
                for review in fresh
                if node.skill_id == "repository-production-review"
                or any(item.synthesis_dependency == node.node_id and item.requirement_id in review.requirement_ids for item in selected)
            )
            node = replace(node, predecessors=tuple(dict.fromkeys((*node.predecessors, *restored))))
        connected.append(node)
    nodes = _schedule_with_barriers(
        (*connected, *fresh), plan.pre_review_validation_nodes, independent_review_after_audits=plan.independent_review_after_audits
    )
    epochs = _partition_execution_epochs(nodes, WorkerBudget(plan.worker_budget, plan.recovery_finalization_reserve)) if plan.execution_epochs else ()
    updated = replace(
        plan,
        actual_worker_nodes=nodes,
        complete_node_count=len(nodes),
        selected_review_requirements=tuple(sorted({*plan.selected_review_requirements, *requirement_sources})),
        requirement_to_node=tuple(sorted((*plan.requirement_to_node, *mappings))),
        routing_decisions=routing,
        exact_reused_review_evidence=tuple(item for item in plan.exact_reused_review_evidence if item[1] not in stale),
        reused_review_identities=tuple(item for item in plan.reused_review_identities if item.evidence_id not in stale),
        audit_reuse_transitions=tuple(item for item in plan.audit_reuse_transitions if item.evidence_id not in stale),
        execution_epochs=epochs,
        current_epoch_node_ids=epochs[0].node_ids if epochs else (),
        requires_continuation=len(epochs) > 1,
    )
    decisions = [
        {
            "node_id": node.node_id,
            "mode": node.mode,
            "prior_status": "reused",
            "disposition": "recheck",
            "replaced_evidence_ids": sorted({requirement_sources[requirement] for requirement in node.requirement_ids}),
            "reasons": [
                {**reason, "evidence_id": evidence_id}
                for evidence_id in sorted({requirement_sources[requirement] for requirement in node.requirement_ids})
                for reason in stale[evidence_id]
            ],
        }
        for node in fresh
    ]
    return updated, decisions


def _audit_restart_reason() -> dict[str, str]:
    return {"reason_code": "source-audit-restarted", "reason": "Independent review must follow the restarted source audits."}


def _apply_restarted_audit_barrier(plan: GraphPlan, decisions: Sequence[dict[str, Any]], stale: dict[str, list[dict[str, str]]]) -> None:
    """Apply the same order to executable and exactly reused independent reviews."""
    if not plan.independent_review_after_audits:
        return
    reason = _audit_restart_reason()
    for identity in plan.reused_review_identities:
        if identity.mode == "independent-review":
            stale.setdefault(identity.evidence_id, [reason])
    for item in decisions:
        if item["mode"] == "independent-review" and item["disposition"] == "preserved":
            item["disposition"] = "recheck"
            item["reasons"] = [reason]
            item.pop("discovery_reconciliation", None)
            item.pop("reconciliation_policy", None)


def _metadata_barrier_history(
    plan: GraphPlan, events: tuple[dict[str, Any], ...], preserved: dict[str, dict[str, Any]]
) -> tuple[bytes, list[JournalEventRequest]]:
    """Retain the verified history that admitted preserved audits, including prior resets."""
    plan_digest = graph_plan_digest(plan)
    keep = set(plan.pre_review_validation_nodes) | set(preserved)
    migrated: list[dict[str, Any]] = []
    state: dict[str, str] = {}
    for original in events:
        if original["node_id"] not in keep:
            continue
        event = {
            **original,
            "affected_node_ids": list(_apply_journal_transition(plan, state, node_id=original["node_id"], status=original["status"])),
            "plan_digest": plan_digest,
            "previous_event_digest": migrated[-1]["event_digest"] if migrated else None,
            "sequence": len(migrated) + 1,
        }
        event.pop("event_digest")
        event["event_digest"] = digest_json(event)
        migrated.append(event)
    resets = [
        JournalEventRequest(node_id, "invalidated", reason="External metadata changed; historical pre-review validation must be rerun.")
        for node_id in plan.pre_review_validation_nodes
        if node_id not in preserved and state.get(node_id) in {"accepted", "blocked", "in-flight"}
    ]
    return "".join(canonical_json(event) + "\n" for event in migrated).encode(), resets


def resume_after_external_metadata(document: dict[str, Any], *, operation_output_path: Path | None = None) -> dict[str, Any]:
    """Publish a new continuation while preserving original audit and Git provenance."""
    if "git_context_authorization" in document and document.get("prelaunch_denials"):
        msg = "prelaunch denials apply only to staging recovery, not a Git-context change"
        raise ValueError(msg)
    _require_running_review(document)
    transition = metadata_transition(
        {
            "before": document["previous_capture"],
            "after": document["new_capture"],
            **({"git_context_authorization": document["git_context_authorization"]} if "git_context_authorization" in document else {}),
        }
    )
    return _resume_metadata(document, transition, operation_output_path=operation_output_path)


def resume_after_external_source(document: dict[str, Any], *, operation_output_path: Path | None = None) -> dict[str, Any]:
    """Reconcile attributed external edits without granting or spending agent repairs."""
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "resume-after-external-source")
    _require_running_review(document)
    transition = metadata_transition(
        {
            "before": document["previous_capture"],
            "after": document["new_capture"],
            "external_source_actor": document["external_source_actor"],
            "external_source_attribution": document["external_source_attribution"],
            **({"external_staging_attribution": document["external_staging_attribution"]} if "external_staging_attribution" in document else {}),
        }
    )
    verify_live_source(document["new_capture"])
    return _resume_metadata(document, transition, operation_output_path=operation_output_path)


def verify_post_handoff(document: dict[str, Any], *, operation_output_path: Path | None = None) -> dict[str, Any]:
    """Begin an explicitly requested verification after the edits have already happened."""
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "verify-post-handoff")
    transition = PostHandoffVerification(
        source_snapshot(document["previous_capture"]),
        source_snapshot(document["new_capture"]),
        _required_text(document, "verification_request"),
        _required_text(document, "post_handoff_changes"),
        document.get("staging_attribution"),
        document.get("maintainer_reported_ci"),
    )
    transition.verify()
    policy = lifecycle_from_document(document["plan"]["review_lifecycle"])
    parent = require_run_control(policy.run_control)
    repository = Path(transition.before.repository_root).resolve()
    verify_run_control(parent, repository=repository, policy=asdict(policy))
    journal = Path(document["journal_path"]).resolve()
    lock = journal_lock_path(journal)
    if operation_output_path is not None:
        output = operation_output_path.resolve()
        if output.is_relative_to(repository) or output.is_relative_to(Path(parent.identity.path).parent) or output in {journal, lock}:
            msg = "verification operation-result must be outside the reviewed repository, run control store, and journal paths"
            raise ValueError(msg)
        _continuation_entries(_graph_plan(document["plan"]), _state(document, "source_state"), Path(document["dispatches_path"]), journal, output)
    if journal.is_relative_to(repository) or lock.resolve() != lock:
        msg = "post-handoff verification requires an external journal with a regular lock path"
        raise ValueError(msg)
    with run_control_lock(parent, journal=journal):
        return _verify_post_handoff_locked(document, transition, policy, journal)


def _verify_post_handoff_locked(document: dict[str, Any], transition: PostHandoffVerification, policy: ReviewLifecycle, journal: Path) -> dict[str, Any]:
    """Commit one verification child after all of its resumable artifacts exist."""
    root = _metadata_proof_store(document, transition)
    parent = require_run_control(policy.run_control)
    marker = Path(parent.generation.path).with_suffix(".extension.json")
    reason = _review_stop_reason(document)
    if reason is not None and reason.startswith("user-stop"):
        raise ValueError(f"review stopped: {reason}")
    if marker.exists() or marker.is_symlink():
        existing = read_control_document(marker)
        if "journal_head" in existing:
            head = existing["journal_head"]
        else:
            # Earlier receipts only retained the combined digest.
            _, _, head = read_execution_journal(journal, plan=_graph_plan(document["plan"]), source_state=_state(document, "source_state"))
        request_identity = digest_json({"request": document, "journal_head": head})
        if existing.get("kind") != "post-handoff-verification" or existing.get("request_identity") != request_identity:
            msg = "control generation already superseded; follow the retained result: " + _required_text(existing, "result_path")
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        return _replay_review_control(marker, request_identity)
    if reason is not None and not reason.startswith("repair-budget-exhausted"):
        raise ValueError(f"review stopped: {reason}")
    verify_live_source(document["new_capture"])
    _events, statuses, head = read_execution_journal(
        journal, plan=_graph_plan(document["plan"]), source_state=_state(document, "source_state"), missing_ok=False
    )
    request_identity = digest_json({"request": document, "journal_head": head})
    document = {**document, "journal_path": str(journal)}
    if any(status in {"in-flight", "awaiting-replan"} for status in statuses.values()):
        msg = "post-handoff verification requires quiescent workers and a settled handoff journal"
        raise ValueError(msg)
    prior, stopped = _extension_base(policy, _review_control_marker(policy))
    if stopped is not None:
        _verify_stopped_handoff(document, stopped, statuses, head)
    parent_result = stopped["control_result_path"] if stopped is not None else None
    policy = replace(prior, stop_reason=None)
    binding = extend_run_control(parent, asdict(policy), parent_result=parent_result, verification_request=request_identity)
    return _publish_post_handoff(
        document, transition, replace(policy, run_control=binding), root=root, marker=marker, request_identity=request_identity, journal_head=head
    )


def _verify_stopped_handoff(document: dict[str, Any], retained: dict[str, Any], statuses: dict[str, str], journal_head: str | None) -> None:
    """Reject a stale plan, prior staging chain, or truncated journal from the exhausted generation."""
    stopped = retained.get("lifecycle_input")
    if not isinstance(stopped, dict):
        msg = "historical mutation stop lacks the authoritative handoff plan; use a comprehensive restart"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    stopped_plan = _graph_plan(stopped["plan"])
    supplied = replace(_graph_plan(document["plan"]), review_lifecycle=stopped_plan.review_lifecycle)
    if (
        supplied != stopped_plan
        or _state(document, "source_state") != _state(stopped, "source_state")
        or _records(document, "external_metadata_transitions") != _records(stopped, "external_metadata_transitions")
    ):
        msg = "post-handoff verification requires the plan and staging history of the authoritative stopped handoff"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    if "handoff_source_digests" in retained:
        # A source-only stop observed these records, but never observed a journal head.
        sources, _ = _mutation_evidence_sources(document, stopped_plan, journal_locked=True)
        observed = {node_id: digest_json(record) for node_id, (_source, record) in sources.items()}
        expected = retained["handoff_source_digests"]
        matches = isinstance(expected, dict) and all(isinstance(digest, str) and observed.get(node) == digest for node, digest in expected.items())
    elif "handoff_journal_head" in retained:
        matches = journal_head == retained["handoff_journal_head"]
        if "journal_path" in retained:
            # Control stops record incomplete work on the reviewed capture. Mutation stops describe the unverified replacement.
            incomplete = sorted(node.node_id for node in stopped_plan.actual_worker_nodes if statuses.get(node.node_id) != "accepted")
            matches = matches and incomplete == retained["incomplete_node_ids"]
    else:
        msg = "historical budget stop lacks a sealed journal head; use a comprehensive restart"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    if not matches:
        msg = "post-handoff verification requires the journal outcomes retained at the authoritative stopped handoff"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


def _publish_post_handoff(  # noqa: PLR0913 - keep the verified authority and its publication paths explicit.
    document: dict[str, Any],
    transition: PostHandoffVerification,
    policy: ReviewLifecycle,
    *,
    root: Path,
    marker: Path,
    request_identity: str,
    journal_head: str | None,
) -> dict[str, Any]:
    """Roll back this generation's unpublished artifacts if issuing the authoritative receipt fails."""
    binding = require_run_control(policy.run_control)
    existing_parent = next((path for path in (root, *root.parents) if path.is_dir()), None)
    if existing_parent is None:
        msg = f"verification artifact store has no existing parent directory: {root}"
        raise ValueError(msg)
    root.mkdir(parents=True, exist_ok=True)
    # A process killed before committing its receipt must not block another attempt.
    store = Path(tempfile.mkdtemp(prefix="verification-", dir=root))
    try:
        with preparing_generation(binding):
            result = _resume_metadata({**document, "artifact_store": str(store)}, transition, verification_policy=policy)
        result_path = store / "verification-result.json"
        receipt = {"schema_version": 1, "request_identity": request_identity, "result_identity": digest_json(result)}
        _write_review_control_output(result_path, {**receipt, "result": result})
        sync_artifact_tree(store)
        for directory in store.parents:
            _fsync_directory(directory)
            if directory == existing_parent:
                break
        extension = {
            **receipt,
            "result_path": str(result_path),
            "kind": "post-handoff-verification",
            "journal_head": journal_head,
            "stop_reason": None,
            "next_generation": asdict(binding.generation),
        }
        _write_bytes_atomically_once(
            marker, (canonical_json(extension) + "\n").encode(), mode=0o444, before_link=lambda: verify_live_source(document["new_capture"])
        )
        return result
    except BaseException:
        # An interruption can arrive after the marker was committed.
        if not marker.exists():
            shutil.rmtree(store)
            if existing_parent != root:
                with suppress(OSError):
                    root.rmdir()
        raise


def resume_after_authorized_commit(document: dict[str, Any], *, operation_output_path: Path | None = None) -> dict[str, Any]:
    """Observe an explicitly authorized commit; this operation never mutates Git."""
    _require_running_review(document)
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "resume-after-authorized-commit")
    verify_live_commit(document["previous_capture"], document["new_capture"])
    transition = CommitHandoffTransition(source_snapshot(document["previous_capture"]), source_snapshot(document["new_capture"]), {})
    return _resume_metadata(document, transition, operation_output_path=operation_output_path)


def _prepare_commit_handoff(  # noqa: PLR0913 - the continuation binds the complete accepted execution context.
    document: dict[str, Any],
    plan: GraphPlan,
    transition: CommitHandoffTransition,
    lifecycle: dict[str, str],
    *,
    sources: dict[str, dict[str, Any]],
    records: dict[str, EvidenceRecord],
    entries: dict[str, dict[str, Any]],
) -> tuple[GraphPlan, CommitHandoffTransition]:
    """Require quiescent execution and bind the verified commit transition to the updated plan."""
    if any(status in {"in-flight", "awaiting-replan"} for status in lifecycle.values()):
        msg = "commit handoff requires quiescent execution"
        raise ValueError(msg)
    updated = replacement_native_units(document, plan, lifecycle, transition.after.head)
    proof = {
        "authorization": document["authorization"],
        "parent_commit": transition.before.head,
        "commit": transition.after.head,
        "preserved_evidence": {},
        "native_ci": document["native_ci"],
        "previous_native_units": {unit.node_id: asdict(unit) for unit in plan.coalesced_validation_units if unit.node_id in document["native_ci"]},
        "source_records": {report["evidence_id"]: digest_json(report) for report in map(_record_document, records.values())},
    }
    transition = replace(transition, commit_handoff=proof)
    verify_commit_identity(transition)
    proof["preserved_evidence"] = reconciliation_policy(document, records, entries, transition)
    root = Path(document["artifact_store"]).resolve()
    repository = Path(transition.after.repository_root)
    if root.is_relative_to(repository) or repository.is_relative_to(root):
        msg = "commit handoff artifact store must be outside the repository"
        raise ValueError(msg)
    history = root / "commit-history"
    _reserve_control_paths(plan.review_lifecycle, (history,))
    if history.resolve() != history:
        msg = "commit handoff history directory must not traverse symlinks"
        raise ValueError(msg)
    history.mkdir(parents=True, exist_ok=True)
    retained = []
    reused_sources = {"reused-" + digest_json(source)[7:23]: source for source, _record in _verified_reused_sources(plan, _state(document, "source_state"))}
    for name, content in history_files(
        {
            **document,
            "validation_records": {item["node_id"]: item["policy"] for item in proof["preserved_evidence"].values() if item["kind"] == "validation_records"},
        },
        ChainMap(reused_sources, sources),
    ).items():
        path = history / name
        _write_bytes_atomically_once(path, content, mode=0o444)
        retained.append({"path": str(path), "digest": digest_bytes(content)})
    proof["preserved_files"] = retained
    transition = replace(transition, commit_handoff=proof)
    transition.verify()
    return replace(updated, commit_handoffs=(*plan.commit_handoffs, transition)), transition


def _log_directory_archive(source: Path, stream: BinaryIO) -> None:
    """Retain a deterministic directory tree without dereferencing log symlinks."""

    if source.is_symlink():
        msg = f"log archive root must not be a symlink: {source}"
        raise ValueError(msg)
    root = source.resolve()
    with tarfile.open(fileobj=stream, mode="w", dereference=False) as archive:
        for directory, directories, files in root.walk(on_error=_fail_walk, follow_symlinks=False):
            directories.sort()
            for child in (directory, *(directory / name for name in sorted(files))):
                if child != root and child.parent.resolve() != child.parent:
                    msg = f"log archive source must not traverse symlink directories: {child}"
                    raise ValueError(msg)
                name = child.relative_to(root).as_posix()
                info = archive.gettarinfo(str(child), arcname=name)
                if info is None:
                    msg = f"log archive cannot represent special filesystem entry: {child}"
                    raise ValueError(msg)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                info.pax_headers = {}
                if info.isfile():
                    with open_regular_file(child, requirement="expected a regular validation log") as member:
                        archive.addfile(info, member)
                else:
                    archive.addfile(info)


def _archived_directory_identity(stream: BinaryIO) -> str:
    """Reconstruct the workspace identity from the tar bytes, including nested build directories."""
    stream.seek(0)
    records: list[dict[str, object]] = []
    files: dict[str, str] = {}
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = member.name
            if member.isdir():
                if name != ".":
                    records.append({"kind": "directory", "path": name})
            elif member.issym():
                records.append({"kind": "symlink", "path": name, "target": member.linkname})
            elif member.isfile() or member.islnk():
                if member.islnk():
                    files[name] = files[member.linkname]
                else:
                    reader = archive.extractfile(member)
                    if reader is None:
                        msg = f"cannot read archived validation log: {name}"
                        raise ValueError(msg)
                    with reader:
                        files[name] = _hash_log(reader)
                records.append({"digest": files[name], "kind": "file", "path": name})
            else:
                msg = f"unexpected special file in validation log archive: {name}"
                raise ValueError(msg)
    records.sort(key=lambda item: str(item["path"]))
    return digest_json(records)


def _hash_log(stream: IO[bytes], output: BinaryIO | None = None) -> str:
    """Hash and optionally copy the same bounded chunks without buffering the complete log."""
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    return "sha256:" + digest.hexdigest()


def _archived_log_digest(path: Path) -> str:
    """Check the immutable copy without loading it into memory or following symlinks."""
    with open_regular_file(path, requirement="expected a regular validation log archive") as stream:
        return _hash_log(stream)


def _publish_log_stream(source: BinaryIO, path: Path, expected: str) -> None:
    """Verify the actual copied bytes before linking the synced file at its immutable name."""

    def copy_verified(output: BinaryIO) -> None:
        if _hash_log(source, output) != expected:
            msg = "prior validation log changed before archival. Recover its original bytes before replay"
            raise ValueError(msg)

    with publish_bytes_once(path, copy_verified, mode=0o444) as created:
        if created:
            _fsync_directory(path.parent)
        elif _archived_log_digest(path) != expected:
            msg = f"refusing to overwrite a changed validation log archive: {path}"
            raise ValueError(msg)


def _log_archive_identity(source: Path, artifact: ArtifactIdentity, *, allow_legacy: bool) -> tuple[bool, str, str]:
    """Recheck legacy metadata or normalized links only when archiving for revalidation."""
    current = _workspace_content_digest(source, log=True)
    expected = (True, artifact.digest, artifact.digest_mode)
    if current == expected or (
        allow_legacy and current[2] in {_RECURSIVE_WORKSPACE_POLICY, "symlink-target-v1"} and _workspace_content_digest(source, legacy_links=True) == expected
    ):
        return current
    msg = f"prior validation log changed before archival: {source}"
    raise ValueError(msg)


def _archive_validation_log(
    root: Path, repository: Path, artifact: ArtifactIdentity, attempt: tuple[str, str], *, allow_legacy: bool = False
) -> dict[str, str]:
    """Protect exact raw log bytes before another process can reuse the redirection path."""
    node_id, evidence_id = attempt
    source = repository / artifact.path
    folder = root / "validation-log-history"
    if folder.resolve() != folder or folder.is_relative_to(repository):
        msg = "validation log archive requires an external path without symlink traversal"
        raise ValueError(msg)
    folder.mkdir(parents=True, exist_ok=True)
    limitations: dict[str, str] = {}
    if artifact.digest_mode == "content-sha256-v1":
        archive_digest = artifact.digest
        path = folder / (archive_digest.removeprefix("sha256:") + ".log")
        with open_regular_file(source, requirement="expected a regular validation log") as log:
            _publish_log_stream(log, path, archive_digest)
    else:
        expected = _log_archive_identity(source, artifact, allow_legacy=allow_legacy)
        if expected[1:] != (artifact.digest, artifact.digest_mode):
            limitations = {"original_content": "unproven", "observed_digest": expected[1]}
        with tempfile.TemporaryFile(dir=folder) as temporary:
            # TemporaryFile returns a binary stream, wrapped on non-POSIX platforms.
            spool = cast("BinaryIO", temporary)
            if artifact.digest_mode == "symlink-target-v1":
                content = os.fsencode(_link_target(source))
                if digest_bytes(b"symlink:" + content) != expected[1]:
                    msg = f"prior validation log changed during archival: {source}"
                    raise ValueError(msg)
                spool.write(content)
                suffix = ".log"
            elif expected[2] == _RECURSIVE_WORKSPACE_POLICY:
                _log_directory_archive(source, spool)
                if _archived_directory_identity(spool) != expected[1]:
                    msg = f"prior validation log changed during archival: {source}"
                    raise ValueError(msg)
                suffix = ".tar"
            else:
                msg = f"cannot archive validation log of type {artifact.digest_mode}: {source}"
                raise ValueError(msg)
            if _log_archive_identity(source, artifact, allow_legacy=allow_legacy) != expected:
                msg = f"prior validation log changed during archival: {source}"
                raise ValueError(msg)
            spool.seek(0)
            archive_digest = _hash_log(spool)
            path = folder / (archive_digest.removeprefix("sha256:") + suffix)
            spool.seek(0)
            _publish_log_stream(spool, path, archive_digest)
    return {
        "node_id": node_id,
        "evidence_id": evidence_id,
        "original_path": str(source),
        "path": str(path),
        "digest": archive_digest,
        "original_digest": artifact.digest,
        "original_digest_mode": artifact.digest_mode,
        **limitations,
    }


def _snapshot_validation_logs(dispatch: dict[str, Any], snapshot: dict[str, Any], output: Path) -> list[dict[str, str]]:
    """Protect logs at the after observation, even if staging delays publication."""
    records = _workspace_snapshot(snapshot, "records")
    repository = Path(dispatch["repository_root"])
    archives = []
    for item in dispatch["validation_unit"]["allowed_artifacts"]:
        if item["kind"] == "log" and (record := records[item["path"]]).exists:
            artifact = ArtifactIdentity(item["path"], record.digest, record.snapshot_mode, "log", record.status)
            archives.append(_archive_validation_log(output.parent, repository, artifact, (dispatch["node_id"], dispatch["evidence_id"])))
    return archives


def _retained_validation_logs(
    records: dict[str, EvidenceRecord], entries: dict[str, dict[str, Any]], decisions: list[dict[str, Any]], recovered: dict[str, list[dict[str, str]]]
) -> dict[str, list[dict[str, str]]]:
    """An earlier continuation may already have archived a log that has since rotated."""
    retained = dict(recovered)
    for decision in decisions:
        node_id = decision["node_id"]
        record = records.get(node_id)
        if decision["disposition"] != "recheck" or node_id in retained or not isinstance(record, VerifiedValidationRecord):
            continue
        workspace = record.retained.after_workspace_json if record.retained else record.archived_workspace_json
        if workspace is None:
            continue
        try:
            retained[node_id] = _validation_boundary_logs(entries[node_id]["dispatch"], parse_json_object(workspace))
        except OSError as error:
            msg = f"Restore the retained validation log before replay: {error}"
            raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg) from error
    return retained


def _archive_metadata_validation_logs(
    records: dict[str, EvidenceRecord], decisions: list[dict[str, Any]], root: Path, repository: Path, retained: dict[str, list[dict[str, str]]]
) -> list[dict[str, str]]:
    """Preserve prior raw logs before returning commands that may overwrite them."""
    if root.is_relative_to(repository) or repository.is_relative_to(root) or root.resolve() != root:
        msg = "metadata log archive must use an external proof store without symlink traversal"
        raise ValueError(msg)
    archives = []
    for decision in decisions:
        record = records.get(decision["node_id"])
        if decision["node_id"] in retained:
            archives.extend(retained[decision["node_id"]])
            continue
        if decision["disposition"] != "recheck" or not isinstance(record, VerifiedValidationRecord):
            continue
        archives.extend(
            _archive_validation_log(root, repository, artifact, (record.record.node_id, record.record.evidence_id), allow_legacy=True)
            for artifact in record.record.payload.artifacts
            if artifact.kind == "log" and artifact.exists
        )
    if archives:
        (root / "validation-log-history").mkdir(parents=True, exist_ok=True)
        _write_bytes_atomically_once(root / "validation-log-history" / "manifest.json", (canonical_json(archives) + "\n").encode(), mode=0o444)
    return archives


def _transition_kind(transition: MetadataTransition) -> str:
    """Map a verified transition variant to its serialized handoff or source-change label."""
    if isinstance(transition, PostHandoffVerification):
        return "post-handoff-verification"
    if isinstance(transition, StagedExternalSourceTransition):
        return "staged-external-source-change"
    if isinstance(transition, ExternalSourceTransition):
        return "external-source-change"
    if isinstance(transition, CommitHandoffTransition):
        return "authorized-commit-handoff"
    if isinstance(transition, (ExternalMetadataTransition, ObservedSourceTransition, InterleavedRepairTransition, AuthorizedGitContextTransition)):
        return "observed-external-git-metadata"
    assert_never(transition)


def _verify_continuation_instructions(plan: GraphPlan, entries: dict[str, dict[str, Any]], transition: MetadataTransition) -> None:
    """Reject changed instruction contracts before any continuation is published."""
    for node in plan.actual_worker_nodes:
        dispatch = entries[node.node_id]["dispatch"]
        current_instructions = _applicable_instruction_paths(
            Path(transition.after.repository_root), (*node.coverage, *_required_context_paths(plan, node.requirement_ids)), node.instruction_paths
        )
        expected_instructions = _string_pairs(dispatch, "instruction_digests")
        if (
            tuple((path, _file_identity_digest(path)) for path in current_instructions) != expected_instructions
            or _file_identity_digest(node.skill_path) != node.skill_digest
            or any(_file_identity_digest(path) != digest for path, digest in node.reference_digests)
        ):
            msg = f"external metadata resume requires unchanged applicable instructions, skills, and references for {node.node_id} ({node.skill_id})"
            raise ValueError(msg)


def _require_external_store(root: Path, repository: Path) -> None:
    """Keep continuation publications and the captured repository in disjoint directories."""
    if outputs_overlap(root.resolve(), repository.resolve()):
        msg = "review continuation requires an external proof store that does not overlap the repository"
        raise ValueError(msg)


def _metadata_proof_store(document: dict[str, Any], transition: MetadataTransition) -> Path:
    """Reject overlapping continuation destinations before publishing any bytes."""
    root = Path(document["artifact_store"]).resolve()
    _require_external_store(root, Path(transition.after.repository_root))
    if Path(document["journal_path"]).resolve() == (root / "execution.jsonl").resolve():
        msg = "metadata continuation requires a new journal separate from its parent"
        raise ValueError(msg)
    paths = _ContinuationPaths.at(root, profile=document["plan"].get("execution_profile"))
    _reserve_control_paths(lifecycle_from_document(document["plan"].get("review_lifecycle")), (*paths.reserved, root / "validation-log-history"))
    return root


def _verification_history(transition: PostHandoffVerification) -> dict[str, Any]:
    """Retain the maintainer's attribution independently of a later plan's source-state origin."""
    after = dict(transition.after.repository_path_fingerprints)
    return {
        "verification_request": transition.verification_request,
        "post_handoff_changes": transition.post_handoff_changes,
        "staging_attribution": transition.staging_attribution,
        "maintainer_reported_ci": transition.maintainer_reported_ci,
        "before_state": list(transition.before.source_state),
        "after_state": list(transition.after.source_state),
        "changed_paths": [path for path, digest in transition.before.repository_path_fingerprints if after[path] != digest],
    }


def _delivery_observation(record: dict[str, Any], source: dict[str, Any], decision: dict[str, Any], repository_root: PurePath) -> dict[str, Any]:
    """Keep the predecessor's actual outcome and source separately from the decision to recheck it."""
    isolation = {}
    if record["mode"] == "independent-review":
        payload = read_json_object(Path(source["metadata_path"])).get("worker_payload_path")
        isolation["forbidden_artifacts"] = forbidden_artifacts("", {record["node_id"]: {**source, "worker_payload_path": payload}})
    return {
        **{key: record[key] for key in ("evidence_id", "artifact_digest", "observed_source_state", "status", "mode", "node_id", "skill_id", "requirement_ids")},
        "findings": record.get("findings", []),
        **(
            {"repository_finding_paths": _historical_finding_paths(record, repository_root)}
            if record.get("findings") and record["mode"] in {"audit", "independent-review"}
            else {}
        ),
        "evidence_source": source,
        **isolation,
        **({"validation_boundary_digest": record["validation_boundary_digest"]} if "validation_boundary_digest" in record else {}),
        "disposition": decision["disposition"],
        "reasons": decision["reasons"],
        **{key: decision[key] for key in ("scheduling_gate", "formal_reuse", "replacement_node_ids") if key in decision},
    }


def _delivery_history_artifact(root: Path, entry: dict[str, Any]) -> tuple[ControlReference, bytes]:
    """Bind the plan to the exact bytes published alongside its lifecycle document."""
    content = (canonical_json(entry) + "\n").encode()
    digest = digest_bytes(content)
    return ControlReference(str(root / f"delivery-history.{digest[7:]}.json"), digest), content


def _replaced_review_decision(evidence_id: str, replacements: list[dict[str, Any]]) -> dict[str, Any]:
    """Tie an earlier judgment to the fresh nodes responsible for rechecking it."""
    return {
        "disposition": "recheck",
        "reasons": [reason for item in replacements for reason in item["reasons"] if reason["evidence_id"] == evidence_id],
        "replacement_node_ids": [item["node_id"] for item in replacements],
    }


def _delivery_history_record(
    records: dict[str, EvidenceRecord],
    decisions: list[dict[str, Any]],
    sources: Mapping[str, dict[str, Any]],
    transition: MetadataTransition,
    superseded: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Retain the outcomes actually observed before this transition, including negative results."""
    observations = list(superseded)
    by_node = {item["node_id"]: item for item in decisions}
    replacements: dict[str, list[dict[str, Any]]] = {}
    for item in decisions:
        for evidence_id in item.get("replaced_evidence_ids", []):
            replacements.setdefault(evidence_id, []).append(item)
    for node_id, evidence in records.items():
        record = _record_document(evidence)
        replaced = replacements.get(record["evidence_id"], [])
        if replaced:
            decision = _replaced_review_decision(record["evidence_id"], replaced)
        else:
            decision = by_node.get(
                node_id,
                {
                    "disposition": "preserved",
                    "reasons": [{"reason_code": "unchanged-source-inputs", "reason": "The original audit retained its verified reuse binding."}],
                },
            )
        observations.append(_delivery_observation(record, sources[record["evidence_id"]], decision, PurePosixPath(transition.before.repository_root)))
    return {
        "before_state": transition.before.source_state,
        "after_state": transition.after.source_state,
        "transition_kind": _transition_kind(transition),
        **({"post_handoff_verification": _verification_history(transition)} if isinstance(transition, PostHandoffVerification) else {}),
        "observations": observations,
    }


def _history_contracts(record: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Match the planner's requirements and specialist across node and epoch renames."""
    if record["mode"] == "synthesis" and not record.get("requirement_ids"):
        # As in _replacement_lineage, a synthesis is routed by its specialist.
        return [("synthesis", record["skill_id"], "")]
    return [(record["mode"], record["skill_id"], requirement) for requirement in record.get("requirement_ids", [])] or [("", "", record["node_id"])]


def _history_owners(accepted: dict[str, Any], plan: GraphPlan | None) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Require a unique planned synthesis even when only one of several candidates has finished."""
    synthesis: dict[str, list[str]] = {}
    if plan is not None:
        for node in plan.actual_worker_nodes:
            if node.mode == "synthesis" and node.node_id in plan.synthesis_nodes and not node.requirement_ids:
                synthesis.setdefault(node.skill_id, []).append(node.node_id)
    current = {}
    for node_id, record in accepted.items():
        current["", "", node_id] = record
        for contract in _history_contracts(record):
            mode, skill, requirement = contract
            if mode == "synthesis" and not requirement and (synthesis.get(skill) != [node_id] or record["node_id"] != node_id):
                continue
            current[contract] = record
    return current


def _history_resolution(
    observation: dict[str, Any],
    contracts: list[tuple[str, str, str]],
    current_records: dict[tuple[str, str, str], dict[str, Any]],
    excluded: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """Describe all current owners if a formerly coalesced contract has split."""
    owners = []
    exclusions = {}
    for contract in contracts:
        _mode, skill, requirement = contract
        if contract not in current_records and (reason := excluded.get((skill, requirement))) is not None:
            exclusions[requirement] = reason
        else:
            owners.append(current_records.get(contract))
    if not owners:
        return {
            "current_disposition": "user-excluded",
            "current_status": "user-excluded",
            "current_evidence_id": None,
            "current_artifact_digest": None,
            "user_excluded_requirements": exclusions,
        }
    current = {record["node_id"]: record for record in owners if record is not None}
    single = next(iter(current.values()), None) if len(current) == 1 and None not in owners else None
    if any(record is None or record["status"] == "blocked" for record in owners):
        disposition = "awaiting-verification"
    elif single is not None and single["artifact_digest"] == observation["artifact_digest"]:
        disposition = "historical-scheduling-gate" if observation.get("formal_reuse") == "unproven" else "retained"
    else:
        disposition = "rechecked"
    return {
        "current_disposition": disposition,
        "current_status": single["status"] if single is not None else "pending-or-unavailable" if None in owners else "multiple-owners",
        "current_evidence_id": single["evidence_id"] if single is not None else None,
        "current_artifact_digest": single["artifact_digest"] if single is not None else None,
        **({"user_excluded_requirements": exclusions} if exclusions else {}),
        **(
            {"current_owners": [{key: record[key] for key in ("node_id", "evidence_id", "artifact_digest", "status")} for record in current.values()]}
            if current and single is None
            else {}
        ),
    }


def _historical_finding_paths(record: dict[str, Any], repository_root: PurePath | None) -> list[str | None]:
    """Resolve locations against paths the original reviewer inspected or proved reusable."""
    direct, inherited = _finding_read_paths(record, repository_root)
    known = direct | inherited
    return [_finding_source_path(_required_text(finding, "location"), known, repository_root) for finding in record["findings"]]


def _history_finding_groups(observation: dict[str, Any]) -> dict[str | None, list[dict[str, Any]]]:
    """Group findings by the inspected paths recorded when the history was written."""
    paths = observation.get("repository_finding_paths")
    if not isinstance(paths, list) or any(path is not None and not isinstance(path, str) for path in paths):
        msg = "delivery history requires repository_finding_paths for audit findings"
        raise ValueError(msg)
    grouped: dict[str | None, list[dict[str, Any]]] = {}
    for path, finding in zip(paths, observation["findings"], strict=True):
        grouped.setdefault(path, []).append(finding)
    return grouped


def _history_finding_resolutions(
    observation: dict[str, Any],
    current: dict[tuple[str, str, str], dict[str, Any]],
    excluded: dict[tuple[str, str], str],
    scope: dict[tuple[str, str, str], dict[str, str]],
    repository_root: PurePath | None = None,
) -> Iterator[dict[str, Any]]:
    """Require substantive coverage of the finding's file by each applicable specialist."""
    contracts = _history_contracts(observation)
    if observation["mode"] not in {"audit", "independent-review"} or not observation["findings"]:
        yield {**_history_resolution(observation, contracts, current, excluded), "findings": observation["findings"]}
        return
    groups = _history_finding_groups(observation)
    reads = {contract: _finding_read_paths(current[contract], repository_root) for contract in contracts if contract in current}
    for path, findings in groups.items():
        owners = {}
        exclusions = []
        inherited = False
        for contract in contracts:
            _mode, skill, requirement = contract
            record = current.get(contract)
            if path is not None and (rule := scope.get((skill, requirement, path))) is not None:
                exclusions.append(rule)
            elif record is not None and path in reads[contract][0]:
                owners[contract] = record
            elif record is not None and path in reads[contract][1]:
                owners[contract] = record
                inherited = True
        resolution = _history_resolution(observation, contracts, owners, excluded)
        if inherited and resolution["current_disposition"] == "rechecked":
            resolution["current_disposition"] = "retained"
        yield {
            **resolution,
            "findings": findings,
            "repository_finding_paths": [path] * len(findings),
            **({"review_scope_exclusions": exclusions} if exclusions else {}),
        }


def _independent_history_artifacts(plan: GraphPlan, publication: _ContinuationOutputs | None) -> set[str]:
    """Forbid prior conclusions even when a resume has not published its new history file yet."""
    if not any(node.mode == "independent-review" for node in plan.actual_worker_nodes):
        return set()
    pending = publication.pending_history if publication else None
    selectors = set()
    for reference in plan.delivery_history:
        selectors.add(reference.path)
        entry = _read_delivery_history(reference, pending=pending)
        for item in entry["observations"]:
            if item["mode"] == "independent-review":
                # Older history entries predate explicit sealed-payload selectors.
                selectors.update(item.get("forbidden_artifacts") or forbidden_artifacts("", {item["node_id"]: item["evidence_source"]}))
    return selectors


def _read_delivery_history(reference: ControlReference, *, pending: tuple[ControlReference, bytes] | None = None) -> dict[str, Any]:
    """Read only the immutable history selected by the current plan."""
    content = pending[1] if pending is not None and pending[0] == reference else read_control_file(Path(reference.path))
    if digest_bytes(content) != reference.digest:
        msg = f"delivery history differs from its recorded digest: {reference.path}"
        raise ValueError(msg)
    return parse_json_object(content)


def _historical_delivery(
    history: tuple[ControlReference, ...], accepted: dict[str, Any], current_state: tuple[str, str, str], plan: GraphPlan | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve each distinct historical finding or validation outcome against its current owners."""
    observations: dict[tuple[str, str], dict[str, Any]] = {}
    blocked_attempts: dict[tuple[str, str, str], dict[str, Any]] = {}
    verifications = []
    for reference in history:
        entry = _read_delivery_history(reference)
        if verification := entry.get("post_handoff_verification"):
            verifications.append(verification)
        for observation in entry["observations"]:
            if observation["mode"] == "validation" or observation["findings"]:
                observations[observation["node_id"], observation["artifact_digest"]] = observation
            for contract in _history_contracts(observation):
                if observation["status"] == "blocked":
                    blocked_attempts[contract] = observation
                else:
                    blocked_attempts.pop(contract, None)
    current = _history_owners(accepted, plan)
    routing = plan.routing_decisions if plan else ()
    scope_exclusions = plan.review_scope_exclusions if plan else ()
    binding = plan.review_lifecycle.run_control if plan else None
    repository_root = run_control_repository(binding) if history and binding is not None else None
    excluded = {(item.skill_id, item.requirement_id): item.reason for item in routing if item.disposition == "user-excluded"}
    routes = {item.catalog_id: item for item in routing}
    scope = {(route.skill_id, route.requirement_id, rule["path"]): rule for rule in scope_exclusions if (route := routes.get(rule["catalog_id"])) is not None}
    result = []
    for _, observation in sorted(observations.items()):
        contracts = _history_contracts(observation)
        attempts = {
            attempt["artifact_digest"]: attempt for contract in contracts if (attempt := blocked_attempts.get(contract)) is not None and attempt != observation
        }
        result.extend(
            {
                **observation,
                **resolution,
                **({"blocked_rechecks": list(attempts.values())} if attempts else {}),
                "source_content": "unchanged" if tuple(observation["observed_source_state"][:2]) == current_state[:2] else "changed",
            }
            for resolution in _history_finding_resolutions(observation, current, excluded, scope, repository_root)
        )
    return result, verifications


def _refresh_scoped_source_plan(plan: GraphPlan, capture: dict[str, Any]) -> GraphPlan:
    """Recheck the content-derived routing input before carrying a plan to an edited capture."""
    verify_live_source(capture)
    if plan.captured_python_example_paths != _text_list(capture, "captured_python_example_paths"):
        msg = "the edited capture no longer proves the plan's routing applicability; restart the review and replan from the edited capture"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    return replace(plan, captured_path_line_bounds=tuple(sorted(capture["captured_path_line_bounds"].items())))


def _continuation_authorization(plan: GraphPlan, dispatch: dict[str, Any]) -> str:
    """A verification stays review-only across budget extensions until a new repair epoch issues fresh dispatches."""
    policy = plan.review_lifecycle
    binding = require_run_control(policy.run_control)
    while True:
        generation = verify_run_control(binding)
        if policy.repairs_completed > generation["policy"]["repairs_completed"]:
            break
        if "verification_request" in generation:
            return "review-only"
        if generation["parent"] is None:
            break
        binding = replace(binding, generation=ControlReference.from_document(generation["parent"]))
    return _required_text(dispatch, "authorization")


def _sealed_worker_metadata(metadata: dict[str, Any], payload_path: Path, payload_bytes: bytes) -> tuple[Path, dict[str, Any]]:
    """Bind the exact worker submission to its immutable, content-addressed copy."""
    digest = digest_bytes(payload_bytes)
    sealed = payload_path.with_name(f"{payload_path.stem}.{digest.removeprefix('sha256:')}.sealed{payload_path.suffix}")
    return sealed, {
        **metadata,
        "worker_payload_byte_count": len(payload_bytes),
        "worker_payload_digest": digest,
        "worker_payload_path": str(sealed),
        "worker_payload_staging_path": str(payload_path),
    }


def _validation_boundary_logs(dispatch: dict[str, Any], workspace: dict[str, Any]) -> list[dict[str, str]]:
    """Require a readable archived copy of every observed log before allowing replay."""
    records = _workspace_snapshot(workspace, "records")
    logs = [item["path"] for item in dispatch["validation_unit"]["allowed_artifacts"] if item["kind"] == "log" and records[item["path"]].exists]
    archives = [{key: _required_text(item, key) for key in item} for item in _records(workspace, "validation_log_archives")]
    root = Path(dispatch["validation_observations"]["after"]["workspace_path"]).parent / "validation-log-history"
    for name, archive in zip(logs, archives, strict=True):
        path = Path(archive["path"])
        if (
            path.parent != root
            or path.resolve() != path
            or archive["node_id"] != dispatch["node_id"]
            or archive["evidence_id"] != dispatch["evidence_id"]
            or archive["original_path"] != str(Path(dispatch["repository_root"]) / name)
            or archive["original_digest"] != records[name].digest
            or archive["original_digest_mode"] != records[name].snapshot_mode
            or (records[name].snapshot_mode == "content-sha256-v1" and archive["digest"] != records[name].digest)
            or _archived_log_digest(path) != archive["digest"]
        ):
            msg = f"validation log archive differs from the after snapshot: {name}"
            raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    return archives


def _selection_log_matches(archive: dict[str, str], expected: set[bytes]) -> bool:
    """Read at most one complete NUL-delimited inventory and one extra byte."""
    if archive["original_digest_mode"] != "content-sha256-v1":
        return False
    size = sum(len(name) + 1 for name in expected)
    with open_regular_file(Path(archive["path"]), requirement="expected a regular validation log archive") as stream:
        data = stream.read(size + 1)
    if len(data) != size or digest_bytes(data) != archive["digest"] or (data and not data.endswith(b"\0")):
        return False
    return set(data.split(b"\0")[:-1]) == expected


def _replaced_retry_logs(dispatch: dict[str, Any], after: dict[str, Any]) -> set[str]:
    """A reserved retry may atomically replace its inventory without changing its bytes."""
    if not dispatch.get("execution_recovery", {}).get("reserved_workspace_digest"):
        return set()
    _verify_retry_start(dispatch, dispatch["workspace_before"])
    previous = {item["path"]: item["log_instance"] for item in dispatch["workspace_before"] if "log_instance" in item}
    return {
        item["path"]
        for item in _records(after, "records")
        if "log_instance" in item
        and item["path"] in previous
        and parse_sha256_digest(item["log_instance"], "new log identity") != parse_sha256_digest(previous[item["path"]], "previous log identity")
    }


def _observed_validation_selection(
    payload: dict[str, Any], archives: list[dict[str, str]], before: ReviewSourceSnapshot, dispatch: dict[str, Any], after: dict[str, Any]
) -> bool:
    """Require each selecting execution to supply its own fresh, archived enumeration."""
    commands = {item.get("command") for item in payload.get("git_dependencies", []) if item["kind"] == "input-selection"}
    if not commands:
        return False
    root = Path(before.repository_root)
    expected = {os.fsencode(name) for name in before.repository_selection_paths}
    logs = {item["original_path"]: item for item in archives}
    previous = _workspace_snapshot(dispatch, "workspace_before")
    replaced = _replaced_retry_logs(dispatch, after)
    executions = [row for row in payload["executions"] if row["command"] in commands]
    counts = Counter(name for row in payload["executions"] for name in row.get("artifact_paths", []))
    return len(executions) == len(commands) and all(
        any(
            counts[name] == 1
            and (archive := logs.get(str(root / name))) is not None
            and name in previous
            and (previous[name].digest != archive["digest"] or name in replaced)
            and _selection_log_matches(archive, expected)
            for name in row.get("artifact_paths", [])
        )
        for row in executions
    )


def _verify_ordinary_selection(
    dispatch: dict[str, Any], payload: dict[str, Any], workspace: dict[str, Any] | None, binding: ContractBinding | None = None
) -> None:
    """Matching endpoint captures cannot prove what a command enumerated during staging."""
    dependencies = {item["kind"] for item in payload.get("git_dependencies", [])}
    # Failed selectors need proof for reuse. Other failures remain available for recovery.
    if payload["status"] != "passed" and not (payload["status"] == "failed" and "input-selection" in dependencies):
        return
    if (
        workspace is not None
        and "next_action" in workspace
        and ("git_dependencies" not in payload or dependencies - {"input-selection"} or (binding and binding.contract.git_inputs) or payload.get("native_ci"))
    ):
        msg = "staging interrupted a Git-dependent validation. Its input selection is unproven. Retain the logs, recapture and revalidate"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
    if "input-selection" not in dependencies:
        return
    # Ordinary compilation requires equal before and after fingerprints,
    # including the captured selection. Use the same proof as recovery.
    if workspace is None:
        msg = (
            "input selection requires sealed workspace observations. Direct compile-validation cannot verify them. "
            "Use compile-node with the persisted payload, both captures and --workspace-before and --workspace-after. "
            "Preserve the existing logs and timing receipts."
        )
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    expected = source_snapshot(dispatch["source_capture"])
    archives = list(_records(workspace, "validation_log_archives"))
    if _observed_validation_selection(payload, archives, expected, dispatch, workspace):
        return
    msg = "input selection is unproven. Retain the archived logs, recapture the source and revalidate"
    raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)


def _recovered_validation_entry(original: dict[str, Any]) -> dict[str, Any]:
    """Keep the original worker submission and reserve separate immutable compiler outputs for recovery."""
    entry = dict(original)
    for field in ("artifact_path", "metadata_path", "worker_input_path", "worker_execution_path"):
        path = Path(original[field])
        entry[field] = str(path.with_name(f"{path.stem}.recovered{path.suffix}"))
    return entry


def _recover_staged_validation(
    entry: dict[str, Any], transition: ExternalMetadataTransition, denial: dict[str, Any] | None
) -> tuple[VerifiedValidationRecord, list[dict[str, str]]]:
    """Compile the finished worker's actual observations without accepting it in the old journal."""
    dispatch = dict(entry["dispatch"])
    captures = _validation_captures(dispatch)
    staging = _validation_staging(dispatch, captures["before"], captures["after"])
    if source_snapshot(captures["before"]) != transition.before:
        msg = "validation recovery requires external metadata changes from the same initial capture"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    if staging is not None:
        if staging.after != transition.after:
            ExternalMetadataTransition(staging.after, transition.after).verify()
        dispatch["external_metadata_transitions"] = [*dispatch.get("external_metadata_transitions", []), asdict(staging)]
    unit = _validation_unit(dispatch["validation_unit"])
    required = {*unit.expected_workspace_effects, *(artifact.path for artifact in unit.allowed_artifacts), *_coverage_directories(unit)}
    workspaces = {}
    for phase, capture in captures.items():
        path = Path(dispatch["validation_observations"][phase]["workspace_path"])
        workspace = _read_workspace_observation(path, require_seal=True)
        observed = _capture_fingerprints(capture)
        _verify_workspace_capture(workspace, capture, phase)
        dispatch[f"{phase}_state"] = list(observed)
        dispatch[f"workspace_{phase}"] = _bound_workspace_records(workspace, path, entry["node_id"], _state(dispatch, "source_state"), observed)
        if _workspace_snapshot(workspace, "records").keys() != required:
            msg = f"validation recovery requires the complete dispatched {phase} workspace inventory"
            raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
        workspaces[phase] = workspace
    archives = _validation_boundary_logs(dispatch, workspaces["after"])
    dispatch["source_capture"] = captures["after"]
    payload_path = Path(entry["worker_payload_path"])
    payload_bytes = _read_regular_file_no_follow(payload_path)
    payload = parse_json_object(payload_bytes)
    require_schema(payload, VALIDATION_PAYLOAD_SCHEMA)
    if denial is not None and _required_text(denial, "diagnostic") not in payload["limitations"]:
        msg = "coordinator denial must match the blocked worker's exact diagnostic"
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    timing = completed_timing(dispatch, payload["executions"], blocked=payload["status"] == "blocked", prelaunch_denial=denial)
    if _observed_validation_selection(payload, archives, transition.before, dispatch, workspaces["after"]):
        timing["selection_verified"] = True
    if timing.get("launch_blocked") and dispatch["workspace_before"] != dispatch["workspace_after"]:
        msg = "a blocked launch requires an unchanged validation workspace"
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    boundary = _TimedValidationBoundary(captures, workspaces, timing)
    content, metadata = compile_validation({"dispatch": dispatch, "payload": payload}, boundary=boundary)
    sealed, metadata = _sealed_worker_metadata(metadata, payload_path, payload_bytes)
    artifact_path, metadata_path = Path(entry["artifact_path"]), Path(entry["metadata_path"])
    _write_bytes_atomically_once(sealed, payload_bytes, mode=0o444)
    _write_bytes_atomically_once(artifact_path, content, mode=0o444)
    _write_bytes_atomically_once(metadata_path, (canonical_json(metadata) + "\n").encode(), mode=0o444)
    entry_bytes = _json_bytes(entry)
    _write_bytes_atomically_once(Path(entry["worker_input_path"]), entry_bytes, mode=0o444)
    _write_bytes_atomically_once(Path(entry["worker_execution_path"]), execution_view_bytes(entry, entry_bytes), mode=0o444)
    return load_validation_record(metadata_path=metadata_path, artifact_path=artifact_path), archives


def _recover_inflight_validations(
    plan: GraphPlan, transition: MetadataTransition, entries: dict[str, dict[str, Any]], journal: _JournalEvidence, document: dict[str, Any]
) -> dict[str, list[dict[str, str]]]:
    """Add finished attempts to the evidence considered for this continuation only."""
    recovered = {}
    if not isinstance(transition, ExternalMetadataTransition):
        return recovered
    state = _state(document, "source_state")
    denials = _records(document, "prelaunch_denials")
    by_node = {_required_text(item, "node_id"): item for item in denials}
    eligible = {node.node_id for node in plan.actual_worker_nodes if node.mode == "validation" and journal.state.get(node.node_id) == "in-flight"}
    if len(by_node) != len(denials) or not by_node.keys() <= eligible:
        msg = "prelaunch denials require distinct in-flight validation nodes"
        raise ValueError(msg)
    for node in plan.actual_worker_nodes:
        if node.node_id not in eligible:
            continue
        entry = _recovered_validation_entry(entries[node.node_id])
        try:
            record, archives = _recover_staged_validation(entry, transition, by_node.get(node.node_id))
        except EvaluationBoundaryError:
            raise
        except (OSError, KeyError, ValueError, TypeError) as error:
            msg = f"Retain the timed attempt and complete its dispatched observations and payload before replay: {error}"
            raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg) from error
        source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
        _verify_validation_unit(record, plan, node, state)
        entries[node.node_id] = entry
        recovered[node.node_id] = archives
        journal.records.append(record)
        journal.sources[node.node_id] = source
    return recovered


def _require_journal_prefix(path: Path, current: bytes, prefix: bytes) -> None:
    """Replay may preserve later events but cannot substitute the original history."""
    if not current.startswith(prefix):
        msg = f"retry journal no longer has its original history: {path}"
        raise ValueError(msg)


def _write_metadata_journal(  # noqa: PLR0913 - retain original attempts separately from new acceptances.
    path: Path,
    continuation: dict[str, Any],
    events: tuple[dict[str, Any], ...],
    preserved: dict[str, dict[str, Any]],
    journal: _JournalEvidence,
    *,
    recovered: dict[str, list[dict[str, str]]],
    before_link: Callable[[], None] | None,
) -> None:
    """Only the continuation can accept a recovered attempt that passed applicability checks."""
    blocked = {
        item.record.node_id for item in journal.records if isinstance(item, VerifiedValidationRecord) and item.record.payload.status is ValidationStatus.BLOCKED
    }
    plan = _graph_plan(continuation["plan"])
    source_state = _state(continuation, "source_state")
    if plan.pre_review_validation_nodes:
        content, requests = _metadata_barrier_history(plan, events, preserved)
        for node_id in recovered:
            if node_id in preserved:
                status = "blocked" if node_id in blocked else "accepted"
                requests.append(JournalEventRequest(node_id, status, source=journal.sources[node_id]))
    else:
        content, requests = b"", []
        for node_id in preserved:
            status = ("blocked" if node_id in blocked else "accepted") if node_id in recovered else journal.state[node_id]
            requests.append(JournalEventRequest(node_id, status, source=journal.sources.get(node_id)))
    # Build the entire child before publication. On retry only the timestamps come from
    # the existing journal. Recompute every decision, evidence binding and chain link.
    with exclusive_regular_lock(journal_lock_path(path)):
        existing = ()
        current = None
        if path.exists(follow_symlinks=False):
            current = _read_regular_file_no_follow(path)
            existing, _, _ = _read_execution_journal_content(current, path=path, plan=plan, source_state=source_state)
        for request in requests:
            event, _ = _prepare_journal_event(path, plan=plan, source_state=source_state, request=request, content=content)
            if event["sequence"] <= len(existing) and "recorded_at_unix_ns" in existing[event["sequence"] - 1]:
                event["recorded_at_unix_ns"] = existing[event["sequence"] - 1]["recorded_at_unix_ns"]
                del event["event_digest"]
                event["event_digest"] = digest_json(event)
            content += (canonical_json(event) + "\n").encode()
        _read_execution_journal_content(content, path=path, plan=plan, source_state=source_state)
        if current is not None:
            # The entire chain was verified above. Never rewind subsequent child work.
            _require_journal_prefix(path, current, content)
            if before_link is not None:
                before_link()
            return
        _write_bytes_atomically_once(path, content, mode=0o600, before_link=before_link)


@contextmanager
def _metadata_publication(document: dict[str, Any], transition: MetadataTransition, head: str | None) -> Generator[Callable[[], None] | None]:
    """Allow stops during materialization and reject new parent work before publishing an external change."""
    if not isinstance(transition, (ExternalMetadataTransition, ExternalSourceTransition)):
        yield
        return
    journal = Path(document["journal_path"])
    with exclusive_regular_lock(journal_lock_path(journal)):
        _, _, current = read_execution_journal(journal, plan=_graph_plan(document["plan"]), source_state=_state(document, "source_state"))
        if current != head:
            msg = "parent journal changed during external reconciliation. Resume from its current state in a fresh artifact store"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        _check_metadata_index(transition)
        yield lambda: verify_live_source(document["new_capture"])


def _check_metadata_index(transition: MetadataTransition) -> None:
    """Detect further staging before publishing a continuation or admitting work from it."""
    if (
        isinstance(transition, (ExternalMetadataTransition, AuthorizedGitContextTransition))
        and live_index_fingerprint(Path(transition.after.repository_root)) != transition.after.index_fingerprint
    ):
        msg = "index changed during metadata reconciliation. Retain the evidence and recapture before resuming in a fresh artifact store"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)


def _require_repeatable_doi_plans(plan: GraphPlan, preserved: Mapping[str, object]) -> None:
    """A new dispatch cannot reuse an occupied destination or a stale source binding."""
    for unit in plan.coalesced_validation_units:
        if unit.node_id not in preserved and (doi := unit.doi_plan) is not None:
            try:
                require_fresh_doi_report(Path(doi.request.report))
                doi.verify_snapshot(ParsedBibliography.read(doi.request.inputs))
            except (OSError, ValueError) as error:
                msg = f"DOI validation {unit.node_id} requires a fresh plan and report destination before revalidation: {error}"
                raise ValueError(msg) from error


def _resume_metadata(
    document: dict[str, Any], transition: MetadataTransition, *, verification_policy: ReviewLifecycle | None = None, operation_output_path: Path | None = None
) -> dict[str, Any]:
    """Share publication machinery while retaining distinct transition contracts."""
    root = _metadata_proof_store(document, transition)
    if transition.before.source_state != _current_metadata_state(document):
        msg = "external metadata previous capture differs from the current reviewed state"
        raise ValueError(msg)
    plan = _graph_plan(document["plan"])
    state = _state(document, "source_state")
    entries = _continuation_entries(plan, state, Path(document["dispatches_path"]), Path(document["journal_path"]), operation_output_path)
    events, lifecycle, head = _journal_snapshot(
        Path(document["journal_path"]),
        plan,
        state,
        already_locked=verification_policy is not None,
        inflight_error="external source reconciliation requires quiescent workers" if isinstance(transition, ExternalSourceTransition) else None,
    )
    journal_evidence = _accepted_journal_sources(plan, state, events, entries, include_blocked=True)
    _verify_continuation_instructions(plan, entries, transition)
    recovered = _recover_inflight_validations(plan, transition, entries, journal_evidence, document)
    sources, records = journal_evidence.sources, journal_evidence.records
    by_node = {_record_document(record)["node_id"]: record for record in records}
    # Keep invalidated judgments out of the active records used for acceptance.
    superseded = _replaced_independent_observations(plan, entries, events, state, {key: key for key, status in lifecycle.items() if status == "invalidated"})
    # Exact reuse can supply a record without an executable node or journal event.
    history_sources = ChainMap(
        {_record_document(by_node[node_id])["evidence_id"]: source for node_id, source in sources.items()},
        {item.evidence_id: {"artifact_path": item.artifact_path, "metadata_path": item.metadata_path} for item in plan.audit_reuse_transitions},
    )
    for context in plan.audit_delta_reviews:
        _verify_delta_context(context, entries[context["node_id"]]["dispatch"])
    if isinstance(transition, CommitHandoffTransition):
        plan, transition = _prepare_commit_handoff(document, plan, transition, lifecycle, sources=sources, records=by_node, entries=entries)
    decisions = _metadata_resume_decisions(plan, lifecycle, by_node, transition, require_current_validation=document.get("require_current_validation") is True)
    retained_logs = _retained_validation_logs(by_node, entries, decisions, recovered)
    if retained_logs:
        verify_live_source(document["new_capture"])
    plan, discarded_coverage = _reconcile_metadata_reviews(
        plan, records, transition, Path(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)), decisions
    )
    preserved = {item["node_id"]: entries[item["node_id"]] for item in decisions if item["disposition"] == "preserved"}
    if isinstance(transition, CommitHandoffTransition):
        plan = pin_independent_rechecks(plan, transition, preserved=set(preserved))
    _require_repeatable_doi_plans(plan, preserved)
    first_entry = next(iter(entries.values()), None)
    if first_entry is None:
        msg = "external metadata resume requires a materialized review graph"
        raise ValueError(msg)
    if isinstance(transition, ScopedSourceChange):
        plan = _refresh_scoped_source_plan(plan, document["new_capture"])
        plan = replace(plan, capture_request=capture_request(document["new_capture"]))
    if verification_policy is not None:
        plan = replace(plan, review_lifecycle=verification_policy)
    history_ref, history = _delivery_history_artifact(root, _delivery_history_record(by_node, decisions, history_sources, transition, superseded))
    plan = replace(plan, delivery_history=(*plan.delivery_history, history_ref))
    transitions = [*_records(document, "external_metadata_transitions"), asdict(transition)]
    continuation = json.loads(canonical_json({"plan": asdict(plan), "source_state": list(state), "external_metadata_transitions": transitions}))
    paths = _ContinuationPaths.at(root, profile=plan.execution_profile)
    materialized = materialize_dispatches(
        {
            "plan": continuation["plan"],
            "source_state": list(state),
            "external_metadata_transitions": transitions,
            "artifact_store": str(root / "dispatch" if isinstance(transition, (CommitHandoffTransition, PostHandoffVerification)) else root),
            "repository_root": transition.after.repository_root,
            "authorization": _continuation_authorization(plan, first_entry["dispatch"]),
            "state_verification_command": first_entry["dispatch"]["state_verification_command"],
            "routing_catalog_path": str(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)),
            "sources": _continuation_synthesis_sources(entries),
        },
        preserved_entries=preserved,
        publication=_ContinuationOutputs((*paths.reserved, root / "validation-log-history"), operation_output_path, (history_ref, history)),
    )
    _write_bytes_atomically_once(Path(history_ref.path), history, mode=0o444)
    log_archives = _archive_metadata_validation_logs(by_node, decisions, root, Path(transition.after.repository_root), retained_logs)
    _check_metadata_index(transition)
    for path, content in paths.files(continuation, materialized, document["new_capture"]).items():
        _write_bytes_atomically_once(path, content, mode=0o644)
    with _metadata_publication(document, transition, head) as before_link:
        _write_metadata_journal(paths.journal, continuation, events, preserved, journal_evidence, recovered=recovered, before_link=before_link)
    return {
        "status": "resumed",
        "transition_kind": _transition_kind(transition),
        "lifecycle_input": continuation,
        "dispatch_set": materialized,
        "original_source_state": list(state),
        "current_source_state": list(transition.after.source_state),
        "preserved_node_ids": sorted(preserved),
        "recheck_node_ids": sorted({node.node_id for node in plan.actual_worker_nodes} - set(preserved)),
        "discarded_coverage_node_ids": sorted(discarded_coverage),
        "node_decisions": decisions,
        "validation_log_archives": log_archives,
        "validation_recovery": [
            ValidationRecoveryAction(
                node_id=item["node_id"],
                kind="recover-validation-launch" if item.get("launch_blocked") else "continue-review" if item["disposition"] == "preserved" else "revalidate",
                automatic_retry=False,
                evidence=sources[item["node_id"]],
                scheduling_gate=item.get("scheduling_gate"),
                formal_reuse=item.get("formal_reuse"),
            )
            for item in decisions
            if item["mode"] == "validation"
            and item["node_id"] in sources
            and (item["disposition"] == "recheck" or item.get("scheduling_gate") or item.get("launch_blocked") or item["node_id"] in recovered)
        ],
        "node_counts": {
            "preserved": len(preserved),
            "recheck": len(plan.actual_worker_nodes) - len(preserved),
            "in_flight_pending_verification": sum(lifecycle.get(node_id) == "in-flight" and node_id not in recovered for node_id in preserved),
        },
        "recheck_reason_counts": dict(Counter(reason["reason_code"] for item in decisions if item["disposition"] == "recheck" for reason in item["reasons"])),
        **paths.manifest("capture_path"),
    }


def _replacement_lineage(previous: GraphPlan, current: GraphPlan, sources: dict[str, tuple[dict[str, Any], dict[str, Any]]]) -> list[dict[str, object]]:
    """Map every final executable node to the prior contracts it replaces."""
    contracts = {node.node_id: asdict(node) for node in previous.actual_worker_nodes}
    contracts.update({node_id: record for node_id, (_source, record) in sources.items() if node_id not in contracts})
    return [
        {
            "node_id": node.node_id,
            "replaces_node_ids": [
                node_id
                for node_id, old in contracts.items()
                if old.get("skill_id") == node.skill_id
                and old.get("mode") == node.mode
                and (set(old["requirement_ids"]).intersection(node.requirement_ids) or node.mode == "synthesis")
            ],
        }
        for node in current.actual_worker_nodes
    ]


def _review_stop_reason(document: dict[str, Any], journal: Path | None = None, *, relocation_retry: str | None = None) -> str | None:
    """Resolve shared authority even when callers omit or replace their journal."""
    lifecycle = lifecycle_from_document(document["plan"].get("review_lifecycle"))
    if (marker := _review_control_marker(lifecycle)) is not None:
        record = read_control_document(marker)
        return (
            "budget-generation-superseded: follow the returned child lifecycle"
            if record.get("kind") in {"budget-extension", "post-handoff-verification"}
            else _required_text(record, "stop_reason")
        )
    if lifecycle.stop_reason is not None:
        return lifecycle.stop_reason
    superseded = _audit_replacement_marker(_graph_plan(document["plan"]))
    if superseded.exists() or superseded.is_symlink():
        record = read_control_document(superseded)
        if relocation_retry is not None and record.get("relocation_request") == relocation_retry:
            return None
        path = _required_text(record, "continuation_path")
        if "relocation_request" in record and not Path(path).exists():
            return "validation-plan-superseded: retry the original build directory change to complete publication"
        return "audit-plan-superseded: follow " + path
    return None


def _review_control_marker(lifecycle: ReviewLifecycle) -> Path | None:
    """Every generation shares user stopping and retains its own exhausted boundary."""
    binding = require_run_control(lifecycle.run_control)
    verify_run_control(binding, policy=asdict(lifecycle))
    for marker in control_marker_paths(binding):
        if marker.exists() or marker.is_symlink():
            record = read_control_document(marker)
            if not isinstance(record, dict) or not isinstance(record.get("stop_reason"), str) or not record["stop_reason"].strip():
                msg = "run control terminal marker requires a stopping reason"
                raise ValueError(msg)
            return marker
    extension = Path(binding.generation.path).with_suffix(".extension.json")
    if extension.exists() or extension.is_symlink():
        record = read_control_document(extension)
        if not isinstance(record, dict) or record.get("kind") not in {"budget-extension", "post-handoff-verification"}:
            msg = "run control extension marker requires its committed transition"
            raise ValueError(msg)
        return extension
    return None


def _require_running_review(document: dict[str, Any], journal: Path | None = None, *, relocation_retry: str | None = None) -> None:
    """Raise with the retained stop reason when policy or journal state prevents further review."""
    if (reason := _review_stop_reason(document, journal, relocation_retry=relocation_retry)) is not None:
        msg = f"review stopped: {reason}"
        raise ValueError(msg)


_AUDIT_REPLACEMENT_PREFIX = "audit-replacement-"


def _reserve_control_paths(lifecycle: ReviewLifecycle, paths: Iterable[Path]) -> None:
    """Keep ordinary publications distinct from run authority, including absent markers."""
    binding = lifecycle.run_control
    if binding is None:
        return
    identity = Path(binding.identity.path)
    generation = Path(binding.generation.path)
    admission = identity.with_name("admission.lock")
    reserved = ReviewInputs((identity, admission, generation, *control_marker_paths(binding), generation.with_suffix(".extension.json")))
    # Every plan in this run owns a different replacement marker beside the identity.
    replacement_prefix = report_path_key(identity.with_name(_AUDIT_REPLACEMENT_PREFIX))
    for path in paths:
        conflicts = reserved.overlaps(path)
        if conflicts or report_path_key(path.resolve()).startswith(replacement_prefix):
            owner = "the run admission lock" if admission in conflicts else "shared control markers"
            msg = f"review publication must be distinct from {owner}: {path}"
            raise ValueError(msg)


def _publication_path(document: dict[str, Any], name: str = "") -> Path:
    """Reserve the concrete publication, allowing a shared proof root to contain control files."""
    target = Path(_required_text(document, "artifact_store")).resolve() / name
    _reserve_control_paths(lifecycle_from_document(document["plan"].get("review_lifecycle")), (target,))
    return target


def _review_control_inputs(document: dict[str, Any], args: argparse.Namespace) -> tuple[GraphPlan, dict[str, dict[str, Any]], dict[str, Any], Path]:
    """Bind captures and every prospective write to the signed repository boundary."""
    plan = _graph_plan(document["plan"])
    entries = _dispatches_by_node(read_json_object(args.dispatches), plan=plan, source_state=_state(document, "source_state"))
    roots = {str(Path(_required_text(entry["dispatch"], "repository_root")).resolve()) for entry in entries.values()}
    if len(roots) != 1:
        msg = "review control requires one repository_root from the materialized dispatches"
        raise ValueError(msg)
    repository = Path(roots.pop())
    verify_run_control(plan.review_lifecycle.run_control, repository=repository, policy=asdict(plan.review_lifecycle))
    capture = read_json_object(args.current_capture)
    snapshot = source_snapshot(capture)
    if Path(snapshot.repository_root).resolve() != repository:
        msg = "review control capture repository_root differs from the materialized dispatches"
        raise ValueError(msg)
    journal_paths = (args.journal, journal_lock_path(args.journal), _journal_stop_path(args.journal))
    _reserve_control_paths(plan.review_lifecycle, journal_paths)
    paths = (Path(document["artifact_store"]), *journal_paths, args.output)
    for path in paths:
        resolved = path.resolve()
        if resolved.is_relative_to(repository) or (path == Path(document["artifact_store"]) and repository.is_relative_to(resolved)):
            msg = f"review control artifacts must be outside the reviewed repository: {path}"
            raise ValueError(msg)
    return plan, entries, capture, repository


def _review_control_request_identity(document: dict[str, Any], args: argparse.Namespace, capture: dict[str, Any]) -> str:
    """A corrected output destination does not change an identical control request."""
    return digest_json(
        {"document": document, "journal_path": str(args.journal.resolve()), "dispatches_path": str(args.dispatches.resolve()), "capture": capture}
    )


def _replay_review_control(marker: Path, request_identity: str) -> dict[str, Any]:
    """Recover the original complete cancellation result without stopping twice."""
    stopped = read_control_document(marker)
    if stopped.get("request_identity") != request_identity:
        msg = f"review stopped or control generation superseded: {stopped.get('stop_reason')}"
        raise ValueError(msg)
    retained = read_control_document(Path(_required_text(stopped, "result_path")))
    result = retained.get("result")
    if (
        retained.get("schema_version") != 1
        or retained.get("request_identity") != request_identity
        or not isinstance(result, dict)
        or retained.get("result_identity") != digest_json(result)
        or retained.get("result_identity") != stopped.get("result_identity")
        or result.get("stop_reason") != stopped.get("stop_reason")
    ):
        msg = "review control retained result differs from its stop marker"
        raise ValueError(msg)
    return result


def _write_review_control_output(path: Path, result: dict[str, Any]) -> None:
    """Publish the formatted control result atomically as a read-only artifact."""
    _write_bytes_atomically_once(path, _json_bytes(result), mode=0o444)


def _review_control_output_destination(args: argparse.Namespace, path: Path, *, store: Path | None = None) -> Path:
    """Require a distinct external output path that cannot overwrite control inputs or the journal."""
    output = path.absolute()
    protected = {
        args.journal.resolve(),
        args.dispatches.resolve(),
        args.current_capture.resolve(),
        _journal_stop_path(args.journal).resolve(),
        journal_lock_path(args.journal).resolve(),
    }
    if (store is not None and output.resolve().is_relative_to(store)) or output.resolve() in protected:
        msg = "review control operation-result must be outside the control store and distinct from its inputs and journal"
        raise ValueError(msg)
    return output


def _updated_review_control_policy(document: dict[str, Any], policy: ReviewLifecycle) -> ReviewLifecycle:
    """Apply the requested budget extension, repair, or stop action to a copy of the lifecycle policy."""
    action = document["action"]
    if action == "extend-budget":
        if policy.stop_reason is not None and not policy.stop_reason.startswith("repair-budget-exhausted"):
            msg = f"review stopped: {policy.stop_reason}"
            raise ValueError(msg)
        extension = RepairBudgetExtension(_required_int(document, "additional_epochs"), _required_text(document, "user_authorization"))
        return replace(
            policy, repair_budget=policy.repair_budget + extension.additional_epochs, budget_extensions=(*policy.budget_extensions, extension), stop_reason=None
        )
    if action == "authorize-restart":
        trigger = ComprehensiveRestart.from_document(document["restart_trigger"])
        return replace(policy, comprehensive_restarts=(*policy.comprehensive_restarts, trigger))
    reason = "repair-budget-exhausted: explicit user extension required" if action == "begin-repair" else "user-stop: " + _required_text(document, "reason")
    return replace(policy, stop_reason=reason)


def _continuation_entries(
    plan: GraphPlan, source_state: tuple[str, str, str], dispatches: Path, journal: Path, output: Path | None
) -> dict[str, dict[str, Any]]:
    """Reserve a CLI result against the original grants before a continuation or replay."""
    entries = _dispatches_by_node(read_json_object(dispatches), plan=plan, source_state=source_state)
    if output is not None:
        _reserve_control_paths(plan.review_lifecycle, (output,))
        ReviewInputs((dispatches, journal, journal_lock_path(journal), _journal_stop_path(journal))).require_distinct(output)
        _reserve_publication_paths(plan, entries, (output,))
    return entries


def _reserve_publication_paths(plan: GraphPlan, entries: Mapping[str, dict[str, Any]], paths: Iterable[Path]) -> None:
    """Keep both planned DOI reports and the original shell grants available."""
    protected = ReviewInputs(paths)
    for unit in plan.coalesced_validation_units:
        if unit.doi_plan is not None:
            protected.require_distinct(Path(unit.doi_plan.request.report))
        else:
            dispatch = entries[unit.node_id]["dispatch"]
            for output in dispatch["timing_prerequisite"]["write_paths"]:
                protected.require_distinct(Path(output))


def review_control(document: dict[str, Any], args: argparse.Namespace, *, operation_output_path: Path | None = None) -> dict[str, Any]:
    """Check a batch budget, explicitly extend it, or stop without new audit work."""
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "review-control")
    plan, entries, capture, repository = _review_control_inputs(document, args)
    if operation_output_path is not None:
        if operation_output_path.resolve().is_relative_to(repository):
            msg = "review control operation-result must be outside the reviewed repository"
            raise ValueError(msg)
        operation_output_path = _review_control_output_destination(args, operation_output_path)
        _reserve_control_paths(plan.review_lifecycle, (operation_output_path,))
        _reserve_publication_paths(plan, entries, (operation_output_path,))
    with run_control_lock(plan.review_lifecycle.run_control, journal=args.journal):
        return _review_control_locked(
            document, args, plan=plan, entries=entries, capture=capture, repository=repository, operation_output_path=operation_output_path
        )


def _replayed_extension(
    policy: ReviewLifecycle, args: argparse.Namespace, request_identity: str, marker: Path | None, operation_output_path: Path | None
) -> dict[str, Any] | None:
    """Permit an identical grant retry while preventing sibling budget generations."""
    binding = require_run_control(policy.run_control)
    extension_marker = Path(binding.generation.path).with_suffix(".extension.json")
    if not (extension_marker.exists() or extension_marker.is_symlink()):
        return None
    transition = read_control_document(extension_marker)
    if not isinstance(transition, dict) or transition.get("request_identity") != request_identity:
        msg = "budget generation already extended; use the returned child lifecycle for another extension"
        raise ValueError(msg)
    stop_reason = read_control_document(marker).get("stop_reason") if marker is not None else None
    if isinstance(stop_reason, str) and stop_reason.startswith("user-stop"):
        raise ValueError(f"review stopped: {stop_reason}")
    result = _replay_review_control(extension_marker, request_identity)
    if operation_output_path is not None:
        _review_control_output_destination(args, operation_output_path, store=Path(result["control_result_path"]).parent)
        _write_review_control_output(operation_output_path, result)
    return result


def _extension_base(policy: ReviewLifecycle, marker: Path | None) -> tuple[ReviewLifecycle, dict[str, Any] | None]:
    """A stale plan cannot discard the exhausted generation's completed repair history."""
    if marker is None:
        return policy, None
    terminal = read_control_document(marker)
    retained = _replay_review_control(marker, _required_text(terminal, "request_identity"))
    authoritative = lifecycle_from_document(retained["review_lifecycle"])
    if replace(policy, stop_reason=None) != replace(authoritative, stop_reason=None):
        msg = "budget extension requires the authoritative stopped lifecycle counters and history"
        raise ValueError(msg)
    return authoritative, retained


def _require_control_action_active(action: str, reason: str | None) -> None:
    """Stopping older budget generations remains a run-wide user action."""
    if reason is None:
        return
    if action == "stop" and reason.startswith(("repair-budget-exhausted", "budget-generation-superseded")):
        return
    if action == "extend-budget" and reason.startswith("repair-budget-exhausted"):
        return
    msg = f"review stopped: {reason}"
    raise ValueError(msg)


def _protected_repair_inputs(plan: GraphPlan, root: Path) -> dict[str, dict[str, Any]]:
    """Identify repository guidance and immutable worker inputs before editing."""
    inputs: dict[str, dict[str, Any]] = {}
    for node in plan.actual_worker_nodes:
        context = _required_context_paths(plan, node.requirement_ids) if node.mode == "audit" else ()
        instructions = _applicable_instruction_paths(root, (*node.coverage, *context), node.instruction_paths)
        immutable = {node.skill_path, *node.static_references}
        # Include the original declared spelling even if a repair changed
        # the path or one of its ancestors into a symlink.
        for raw in sorted({*immutable, *node.instruction_paths, *instructions}):
            path = Path(raw)
            if path.is_relative_to(root):
                key = path.relative_to(root).as_posix()
                item = inputs.setdefault(key, {"consumers": [], "interleaved_policy": "verify-and-rebind"})
                item["consumers"].append(node.node_id)
                if raw in immutable or path.name in {"AGENTS.md", "SKILL.md"} or path.suffix != ".md":
                    item["interleaved_policy"] = "stop"
    for decision in plan.routing_decisions:
        if decision.disposition == "exact-evidence-reused":
            for raw in (decision.skill_path, *decision.static_references, *decision.instruction_paths):
                if Path(raw).is_relative_to(root):
                    key = Path(raw).relative_to(root).as_posix()
                    item = inputs.setdefault(key, {"consumers": []})
                    item["consumers"].append(decision.evidence_id)
                    item["interleaved_policy"] = "stop"
    return inputs


def _begin_repair_result(  # noqa: PLR0913 - explicit source, journal and authority boundaries.
    document: dict[str, Any],
    *,
    plan: GraphPlan,
    entries: dict[str, dict[str, Any]],
    capture: dict[str, Any],
    events: tuple[dict[str, Any], ...],
    active: list[str],
) -> dict[str, Any] | None:
    """Check repair eligibility and describe the authorized repair or verification follow-up."""
    policy = plan.review_lifecycle
    followup = document.get("verification_followup")
    if followup is None and policy.repairs_completed >= policy.repair_budget:
        return None
    if active:
        msg = "repair batch requires quiescent execution"
        raise ValueError(msg)
    records = _accepted_journal_sources(plan, _state(document, "source_state"), events, entries).records
    protected = _protected_repair_inputs(plan, Path(capture["repository_root"]))
    if followup is not None:
        previous = verify_followup_origin({**document, "previous_capture": capture}, followup)
        permitted = verify_followup_finding(previous, followup, [_record_document(item) for item in records])
        return {
            "status": "repair-authorized",
            "repair_epoch": policy.repairs_completed,
            "verification_followup": followup,
            "permitted_paths": permitted,
            "protected_inputs": protected,
            "review_lifecycle": asdict(policy),
        }
    return {
        "status": "repair-authorized",
        "repair_epoch": policy.repairs_completed + 1,
        "protected_inputs": protected,
        "review_lifecycle": asdict(policy),
        "validation_reconciliation": _validation_reconciliation(plan, records),
        "next_action": (
            "Inspect validation_reconciliation before repair replanning. Reconcile late requirements with "
            "reconcile-validation-requirements on this source state; carry all resulting obligations into the repair template. "
            "Only dispatch-bound coverage_reuse permits inherited judgments; missing coverage_reuse requires complete owned inspection."
        ),
    }


def _review_control_locked(  # noqa: C901, PLR0913 - serialize source, budget, and journal admission decisions.
    document: dict[str, Any],
    args: argparse.Namespace,
    *,
    plan: GraphPlan,
    entries: dict[str, dict[str, Any]],
    capture: dict[str, Any],
    repository: Path,
    operation_output_path: Path | None,
) -> dict[str, Any]:
    """Bind the control decision to a stable journal while publishing its stop."""
    action = document["action"]
    policy = plan.review_lifecycle
    request_identity = _review_control_request_identity(document, args, capture)
    marker = _review_control_marker(policy)
    if action == "extend-budget" and (result := _replayed_extension(policy, args, request_identity, marker, operation_output_path)) is not None:
        return result
    if (
        operation_output_path is not None
        and marker is not None
        and action in {"stop", "begin-repair"}
        and read_control_document(marker).get("request_identity") == request_identity
    ):
        result = _replay_review_control(marker, request_identity)
        _review_control_output_destination(args, operation_output_path, store=Path(result["control_result_path"]).parent)
        _write_review_control_output(operation_output_path, result)
        return result
    reason = _review_stop_reason(document, args.journal)
    _require_control_action_active(action, reason)
    parent_result = None
    if action == "extend-budget":
        policy, stopped = _extension_base(policy, marker)
        parent_result = stopped["control_result_path"] if stopped is not None else None
    events, state, _head = read_execution_journal(args.journal, plan=plan, source_state=_state(document, "source_state"))
    active = sorted(node_id for node_id, status in state.items() if status == "in-flight")
    previous_state = _current_metadata_state(document)
    replacement = source_snapshot(capture).source_state
    source_restart = action == "authorize-restart" and document["restart_trigger"]["trigger"] == "explicit-user-request" and replacement != previous_state
    if source_restart:
        verify_live_source(capture)
    elif action != "stop" and replacement != previous_state:
        msg = "review control requires the current reviewed capture before authorizing more work"
        raise ValueError(msg)
    if (
        action == "begin-repair"
        and (result := _begin_repair_result(document, plan=plan, entries=entries, capture=capture, events=events, active=active)) is not None
    ):
        if operation_output_path is not None:
            _write_review_control_output(operation_output_path, result)
        return result
    if action in {"extend-budget", "authorize-restart"} and active:
        msg = "review control extension requires quiescent execution"
        raise ValueError(msg)
    policy = _updated_review_control_policy(document, policy)
    if source_restart:
        restart = SourceRestart(
            **asdict(policy.comprehensive_restarts[-1]), previous_repository_state=previous_state[2], replacement_repository_state=replacement[2]
        )
        policy = replace(policy, comprehensive_restarts=(*policy.comprehensive_restarts[:-1], restart))
    if action == "extend-budget":
        binding = require_run_control(policy.run_control)
        policy = replace(policy, run_control=extend_run_control(binding, asdict(policy), parent_result=parent_result))
    records = _accepted_journal_sources(
        plan, _state(document, "source_state"), events, entries, include_blocked=True, check_current_inputs=not source_restart
    ).records
    result = {
        "status": "stopped" if policy.stop_reason is not None else action,
        "review_lifecycle": asdict(policy),
        "stop_reason": policy.stop_reason,
        "cancel_node_ids": active if policy.stop_reason is not None else [],
        "remaining_findings": [
            {"evidence_id": record["evidence_id"], "findings": record.get("findings", [])}
            for record in records
            if isinstance(record, dict) and record.get("findings")
        ],
        "incomplete_node_ids": sorted(node.node_id for node in plan.actual_worker_nodes if state.get(node.node_id) != "accepted"),
        "graph_proof_status": "partial",
    }
    return _publish_review_control(
        document,
        args,
        replace(plan, review_lifecycle=policy),
        events,
        entries,
        result=result,
        repository=repository,
        capture=capture,
        request_identity=request_identity,
        operation_output_path=operation_output_path,
    )


def _publish_review_control(  # noqa: PLR0913
    document: dict[str, Any],
    args: argparse.Namespace,
    plan: GraphPlan,
    events: tuple[dict[str, Any], ...],
    entries: dict[str, dict[str, Any]],
    *,
    result: dict[str, Any],
    repository: Path,
    capture: dict[str, Any],
    request_identity: str,
    operation_output_path: Path | None,
) -> dict[str, Any]:
    """Rebind only lifecycle identity; retain every dispatch and evidence byte."""
    plan_digest = graph_plan_digest(plan)
    store = (Path(document["artifact_store"]).resolve() / f"control-{plan_digest[7:23]}").resolve()
    _reserve_control_paths(lifecycle_from_document(document["plan"]["review_lifecycle"]), (store,))
    _reserve_control_paths(plan.review_lifecycle, (store,))
    if store.is_relative_to(repository) or repository.is_relative_to(store):
        msg = "review control artifact store must be outside the repository"
        raise ValueError(msg)
    lifecycle = {key: value for key, value in document.items() if key in {"source_state", "external_metadata_transitions"}}
    lifecycle["plan"] = json.loads(canonical_json(asdict(plan)))
    migrated = []
    for original in events:
        event = {**original, "plan_digest": plan_digest, "previous_event_digest": migrated[-1]["event_digest"] if migrated else None}
        event.pop("event_digest")
        event["event_digest"] = digest_json(event)
        migrated.append(event)
    _, migrated_head = _fold_execution_journal(plan, _state(document, "source_state"), tuple(migrated))
    if document["action"] == "begin-repair":
        result["handoff_journal_head"] = migrated_head
    dispatches = {"schema_version": 1, "plan_digest": graph_plan_digest(plan), "source_state": document["source_state"], "dispatches": list(entries.values())}
    dispatches["dispatch_set_digest"] = digest_json(dispatches)
    paths = _ContinuationPaths.at(store)
    manifest = paths.manifest("current_capture_path")
    result.update(
        **manifest,
        continuation_path=str(store / "continuation.json"),
        control_result_path=str(store / "result.json"),
        lifecycle_input=lifecycle,
        dispatch_set=dispatches,
    )
    if document["action"] == "authorize-restart" and source_snapshot(capture).source_state != _current_metadata_state(document):
        result["restart_planning"] = {"planning_purpose": "comprehensive-restart", "review_lifecycle": result["review_lifecycle"]}
        result["next_action"] = "Bootstrap current_capture_path with restart_planning and current routing in a fresh artifact store."
    result_identity = digest_json(result)
    retained = {"schema_version": 1, "request_identity": request_identity, "result_identity": result_identity, "result": result}
    outputs = {
        **paths.files(lifecycle, dispatches, capture),
        paths.journal: "".join(canonical_json(event) + "\n" for event in migrated).encode(),
        store / "continuation.json": (canonical_json(manifest) + "\n").encode(),
        store / "result.json": (canonical_json(retained) + "\n").encode(),
    }
    pending = {path: (content, 0o600 if path.name == "execution.jsonl" else 0o444) for path, content in outputs.items()}
    marker_content = (
        (
            canonical_json(
                {
                    "stop_reason": result["stop_reason"],
                    "continuation_path": result["continuation_path"],
                    "request_identity": request_identity,
                    "result_identity": result_identity,
                    "result_path": result["control_result_path"],
                }
            )
            + "\n"
        ).encode()
        if result["stop_reason"] is not None
        else None
    )
    binding = require_run_control(plan.review_lifecycle.run_control)
    verify_run_control(binding, repository=repository, pending_generation=document["action"] == "extend-budget")
    markers = control_marker_paths(binding)
    control_marker = markers[0] if (result["stop_reason"] or "").startswith("user-stop") else markers[1]
    control_marker_content = marker_content
    if document["action"] == "extend-budget":
        previous_binding = require_run_control(_graph_plan(document["plan"]).review_lifecycle.run_control)
        control_marker = Path(previous_binding.generation.path).with_suffix(".extension.json")
        control_marker_content = (
            canonical_json(
                {
                    "kind": "budget-extension",
                    "stop_reason": None,
                    "request_identity": request_identity,
                    "result_identity": result_identity,
                    "result_path": result["control_result_path"],
                    "next_generation": asdict(binding.generation),
                }
            )
            + "\n"
        ).encode()
    _reserve_publication_paths(plan, entries, {*pending, *paths.reserved, _journal_stop_path(args.journal)})
    _publish_review_control_transaction(
        args,
        store,
        pending,
        result,
        marker_content=marker_content,
        operation_output_path=operation_output_path,
        control_marker=control_marker,
        control_marker_content=control_marker_content,
    )
    return result


def _control_marker_may_have_committed(marker: Path, expected: bytes, error: BaseException) -> bool:
    """Roll back only when the attempted marker is absent or belongs to another publication."""
    try:
        return read_control_file(marker) == expected
    except OSError, ValueError:
        # Under the admission lock an absent directory entry proves that
        # nothing committed, even if reading the contents failed ambiguously.
        try:
            marker.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            error.add_note("If the marker is absent once accessible, retry with a fresh artifact store and output.")
        error.add_note("Could not verify the shared marker. Retained the receipt for replay of the same request.")
        return True


def _publish_review_control_transaction(  # noqa: PLR0913
    args: argparse.Namespace,
    store: Path,
    pending: dict[Path, tuple[bytes, int]],
    result: dict[str, Any],
    *,
    marker_content: bytes | None,
    operation_output_path: Path | None,
    control_marker: Path,
    control_marker_content: bytes | None,
) -> None:
    """Publish a complete immutable result and stop, or remove this attempt's writes."""
    marker = _journal_stop_path(args.journal)
    if control_marker_content is not None:
        _preflight_compile_destination(control_marker, control_marker_content)
    outputs: Publications = []
    publication = None
    marker_attempted = False
    try:
        if operation_output_path is not None:
            output = _review_control_output_destination(args, operation_output_path, store=store)
            _write_bytes_atomically_once(output, _json_bytes(result), mode=0o444, tracked=outputs)
        publication = _publish_materialized_writes(store, pending)
        if control_marker_content is not None:
            marker_attempted = True
            _write_bytes_atomically_once(control_marker, control_marker_content, mode=0o444)
    except BaseException as error:
        # The admission lock covers this transaction. An interrupt can arrive
        # after the shared marker commits but before its writer returns.
        if marker_attempted and control_marker_content is not None and _control_marker_may_have_committed(control_marker, control_marker_content, error):
            raise
        if publication is not None:
            with note_cleanup_failure(error, f"Could not roll back control store {store}"):
                rollback_store(store, *publication, error)
                _fsync_directory(store.parent)
        rollback_publications(outputs, error)
        raise
    if marker_content is not None:
        # Shared terminal authority and its complete retained receipt have
        # already committed. A journal-side copy cannot roll them back.
        with suppress(OSError, ValueError):
            _write_bytes_atomically_once(marker, marker_content, mode=0o444)


def _exhausted_mutation(document: dict[str, Any], plan: GraphPlan) -> dict[str, Any]:
    """Commit budget exhaustion under the same run admission boundary as user stopping."""
    binding = require_run_control(plan.review_lifecycle.run_control)
    with run_control_lock(binding):
        marker = _review_control_marker(plan.review_lifecycle)
        if marker == control_marker_paths(binding)[1]:
            return _replay_review_control(marker, digest_json(document))
        _require_running_review(document)
        return _exhausted_mutation_locked(document, plan)


def _exhausted_mutation_locked(document: dict[str, Any], plan: GraphPlan) -> dict[str, Any]:
    """Retain a partial result even when a caller edits past the pre-mutation gate."""
    reason = "repair-budget-exhausted: explicit user extension required"
    stop_path = _publication_path(document, "repair-budget-exhausted.json")
    store = stop_path.parent
    repository = Path(document["previous_capture"]["repository_root"]).resolve()
    verify_run_control(plan.review_lifecycle.run_control, repository=repository)
    if store.is_relative_to(repository) or repository.is_relative_to(store):
        msg = "repair stop artifact store must be outside the repository"
        raise ValueError(msg)
    store.mkdir(parents=True, exist_ok=True)
    sources, journal_head = _mutation_evidence_sources(document, plan)
    result = {
        "status": "stopped",
        "stop_reason": reason,
        "graph_proof_status": "partial",
        "review_lifecycle": asdict(replace(plan.review_lifecycle, stop_reason=reason)),
        "lifecycle_input": {key: document[key] for key in ("plan", "source_state", "external_metadata_transitions") if key in document},
        "incomplete_node_ids": [node.node_id for node in plan.actual_worker_nodes],
        "remaining_findings": [
            {"evidence_id": record["evidence_id"], "findings": record.get("findings", [])} for _source, record in sources.values() if record.get("findings")
        ],
        "previous_capture": document["previous_capture"],
        "unverified_capture": document["new_capture"],
        "preserved_sources": [source for source, _record in sources.values()],
    }
    if "journal_path" in document:
        result["handoff_journal_head"] = journal_head
    else:
        result["handoff_source_digests"] = {node_id: digest_json(record) for node_id, (_source, record) in sources.items()}
    result.update(stop_path=str(stop_path), control_result_path=str(stop_path))
    request_identity = digest_json(document)
    result_identity = digest_json(result)
    retained = {"schema_version": 1, "request_identity": request_identity, "result_identity": result_identity, "result": result}
    binding = require_run_control(plan.review_lifecycle.run_control)
    marker_content = (
        canonical_json({"stop_reason": reason, "request_identity": request_identity, "result_identity": result_identity, "result_path": str(stop_path)}) + "\n"
    ).encode()
    marker = control_marker_paths(binding)[1]
    outputs: Publications = []
    _write_bytes_atomically_once(stop_path, (canonical_json(retained) + "\n").encode(), mode=0o444, tracked=outputs)
    try:
        _write_bytes_atomically_once(marker, marker_content, mode=0o444)
    except BaseException as error:
        if not _control_marker_may_have_committed(marker, marker_content, error):
            rollback_publications(outputs, error)
        raise
    if document.get("journal_path"):
        # The shared generation marker is authoritative. Never clobber an unrelated copy.
        journal = Path(document["journal_path"])
        with suppress(OSError, ValueError):
            _write_bytes_atomically_once(
                _journal_stop_path(journal), (canonical_json({"stop_reason": reason, "stop_path": str(stop_path)}) + "\n").encode(), mode=0o444
            )
    return result


def _continuation_skill_roots(plan: GraphPlan) -> tuple[Path, ...]:
    """Keep captured skill locations when a compatible newer runtime resumes a run."""
    roots = tuple(sorted({Path(node.skill_path).parent.parent for node in plan.actual_worker_nodes}))
    return roots or (DEFAULT_SKILL_ROOT,)


def _verify_guidance_binding(dispatch: dict[str, Any], path: str, identity: GitPathIdentity, *, pending: dict[Path, tuple[bytes, int]] | None = None) -> None:
    """Bind a retained or pending dispatch and its instruction text to the matching capture."""
    manifest = dispatch["instruction_context"]["manifest"]
    manifest_path = Path(manifest["path"])
    corpus = load_manifest(manifest_path, manifest["digest"]) if pending is None else parse_json_object(pending[manifest_path][0])
    (item,) = (item for item in corpus["files"] if item["path"] == path)
    snapshot = Path(item["snapshot_path"])
    content = _read_regular_file_no_follow(snapshot) if pending is None else pending[snapshot][0]
    digest = digest_bytes(content)
    if (
        digest != item["digest"]
        or (path, digest) not in _string_pairs(dispatch, "instruction_digests")
        or git_object_id("blob", content, identity.algorithm) != identity.object_id
    ):
        msg = f"interleaved instruction {path} does not match the capture and dispatch for {dispatch['node_id']}"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


def _interleaved_guidance(document: dict[str, Any], plan: GraphPlan, transition: InterleavedRepairTransition) -> dict[str, list[str]]:
    """Allow only explicitly attributed scoped Markdown with verified historical and live bytes."""
    root = Path(transition.before.repository_root)
    protected = _protected_repair_inputs(plan, root)
    affected = {key: protected[key] for key in transition.repair_paths if key in protected}
    if not affected:
        return {}
    detail = "; ".join(f"{path} ({', '.join(item['consumers'] or ['unknown'])}, {item['interleaved_policy']})" for path, item in affected.items())
    try:
        if any(item["interleaved_policy"] == "stop" for item in affected.values()):
            msg = "skill, static reference or unsupported instruction change"
            raise ValueError(msg)
        if not document.get("dispatches_path") or not document.get("journal_path"):
            msg = "supply the original dispatches_path and journal_path to verify the instruction bindings"
            raise ValueError(msg)
        entries = _dispatches_by_node(read_json_object(Path(document["dispatches_path"])), plan=plan, source_state=_state(document, "source_state"))
        before, after = dict(transition.before.repository_path_fingerprints), dict(transition.after.repository_path_fingerprints)
        for path, item in affected.items():
            identity = GitPathIdentity.parse(before[path])
            for owner in item["consumers"]:
                _verify_guidance_binding(entries[owner]["dispatch"], str(root / path), identity)
            content = _inspection_content(root, path, after)
            if content is None or (root / path).resolve() != root / path:
                msg = f"missing or indirect instruction: {path}"
                raise ValueError(msg)
            content.decode("utf-8")
    except (KeyError, OSError, TypeError, ValueError) as error:
        msg = f"interleaved repair cannot rebind {detail}: {error}"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg) from error
    return {path: item["consumers"] for path, item in affected.items()}


def _verify_rebound_consumers(previous: GraphPlan, current: GraphPlan, root: Path, guidance: dict[str, list[str]]) -> None:
    """Prevent a changed planning template from silently dropping a guidance obligation."""
    for path, consumers in guidance.items():
        for node in previous.actual_worker_nodes:
            if node.node_id in consumers and not any(
                (other.skill_id, other.mode, other.requirement_ids) == (node.skill_id, node.mode, node.requirement_ids)
                and str(root / path) in other.instruction_paths
                for other in current.actual_worker_nodes
            ):
                msg = f"interleaved repair lost the binding for {path} consumed by {', '.join(consumers)}"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


def _interleaved_repair_transition(document: dict[str, Any], plan: GraphPlan) -> InterleavedRepairTransition | None:
    """Parse explicit endpoint attribution before allowing a mixed repair delta."""
    if "interleaved_staging" not in document:
        return None
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "advance-after-mutation")
    if "post_repair_capture" in document:
        msg = "interleaved_staging and post_repair_capture are alternative continuations; supply only actual captures"
        raise ValueError(msg)
    before, after = document["previous_capture"], document["new_capture"]
    try:
        transition = metadata_transition(
            {
                "before": before,
                "after": after,
                "repair_epoch": document["repair_epoch"],
                "repair_paths": sorted(_text_list(document, "changed_paths", required=True)),
                **document["interleaved_staging"],
            }
        )
    except EvaluationBoundaryError as error:
        protected = _protected_repair_inputs(plan, Path(before["repository_root"]))
        paths = changed_identity_keys(_capture_path_fingerprints(before), _capture_path_fingerprints(after))
        detail = "; ".join(f"{path} ({', '.join(protected[path]['consumers'])})" if path in protected else path for path in sorted(paths))
        raise EvaluationBoundaryError(error.kind, f"{error}: {detail}") from error
    if not isinstance(transition, InterleavedRepairTransition):
        msg = "interleaved repair attribution did not produce a repair transition"
        raise TypeError(msg)
    return transition


def _interleaved_repair_history(
    document: dict[str, Any], sources: dict[str, tuple[dict[str, Any], dict[str, Any]]], transition: InterleavedRepairTransition
) -> bytes:
    """Read and serialize all historical inputs before publishing a continuation."""
    history = {
        "transition": asdict(transition),
        "previous_capture": document["previous_capture"],
        "new_capture": document["new_capture"],
        "previous_plan": document["plan"],
        "previous_metadata_transitions": document.get("external_metadata_transitions", []),
        "historical_evidence": [
            {
                "source": source,
                "record": record,
                "files": {
                    key: {"path": source[key], "digest": digest_bytes(_read_regular_file_no_follow(Path(source[key])))}
                    for key in ("artifact_path", "metadata_path")
                },
            }
            for source, record in sources.values()
        ],
        "previous_execution": {
            key: _read_regular_file_no_follow(Path(document[key])).decode() for key in ("journal_path", "dispatches_path") if key in document
        },
        "missing_intermediate_capture": True,
    }
    return _json_bytes(history)


def _retain_interleaved_repair(result: dict[str, Any], history: bytes) -> dict[str, Any]:
    """Retain actual history and expose a small, directly executable continuation."""
    store = Path(result["lifecycle_input_path"]).parent
    history_path = store / "repair-transition.json"
    _write_bytes_atomically_once(history_path, history, mode=0o444)
    action = NextReadyAction(
        tuple(
            runtime_command(
                Path(__file__),
                "next-ready",
                "--input",
                result["lifecycle_input_path"],
                "--dispatches",
                result["dispatches_path"],
                "--journal",
                result["journal_path"],
                "--current-capture",
                result["capture_path"],
                "--output-dir",
                str(store / "ready"),
            )
        )
    )
    return {
        **result,
        "transition_kind": "interleaved-repair-and-staging",
        "current_source_state": result["new_source_state"],
        "repair_transition_path": str(history_path),
        "next_action": asdict(action),
    }


def _require_followup_gates(previous: GraphPlan, current: GraphPlan, repository: str) -> None:
    """A correction must still pass every early check before review resumes."""

    def gates(plan: GraphPlan) -> dict[str, dict[str, Any]]:
        required = {}
        for unit in plan.coalesced_validation_units:
            if unit.node_id not in plan.pre_review_validation_nodes:
                continue
            identity = obligation_identity(_planned_validation_identity(unit), repository)
            del identity["source_state"]
            if unit.doi_plan is not None:
                # Recheck the same input paths with new bytes, line numbers and a fresh report directory.
                request = unit.doi_plan.request
                identity["doi_plan"] = asdict(request.inputs)
                if identity["isolation_root"] == str(Path(request.report).parent):
                    identity["isolation_root"] = "<report directory>"
                    for artifact in identity["allowed_artifacts"]:
                        if artifact["path"] == request.report:
                            artifact["path"] = Path(request.report).name
            required.update(dict.fromkeys(unit.requirement_ids, identity))
        return required

    if not gates(previous).items() <= gates(current).items():
        msg = "verification follow-up must rerun the original pre-review validation"
        raise ValueError(msg)


def advance_after_mutation(document: dict[str, Any], *, operation_output_path: Path | None = None) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    """Close one repair epoch, recapture once, and emit a fresh final-state graph."""
    raw_plan = document.get("plan")
    previous_capture = document.get("previous_capture")
    new_capture = document.get("new_capture")
    planning_template = document.get("planning_template")
    if not isinstance(raw_plan, dict) or not isinstance(previous_capture, dict) or not isinstance(new_capture, dict) or not isinstance(planning_template, dict):
        msg = "advance-after-mutation requires plan, previous_capture, new_capture, and planning_template objects"
        raise TypeError(msg)
    old_plan = _graph_plan(raw_plan)
    if operation_output_path is not None:
        _reserve_control_paths(old_plan.review_lifecycle, (operation_output_path,))
    if document.get("journal_path"):
        journal = Path(document["journal_path"])
        _reserve_control_paths(old_plan.review_lifecycle, (journal, journal_lock_path(journal), _journal_stop_path(journal)))
    old_source_state = _state(document, "source_state")
    if any(unit.source_state != old_source_state for unit in old_plan.coalesced_validation_units):
        msg = "prior plan validation units differ from source_state"
        raise ValueError(msg)
    new_state = _capture_fingerprints(new_capture)
    if new_state == old_source_state:
        msg = "advance-after-mutation requires a source-changing recapture"
        raise ValueError(msg)
    authorization_before = _required_text(document, "authorization_before")
    authorization_after = _required_text(document, "authorization_after")
    if (authorization_before, authorization_after) not in {("review-and-fix", "review-and-fix"), ("review-only", "review-and-fix")}:
        msg = "mutation epochs require review-and-fix authorization, optionally upgraded from review-only"
        raise ValueError(msg)
    epoch = _required_int(document, "repair_epoch")
    if epoch < 1:
        msg = "repair_epoch must be positive"
        raise ValueError(msg)
    if epoch == old_plan.review_lifecycle.repairs_completed + 1 and epoch > old_plan.review_lifecycle.repair_budget:
        return _exhausted_mutation(document, old_plan)
    _require_running_review(document)
    followup = document.get("verification_followup")
    repair_lifecycle = old_plan.review_lifecycle if followup is not None else old_plan.review_lifecycle.next_repair(epoch)
    interleaved = _interleaved_repair_transition(document, old_plan)
    if interleaved is not None:
        repair_lifecycle = replace(repair_lifecycle, interleaved_repair_epochs=(*repair_lifecycle.interleaved_repair_epochs, epoch))
    changed_paths = _mutation_path_delta(document, previous_capture, new_capture, interleaved)
    guidance = _interleaved_guidance(document, old_plan, interleaved) if interleaved is not None else {}
    metadata = metadata_transition({"before": new_capture, "after": document["post_repair_capture"]}) if "post_repair_capture" in document else None
    if metadata is not None and not isinstance(metadata, ExternalMetadataTransition):
        msg = "post-repair staging requires a metadata-only transition"
        raise ValueError(msg)
    captured_paths = _text_list(new_capture, "captured_scope_paths")
    sources, _head = _mutation_evidence_sources(document, old_plan, include_blocked=True)
    if followup is not None:
        previous = verify_followup_origin(document, followup)
        permitted = verify_followup_finding(previous, followup, [record for _source, record in sources.values()])
        if epoch != repair_lifecycle.repairs_completed or interleaved is not None or not set(changed_paths) <= set(permitted):
            msg = "verification follow-up must keep the same repair_epoch and already repaired paths; interleaved staging uses its separate continuation"
            raise ValueError(msg)
    interleaved_history = _interleaved_repair_history(document, sources, interleaved) if interleaved is not None else None
    state_command = _required_text(document, "state_verification_command")
    selection = recapture_selection(state_command, new_capture)
    planning_input = bootstrap_document(new_capture, planning_template, selection=selection)
    captured = frozenset(captured_paths)
    exclusions = {
        (item["catalog_id"], item["path"]): item
        for item in (*old_plan.review_scope_exclusions, *scope_exclusions(planning_input.get("review_scope_exclusions", [])))
        if item["path"] in captured
    }
    planning_input["review_scope_exclusions"] = list(exclusions.values())
    if new_capture["capture_mode"] == "baseline" and not planning_input.get("change_target"):
        planning_input["concrete_change_target"] = bool(captured_head_changes("git", Path(new_capture["repository_root"]), new_capture))
        if planning_input["concrete_change_target"]:
            planning_input["change_target"] = shlex.join(["git", "--no-pager", "diff", previous_capture["head"], "--", "."])
    if planning_input.get("change_target"):
        planning_input["change_target"] = refresh_comparison_scope(planning_input["change_target"], previous_capture, new_capture, selection=selection)
    planning_input["independent_review_after_audits"] = old_plan.independent_review_after_audits or old_plan.delivery_profile == "routine"
    planning_input["review_lifecycle"] = json.loads(canonical_json(asdict(old_plan.review_lifecycle)))
    planning_input["planning_purpose"] = "repair-verification"
    planning_input["authorization"] = authorization_after
    _expire_mutation_reuse(planning_input)
    require_schema(planning_input, PLANNING_SCHEMA)
    repository_root = Path(_required_text(planning_input, "repository_root")).resolve()
    catalog_path = Path(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)).resolve()
    new_plan = plan_from_document(
        planning_input,
        catalog_path=catalog_path,
        skill_roots=_continuation_skill_roots(old_plan),
        repository_root=repository_root,
        delivery_profile=old_plan.delivery_profile,
        observed_metadata_transition=metadata,
        selection=selection,
    )
    if not new_plan.dispatch_allowed:
        msg = "recaptured repair epoch produced a blocked final-state plan: " + "; ".join(new_plan.blockers)
        raise ValueError(msg)
    if followup is not None:
        _require_followup_gates(old_plan, new_plan, str(repository_root))
    invalidated = _mutation_invalidated_nodes(old_plan, new_plan, changed_paths, repository_root, sources)
    _verify_rebound_consumers(old_plan, new_plan, repository_root, guidance)
    reuse_document = (
        {**document, "external_metadata_transitions": [*document.get("external_metadata_transitions", []), asdict(interleaved)]}
        if interleaved is not None
        else document
    )
    new_plan, reuse_decisions = _carry_forward_audits(
        reuse_document, old_plan, new_plan, planning_input, invalidated=invalidated, sources=sources, observed_metadata_transition=metadata
    )
    fresh_consumers = {consumer for consumers in guidance.values() for consumer in consumers}
    delta_sources = {key: value for key, value in sources.items() if key not in fresh_consumers}
    new_plan, coverage_reviews = _plan_delta_audits(reuse_document, old_plan, new_plan, delta_sources)
    suffix = "-verification" if followup is not None else ""
    new_plan = _epoch_scoped_plan(new_plan, epoch, suffix=suffix)
    artifact_store = _publication_path(document, f"repair-epoch-{epoch:03d}{suffix}")
    _require_external_store(artifact_store.parent, repository_root)
    observations = []
    for decision in reuse_decisions:
        if decision["disposition"] == "not-reused" and decision["node_id"] in sources:
            source, record = sources[decision["node_id"]]
            reason = {key: decision[key] for key in ("reason_code", "reason")}
            observations.append(_delivery_observation(record, source, {"disposition": "recheck", "reasons": [reason]}, repository_root))
    repair_history = None
    if observations:
        repair_history = _delivery_history_artifact(
            artifact_store,
            {"before_state": _current_metadata_state(document), "after_state": new_state, "transition_kind": "repair", "observations": observations},
        )
    new_plan = replace(
        new_plan,
        review_lifecycle=repair_lifecycle,
        audit_replacements=old_plan.audit_replacements,
        audit_continuations=old_plan.audit_continuations,
        delivery_history=(*old_plan.delivery_history, repair_history[0]) if repair_history else old_plan.delivery_history,
    )
    reused_ids = {item.evidence_id for item in new_plan.audit_reuse_transitions}
    if interleaved is not None:
        verify_live_source(new_capture)
    continuation = _ContinuationPaths.at(artifact_store, profile=new_plan.execution_profile if metadata is None else None)
    publications = {*continuation.reserved, artifact_store / "repair-transition.json"}
    if "journal_path" in document:
        journal = Path(document["journal_path"])
        publications.update((journal, journal_lock_path(journal), _journal_stop_path(journal), Path(document["dispatches_path"])))
    if metadata is not None:
        # The two stages publish in sequence. Reject a conflicting grant before either one writes.
        staged = artifact_store / "external-metadata"
        publications.update(_ContinuationPaths.at(staged, profile=new_plan.execution_profile).reserved)
        publications.add(staged / "validation-log-history")
    dispatch_set = materialize_dispatches(
        {
            "artifact_store": str(artifact_store),
            "authorization": authorization_after,
            "plan": json.loads(canonical_json(asdict(new_plan))),
            "repository_root": str(repository_root),
            "routing_catalog_path": str(catalog_path),
            "source_state": list(new_state),
            "state_verification_command": state_command,
        },
        publication=_ContinuationOutputs(tuple(publications), operation_output_path, repair_history),
        interleaved=_InterleavedInputs(new_capture, tuple(guidance)) if interleaved is not None else None,
        pending_staging=metadata,
    )
    if repair_history:
        history_ref, content = repair_history
        _write_bytes_atomically_once(Path(history_ref.path), content, mode=0o444)
    lifecycle = json.loads(canonical_json({"plan": asdict(new_plan), "source_state": list(new_state)}))
    for path, content in continuation.files(lifecycle, dispatch_set, new_capture).items():
        _write_bytes_once(path, content)
    _write_bytes_once(continuation.journal, b"")
    old_paths = set(_text_list(previous_capture, "captured_scope_paths"))
    newly_touched_paths = tuple(sorted(set(captured_paths) - old_paths))
    unaffected = tuple(node for node in old_plan.actual_worker_nodes if node.node_id not in invalidated)
    fix_node_id = f"fix-epoch-{epoch:03d}{suffix}"
    result: dict[str, Any] = {
        "authorization_transition": {"after": authorization_after, "before": authorization_before},
        "dispatch_set": dispatch_set,
        "invalidated_nodes": [{"node_id": node_id, "state": "awaiting-replan"} for node_id in invalidated],
        "rebound_instructions": guidance,
        "capture": new_capture,
        "lifecycle_input": lifecycle,
        **continuation.manifest("capture_path"),
        "new_plan": asdict(new_plan),
        "new_source_state": list(new_state),
        "newly_touched_paths": list(newly_touched_paths),
        "old_source_state": list(old_source_state),
        "preserved_evidence": [
            {"node_id": node_id, "source": source, "evidence_id": record["evidence_id"]}
            for node_id, (source, record) in sources.items()
            if record["evidence_id"] in reused_ids
        ],
        "preservation_policy": "verified-unchanged-audit-inputs",
        "proof_limitations": _proof_limitations(new_plan),
        "reused_evidence_ids": sorted(reused_ids),
        "reuse_decisions": sorted(reuse_decisions, key=lambda item: item["node_id"]),
        "audit_reuse_counts": {"retained": len(reused_ids), "scheduled_audits": sum(node.mode == "audit" for node in new_plan.actual_worker_nodes)},
        "validation_reconciliation": _validation_reconciliation(
            new_plan, [record for _source, record in sources.values() if record["evidence_id"] in reused_ids]
        ),
        "coverage_reuse_decisions": [{**item, "node_id": f"repair-epoch-{epoch:03d}{suffix}-" + item["node_id"]} for item in coverage_reviews],
        "unaffected_node_ids": [node.node_id for node in unaffected],
        "repair_epoch": {
            **({"verification_followup": followup} if followup is not None else {}),
            "changed_paths": list(changed_paths),
            "fix_nodes": [{"mode": "fix", "node_id": fix_node_id, "serialized": True}],
            "ordinal": epoch,
            "recapture_count": 1,
        },
        "replacement_lineage": _replacement_lineage(old_plan, new_plan, sources),
        "schema_version": 1,
        "stale_evidence_ids": [
            *(_expected_evidence_id(node, old_plan) for node in old_plan.actual_worker_nodes if _expected_evidence_id(node, old_plan) not in reused_ids),
            *dict.fromkeys(evidence_id for _requirement_id, evidence_id in old_plan.exact_reused_review_evidence if evidence_id not in reused_ids),
        ],
        "status": "advanced",
    }
    if interleaved_history is not None:
        result = _retain_interleaved_repair(result, interleaved_history)
    elif metadata is not None:
        result = _resume_after_repair_metadata(document, result, sources)
    origin_path, origin_record = repair_origin(result)
    _write_bytes_atomically_once(origin_path, (canonical_json(origin_record) + "\n").encode(), mode=0o400)
    return result


def _resume_after_repair_metadata(
    document: dict[str, Any], repair: dict[str, Any], sources: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> dict[str, Any]:
    """Compose two verified transitions without synthesizing captures or changing Git."""
    history_path = Path(repair["lifecycle_input_path"]).parent / "repair-transition.json"
    history = {"previous_capture": document["previous_capture"], "historical_evidence_sources": document.get("sources", []), **repair}
    _write_bytes_atomically_once(history_path, _json_bytes(history), mode=0o444)
    resumed = resume_after_external_metadata(
        {
            **repair["lifecycle_input"],
            "previous_capture": repair["capture"],
            "new_capture": document["post_repair_capture"],
            "dispatches_path": repair["dispatches_path"],
            "journal_path": repair["journal_path"],
            "artifact_store": str(Path(repair["lifecycle_input_path"]).parent / "external-metadata"),
            "routing_catalog_path": document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG),
        }
    )
    resumed_plan = _graph_plan(resumed["lifecycle_input"]["plan"])
    reused_ids = {evidence_id for _requirement, evidence_id in resumed_plan.exact_reused_review_evidence}
    invalidated_nodes = {item["node_id"] for item in repair["preserved_evidence"] if item["evidence_id"] not in reused_ids}
    discarded_coverage = set(resumed["discarded_coverage_node_ids"])
    coverage_recheck = {
        "disposition": "recheck",
        "reason_code": "metadata-dependencies-changed",
        "reason": "External staging requires a fresh Git-sensitive judgment; see node_decisions.",
    }
    return {
        **repair,
        **({"schedule_input_path": resumed["schedule_input_path"]} if "schedule_input_path" in resumed else {}),
        **{
            key: resumed[key]
            for key in (
                "lifecycle_input",
                "dispatch_set",
                "lifecycle_input_path",
                "dispatches_path",
                "journal_path",
                "capture_path",
                "current_source_state",
                "node_decisions",
            )
        },
        "new_plan": resumed["lifecycle_input"]["plan"],
        "replacement_lineage": _replacement_lineage(_graph_plan(document["plan"]), resumed_plan, sources),
        "capture": document["post_repair_capture"],
        "repair_transition_path": str(history_path),
        "reused_evidence_ids": sorted(reused_ids),
        "audit_reuse_counts": {"retained": len(reused_ids), "scheduled_audits": sum(node.mode == "audit" for node in resumed_plan.actual_worker_nodes)},
        "validation_reconciliation": _validation_reconciliation(
            resumed_plan, [record for _source, record in sources.values() if record["evidence_id"] in reused_ids]
        ),
        "invalidated_nodes": [
            {"node_id": node_id, "state": "awaiting-replan"}
            for node_id in sorted({item["node_id"] for item in repair["invalidated_nodes"]} | invalidated_nodes)
        ],
        "unaffected_node_ids": [node_id for node_id in repair["unaffected_node_ids"] if node_id not in invalidated_nodes],
        "reuse_decisions": [
            {
                **item,
                "disposition": "not-reused",
                "reason_code": "metadata-dependencies-changed",
                "reason": "External staging requires a fresh Git-sensitive judgment; see node_decisions.",
            }
            if item["node_id"] in invalidated_nodes
            else item
            for item in repair["reuse_decisions"]
        ],
        "coverage_reuse_decisions": [
            {**item, **coverage_recheck, "units": [{**unit, **coverage_recheck} for unit in item["units"]]} if item["node_id"] in discarded_coverage else item
            for item in repair["coverage_reuse_decisions"]
        ],
        "preserved_evidence": [item for item in repair["preserved_evidence"] if item["evidence_id"] in reused_ids],
        "stale_evidence_ids": sorted(set(repair["stale_evidence_ids"]) | (set(repair["reused_evidence_ids"]) - reused_ids)),
        "transition_kind": "repair-then-observed-external-git-metadata",
    }


def _expected_evidence_id(node: WorkerNode, plan: GraphPlan) -> str:
    """Derive the node's evidence ID, including the attempt identity for a recovered validation."""
    identity = f"{'validation' if node.mode == 'validation' else 'review'}:{node.node_id}"
    unit = next((item for item in plan.coalesced_validation_units if item.node_id == node.node_id), None)
    recovery = next(
        (
            item
            for item in plan.validation_recoveries
            if item["node_id"] == node.node_id
            and (item["checks_started"] or item["failure_kind"] == RELOCATION)
            and unit is not None
            and tuple(item["source_state"]) == unit.source_state
        ),
        None,
    )
    return identity + (":" + recovery["attempt_id"].removeprefix("validation-recovery:") if recovery is not None else "")


def _historical_validation_evidence(evidence: dict[str, Any], plan: GraphPlan, node: WorkerNode) -> bool:
    """Verify an old attempt against the recovery's immutable prior journal."""
    if node.mode != "validation":
        return False
    candidates = [
        item
        for item in plan.validation_recoveries
        if item["node_id"] == node.node_id
        and (item.get("previous_evidence_id") == evidence["evidence_id"] or ("canonical_doi_source" in evidence and item["checks_started"] is False))
    ]
    candidates.sort(key=lambda item: item.get("previous_evidence_id") != evidence["evidence_id"])
    return any(_preserved_validation_evidence(evidence, recovery, node) for recovery in candidates)


def _preserved_validation_evidence(evidence: dict[str, Any], recovery: ValidationRecovery, node: WorkerNode) -> bool:
    """Match full evidence bytes within one verified historical attempt."""
    saved = {}
    for filename in ("lifecycle.json", "execution.jsonl"):
        matches = [item for item in recovery["preserved_files"] if Path(item["path"]).name == filename]
        if len(matches) != 1:
            msg = "historical validation evidence requires one preserved lifecycle and journal"
            raise ValueError(msg)
        content = _read_regular_file_no_follow(Path(matches[0]["path"]))
        if digest_bytes(content) != matches[0]["digest"]:
            msg = "preserved validation recovery evidence changed"
            raise ValueError(msg)
        saved[filename] = content
    lifecycle = parse_json_object(saved["lifecycle.json"])
    previous = _graph_plan(lifecycle["plan"])
    source_state = _state(lifecycle, "source_state")
    if graph_plan_digest(previous) != recovery["previous_plan_digest"] or source_state != tuple(recovery["source_state"]):
        msg = "historical validation evidence differs from its recovery plan"
        raise ValueError(msg)
    events, _state_view, head = _read_execution_journal_content(
        saved["execution.jsonl"], path=Path("execution.jsonl"), plan=previous, source_state=source_state
    )
    if head != recovery["previous_journal_head"]:
        msg = "historical validation evidence differs from its recovery journal"
        raise ValueError(msg)
    return any(event["node_id"] == node.node_id and event["evidence"] == evidence for event in events)


def _verify_doi_journal_source(raw: dict[str, Any], plan: GraphPlan, node: WorkerNode) -> None:
    """Verify optional DOI source pointers through the ordinary evidence compiler."""
    if "canonical_doi_source" not in raw:
        return
    if not any(binding.node_id == node.node_id for binding in plan.software_doi_rechecks):
        msg = "canonical DOI journal source requires a bound follow-up validator"
        raise ValueError(msg)
    fields = {"artifact_path", "metadata_path"}
    supplied = object_fields(raw["canonical_doi_source"], "canonical DOI source", required=fields)
    source = {key: _required_text(supplied, key) for key in fields}
    unit = next((unit for unit in plan.coalesced_validation_units if unit.node_id == node.node_id), None)
    if unit is None:
        msg = "canonical DOI journal source requires a planned validation unit"
        raise ValueError(msg)
    verified, _limitations = _verified_journal_evidence(source, plan=plan, node=node, source_state=unit.source_state)
    if verified != raw:
        msg = "canonical DOI source does not match accepted evidence"
        raise ValueError(msg)


def _journal_evidence(raw: object, *, plan: GraphPlan, node: WorkerNode, status: str, superseded: bool = False) -> dict[str, str] | None:
    """Check whether evidence is permitted for this status and verify its references against the planned node."""
    if raw is None:
        if status == "accepted":
            msg = f"accepted journal event requires verified evidence: {node.node_id}"
            raise ValueError(msg)
        return None
    if not isinstance(raw, dict) or set(raw) - {"canonical_doi_source"} != _JOURNAL_EVIDENCE_KEYS:
        msg = "journal evidence record has unexpected fields"
        raise ValueError(msg)
    record = cast("dict[str, Any]", raw)
    evidence = {name: _required_text(record, name) for name in _JOURNAL_EVIDENCE_KEYS}
    parse_sha256_digest(evidence["artifact_digest"], "journal artifact_digest")
    parse_sha256_digest(evidence["normalized_record_digest"], "journal normalized_record_digest")
    expected_evidence_id = _expected_evidence_id(node, plan)
    changed_identity = evidence["evidence_id"] != expected_evidence_id
    historical = superseded and (changed_identity or "canonical_doi_source" in record) and _historical_validation_evidence(record, plan, node)
    if changed_identity and not historical:
        msg = f"journal evidence ID differs from plan for {node.node_id}"
        raise ValueError(msg)
    valid_statuses = {"passed", "failed", "blocked", "reused", "not-applicable"} if node.mode == "validation" else _REVIEW_STATUSES
    if evidence["evidence_status"] not in valid_statuses:
        msg = f"journal evidence status is invalid for {node.node_id}"
        raise ValueError(msg)
    blocked_status = evidence["evidence_status"] in {"blocked", "not-applicable"}
    if status == "accepted" and blocked_status:
        msg = f"accepted journal event contains blocked evidence: {node.node_id}"
        raise ValueError(msg)
    if status == "blocked" and not blocked_status:
        msg = f"blocked journal event contains non-blocked evidence: {node.node_id}"
        raise ValueError(msg)
    if status not in {"accepted", "blocked"}:
        msg = f"{status} journal event must not contain evidence"
        raise ValueError(msg)
    if not historical:
        _verify_doi_journal_source(raw, plan, node)
    # Historical evidence, including DOI source pointers, was matched exactly
    # against the preserved journal and verified while replaying its own plan.
    return evidence


def _verify_validation_unit(record: VerifiedValidationRecord, plan: GraphPlan, node: WorkerNode, source_state: tuple[str, str, str]) -> None:
    """Prove that a timed result accounts for the exact planned unit, even when it needs rechecking."""
    unit = next((unit for unit in plan.coalesced_validation_units if unit.node_id == node.node_id), None)
    if (
        unit is None
        or record.expectation.validation_unit != unit
        or record.expectation.source_state != source_state
        or record.evidence.evidence_id != _expected_evidence_id(node, plan)
        or record.evidence.requirement_ids != node.requirement_ids
    ):
        msg = f"journal validation evidence differs from plan for {node.node_id}"
        raise ValueError(msg)


def _require_preserved_validation(plan: GraphPlan | None, record: dict[str, Any]) -> None:
    """A recovered execution is admissible only in the continuation that preserved it."""
    for reference in reversed(plan.delivery_history if plan is not None else ()):
        for item in _read_delivery_history(reference)["observations"]:
            if item["node_id"] == record["node_id"] and item["artifact_digest"] == record["artifact_digest"]:
                if item["disposition"] == "preserved" and item.get("validation_boundary_digest") == record["validation_boundary_digest"]:
                    return
                msg = "recovered validation requires revalidation under this plan"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    msg = "recovered validation requires the preserving metadata continuation"
    raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


def _verified_journal_evidence(
    source: dict[str, Any], *, plan: GraphPlan, node: WorkerNode, source_state: tuple[str, str, str], loaded: LoadedEvidenceSource | None = None
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Verify a compiled evidence source for this node and return the journal record and its limitations."""
    bound_source = loaded if loaded is not None else _load_evidence_source(source, require_normalized=True)
    expectation = bound_source.expectation
    evidence = bound_source.evidence
    normalized = bound_source.to_document()
    if normalized is None:  # Defensive for type narrowing after require_normalized.
        msg = f"journal evidence has no normalized record: {node.node_id}"
        raise ValueError(msg)
    if (
        (node.mode == "validation") != isinstance(bound_source, VerifiedValidationRecord)
        or evidence.node_id != node.node_id
        or evidence.evidence_id != _expected_evidence_id(node, plan)
    ):
        msg = f"journal evidence identity differs from plan for {node.node_id}"
        raise ValueError(msg)
    if expectation.source_state != source_state or evidence.fingerprints.expected != source_state:
        msg = f"journal evidence has a different source state: {node.node_id}"
        raise ValueError(msg)
    if evidence.requirement_ids != node.requirement_ids:
        msg = f"journal evidence requirements differ from plan for {node.node_id}"
        raise ValueError(msg)
    if isinstance(bound_source, LoadedReviewSource):
        review = bound_source.evidence
        by_id = {candidate.node_id: candidate for candidate in plan.actual_worker_nodes}
        expected_predecessors = (
            *(_expected_evidence_id(by_id[predecessor_id], plan) for predecessor_id in node.predecessors),
            *_synthesis_reused_evidence_ids(plan, node.node_id),
        )
        if review.skill_id != node.skill_id or review.mode != node.mode or review.predecessor_evidence_ids != expected_predecessors:
            msg = f"journal review evidence differs from plan for {node.node_id}"
            raise ValueError(msg)
    else:
        _verify_validation_unit(bound_source, plan, node, source_state)
        if "validation_boundary_digest" in normalized:
            _require_preserved_validation(plan, normalized)
    limitations = _review_limitation_reasons(normalized)
    record = {
        "artifact_digest": evidence.raw_result_digest,
        "artifact_id": evidence.raw_result_artifact_id,
        "evidence_id": evidence.evidence_id,
        "evidence_status": evidence.status,
        "normalized_record_digest": digest_json(normalized),
    }
    if any(binding.node_id == node.node_id for binding in plan.software_doi_rechecks):
        return {**record, "canonical_doi_source": {key: source[key] for key in ("artifact_path", "metadata_path")}}, limitations
    return record, limitations


def _review_descendants(plan: GraphPlan, node_id: str) -> set[str]:
    """Include audit ordering when invalidating or replacing work, without exposing audit evidence."""
    nodes = _scheduling_nodes(plan.actual_worker_nodes, (), independent_review_after_audits=plan.independent_review_after_audits)
    descendants = {node_id}
    while additions := {node.node_id for node in nodes if set(node.predecessors) & descendants} - descendants:
        descendants.update(additions)
    return descendants


def _journal_affected_nodes(plan: GraphPlan, state: dict[str, str], node_id: str) -> tuple[str, ...]:
    """Return the invalidated node and descendants whose current status requires invalidation."""
    descendants = _review_descendants(plan, node_id)
    return tuple(
        node.node_id
        for node in plan.actual_worker_nodes
        if node.node_id == node_id or (node.node_id in descendants and state.get(node.node_id) in {"accepted", "blocked", "in-flight"})
    )


def _pending_source_audits(plan: GraphPlan, state: dict[str, str], node: WorkerNode) -> list[str]:
    """Apply the same non-semantic audit barrier to scheduling, admission and replay."""
    if not plan.independent_review_after_audits or node.mode != "independent-review":
        return []
    return [audit.node_id for audit in plan.actual_worker_nodes if audit.mode == "audit" and state.get(audit.node_id) != "accepted"]


def _apply_journal_transition(plan: GraphPlan, state: dict[str, str], *, node_id: str, status: str) -> tuple[str, ...]:
    """Check predecessor and lifecycle constraints, update node state, and return affected node IDs."""
    by_id = {node.node_id: node for node in plan.actual_worker_nodes}
    node = by_id.get(node_id)
    if node is None:
        msg = f"journal event references unknown node: {node_id}"
        raise ValueError(msg)
    if status not in _JOURNAL_STATUSES:
        msg = f"invalid journal status {status}"
        raise ValueError(msg)
    current = state.get(node_id)
    if status in {"awaiting-replan", "invalidated"}:
        if current not in {"accepted", "blocked", "in-flight"}:
            msg = f"cannot transition {node_id} to {status} from lifecycle state {current or 'pending'}"
            raise ValueError(msg)
        affected = _journal_affected_nodes(plan, state, node_id)
        for affected_id in affected:
            state[affected_id] = status
        return affected
    allowed_from = {None, "invalidated"} if status == "in-flight" else {None, "in-flight", "invalidated"}
    if current not in allowed_from:
        msg = f"cannot transition {node_id} from {current or 'pending'} to {status}"
        raise ValueError(msg)
    if pending := _pending_source_audits(plan, state, node):
        msg = f"cannot transition {node_id} to {status} with pending source audits: " + ", ".join(pending)
        raise ValueError(msg)
    missing = tuple(predecessor for predecessor in node.predecessors if state.get(predecessor) != "accepted")
    if missing:
        msg = f"cannot transition {node_id} to {status}; missing accepted predecessors: " + ", ".join(missing)
        raise ValueError(msg)
    state[node_id] = status
    return (node_id,)


def _validated_journal_record(  # noqa: PLR0913 - bind both chain and historical-attempt position before accepting a record.
    event: dict[str, Any],
    *,
    expected_sequence: int,
    plan: GraphPlan,
    source_state: tuple[str, str, str],
    previous_digest: str | None,
    superseded: bool,
    expected_plan_digest: str,
) -> tuple[str, str]:
    """Verify journal fields, sequence, plan and source bindings, and evidence before returning node and status."""
    if set(event) - {"recorded_at_unix_ns"} != _JOURNAL_EVENT_KEYS:
        msg = f"journal event {expected_sequence} has unexpected fields"
        raise ValueError(msg)
    if "recorded_at_unix_ns" in event and (type(event["recorded_at_unix_ns"]) is not int or event["recorded_at_unix_ns"] < 0):
        msg = "journal timestamp must be a nonnegative integer"
        raise ValueError(msg)
    if _required_int(event, "schema_version") != 1 or _required_int(event, "sequence") != expected_sequence:
        msg = f"journal event sequence is invalid at record {expected_sequence}"
        raise ValueError(msg)
    if _required_text(event, "plan_digest") != expected_plan_digest or _state(event, "source_state") != source_state:
        msg = f"journal event {expected_sequence} belongs to a different plan or source state; use the matching journal or restart the review"
        raise ValueError(msg)
    if event.get("previous_event_digest") != previous_digest:
        msg = f"journal event {expected_sequence} breaks the digest chain"
        raise ValueError(msg)
    node_id = _required_text(event, "node_id")
    status = _required_text(event, "status")
    node = next((candidate for candidate in plan.actual_worker_nodes if candidate.node_id == node_id), None)
    if node is None:
        msg = f"journal event references unknown node: {node_id}"
        raise ValueError(msg)
    reason = event.get("reason")
    if reason is not None and (not isinstance(reason, str) or not reason.strip() or "\n" in reason):
        msg = f"journal event {expected_sequence} reason must be null or one non-empty line"
        raise ValueError(msg)
    requires_reason = status in {"awaiting-replan", "blocked", "invalidated"}
    if requires_reason != (reason is not None):
        requirement = "requires" if requires_reason else "must not contain"
        msg = f"{status} journal event {requirement} a reason: {node_id}"
        raise ValueError(msg)
    _journal_evidence(event.get("evidence"), plan=plan, node=node, status=status, superseded=superseded)
    return node_id, status


def _fold_execution_journal(plan: GraphPlan, source_state: tuple[str, str, str], events: tuple[dict[str, Any], ...]) -> tuple[dict[str, str], str | None]:
    """Replay the verified event chain and return the resulting node states and last event digest."""
    if not events:
        return {}, None
    state: dict[str, str] = {}
    latest: dict[str, dict[str, Any]] = {}
    last = {event.get("node_id"): event for event in events}
    previous_digest: str | None = None
    expected_plan_digest = graph_plan_digest(plan)
    for expected_sequence, event in enumerate(events, start=1):
        node_id, status = _validated_journal_record(
            event,
            expected_sequence=expected_sequence,
            plan=plan,
            source_state=source_state,
            previous_digest=previous_digest,
            superseded=event is not last[event.get("node_id")],
            expected_plan_digest=expected_plan_digest,
        )
        require_validation_barrier(plan, state, latest, node_id=node_id, status=status)
        affected = _apply_journal_transition(plan, state, node_id=node_id, status=status)
        if _text_list(event, "affected_node_ids") != affected:
            msg = f"journal event {expected_sequence} has incorrect affected nodes"
            raise ValueError(msg)
        event_digest = parse_sha256_digest(event.get("event_digest"), "event_digest")
        unsigned = dict(event)
        unsigned.pop("event_digest")
        if event_digest != digest_json(unsigned):
            msg = f"journal event {expected_sequence} digest does not match its content"
            raise ValueError(msg)
        previous_digest = event_digest
        latest[node_id] = event
    return state, previous_digest


def read_execution_journal(
    path: Path, *, plan: GraphPlan, source_state: tuple[str, str, str], missing_ok: bool = True
) -> tuple[tuple[dict[str, Any], ...], dict[str, str], str | None]:
    """Read, validate, and fold a canonical append-only execution journal."""
    try:
        content = path.read_bytes()
    except FileNotFoundError as exc:
        if not missing_ok:
            msg = f"post-handoff verification requires saved journal outcomes: {path}"
            raise ValueError(msg) from exc
        content = b""
    return _read_execution_journal_content(content, path=path, plan=plan, source_state=source_state)


def _read_execution_journal_content(
    content: bytes, *, path: Path, plan: GraphPlan, source_state: tuple[str, str, str]
) -> tuple[tuple[dict[str, Any], ...], dict[str, str], str | None]:
    """Validate journal bytes already protected by the caller's file lock."""
    if content and not content.endswith(b"\n"):
        msg = f"execution journal ends with a partial record: {path}"
        raise ValueError(msg)
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            msg = f"execution journal contains a blank record at line {line_number}"
            raise ValueError(msg)
        value = parse_json_object(line)
        if not isinstance(value, dict):
            msg = f"execution journal record {line_number} must be an object"
            raise TypeError(msg)
        events.append(value)
    state, head_digest = _fold_execution_journal(plan, source_state, tuple(events))
    return tuple(events), state, head_digest


def _new_journal_evidence(
    request: JournalEventRequest, *, plan: GraphPlan, node: WorkerNode, source_state: tuple[str, str, str]
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """Require verified evidence for acceptance and match any blocked evidence to the requested status."""
    if request.source is None:
        if request.status == "accepted":
            msg = f"accepted journal event requires verified evidence: {request.node_id}"
            raise ValueError(msg)
        return None, ()
    if request.status not in {"accepted", "blocked"}:
        msg = f"{request.status} journal event must not contain evidence"
        raise ValueError(msg)
    evidence, limitations = _verified_journal_evidence(request.source, plan=plan, node=node, source_state=source_state)
    blocked_evidence = evidence["evidence_status"] in {"blocked", "not-applicable"}
    if request.status == "accepted" and blocked_evidence:
        msg = f"accepted journal event contains blocked evidence: {request.node_id}"
        raise ValueError(msg)
    if request.status == "blocked" and not blocked_evidence:
        msg = f"blocked journal event contains non-blocked evidence: {request.node_id}"
        raise ValueError(msg)
    return evidence, limitations


def _new_journal_reason(request: JournalEventRequest, limitations: tuple[str, ...]) -> str | None:
    """Derive a blocked reason from limitations when omitted and enforce the reason policy for each status."""
    reason = request.reason
    if request.status == "blocked" and reason is None:
        reason = "; ".join(limitations) or None
    if request.status in {"awaiting-replan", "blocked", "invalidated"}:
        if not isinstance(reason, str) or not reason.strip() or "\n" in reason:
            msg = f"{request.status} journal event requires a one-line reason: {request.node_id}"
            raise ValueError(msg)
    elif reason is not None:
        msg = f"{request.status} journal event must not contain a reason: {request.node_id}"
        raise ValueError(msg)
    return reason


def _persist_journal_event(stream: Any, path: Path, event: dict[str, Any], *, existing_size: int) -> None:
    """Append one canonical event only at the expected file size and sync it before returning."""
    encoded = (canonical_json(event) + "\n").encode()
    if stream.write(encoded) != len(encoded) or stream.tell() != existing_size + len(encoded):
        msg = f"short write appending execution journal: {path}"
        raise OSError(msg)
    stream.flush()
    os.fsync(stream.fileno())


@contextmanager
def _journal_append(path: Path, *, existed: bool, created_paths: Publications | None = None) -> Generator[Callable[[dict[str, Any], int], None]]:
    """Commit the locked append and its evidence together after the final source checks."""
    rollback: tuple[BinaryIO, int] | None = None

    def append(event: dict[str, Any], existing_size: int) -> None:
        nonlocal rollback
        stream = resources.enter_context(path.open("ab" if existed else "xb"))
        destination = os.fstat(stream.fileno())
        if not stat.S_ISREG(destination.st_mode) or destination.st_nlink != 1:
            msg = f"execution journal requires a regular file with a single link: {path}"
            raise ValueError(msg)
        if stream.seek(0, os.SEEK_END) != existing_size:
            msg = f"execution journal changed during append: {path}"
            raise ValueError(msg)
        rollback = stream, existing_size
        _persist_journal_event(stream, path, event, existing_size=existing_size)
        if not existed:
            _fsync_directory(path.parent)

    with ExitStack() as resources:
        try:
            yield append
        except BaseException as error:
            with note_cleanup_failure(error, f"Could not roll back execution journal {path} and its evidence"):
                if rollback is not None:
                    _rollback_journal_append(path, *rollback, remove_after_truncate=not existed, error=error)
                # A failed rollback can leave the event live. Keep its evidence in that case.
                if created_paths is not None:
                    rollback_publications(created_paths, error)
            raise


def _admission_gates(plan: GraphPlan, latest: dict[str, dict[str, Any]]) -> list[EvidenceRecord]:
    """Load the early passes carried across metadata changes, bound to the current journal."""
    pending = {node: latest[node]["evidence"]["artifact_digest"] for node in plan.pre_review_validation_nodes if latest.get(node, {}).get("evidence")}
    gates: list[EvidenceRecord] = []
    for reference in reversed(plan.delivery_history):
        if not pending:
            break
        for item in _read_delivery_history(reference)["observations"]:
            node = item["node_id"]
            if node not in pending or pending[node] != item["artifact_digest"] or item["disposition"] != "preserved":
                continue
            gate = _load_evidence_source(item["evidence_source"], require_normalized=True)
            if not isinstance(gate, VerifiedValidationRecord) or gate.record.artifact_digest != pending.pop(node):
                msg = f"preserved validation differs from its journal evidence: {node}"
                raise ValueError(msg)
            gates.append(gate)
    return gates


def _prepare_journal_event(  # noqa: PLR0913 - live admission is distinct from historical replay.
    path: Path, *, plan: GraphPlan, source_state: tuple[str, str, str], request: JournalEventRequest, content: bytes, admission: dict[str, Any] | None = None
) -> tuple[dict[str, Any], int]:
    """Validate and build a journal event without committing it."""
    existing_size = len(content)
    events, state, head_digest = _read_execution_journal_content(content, path=path, plan=plan, source_state=source_state)
    node = next((candidate for candidate in plan.actual_worker_nodes if candidate.node_id == request.node_id), None)
    if node is None:
        msg = f"journal event references unknown node: {request.node_id}"
        raise ValueError(msg)
    if request.status not in _JOURNAL_STATUSES:
        msg = f"invalid journal status {request.status}"
        raise ValueError(msg)
    evidence, limitations = _new_journal_evidence(request, plan=plan, node=node, source_state=source_state)
    latest = {event["node_id"]: event for event in events}
    barrier_state = state
    if admission is not None and plan.delivery_history and state.get(request.node_id) != "in-flight" and request.status in {"in-flight", "accepted", "blocked"}:
        barrier_state = _scheduling_barrier_state(admission, plan, state, _admission_gates(plan, latest))
    require_validation_barrier(plan, barrier_state, latest, node_id=request.node_id, status=request.status)
    affected = _apply_journal_transition(plan, state, node_id=request.node_id, status=request.status)
    event: dict[str, Any] = {
        "affected_node_ids": list(affected),
        "evidence": evidence,
        "node_id": request.node_id,
        "plan_digest": events[0]["plan_digest"] if events else graph_plan_digest(plan),
        "previous_event_digest": head_digest,
        "reason": _new_journal_reason(request, limitations),
        "recorded_at_unix_ns": time.time_ns(),
        "schema_version": 1,
        "sequence": len(events) + 1,
        "source_state": list(source_state),
        "status": request.status,
    }
    event["event_digest"] = digest_json(event)
    return event, existing_size


def append_journal_event(path: Path, document: dict[str, Any], request: JournalEventRequest) -> dict[str, Any]:
    """Append one graph-validated lifecycle event and return its canonical record."""
    path = path.resolve()
    in_flight = request.status == "in-flight"
    if in_flight:
        _require_running_review(document, path)
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "journal-append requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(document, "source_state")
    _reserve_control_paths(plan.review_lifecycle, (path, journal_lock_path(path)))
    if not path.parent.is_dir():
        msg = f"execution journal parent directory does not exist: {path.parent}"
        raise ValueError(msg)
    lock = run_control_lock(plan.review_lifecycle.run_control, journal=path) if in_flight else exclusive_regular_lock(journal_lock_path(path))
    with lock:
        if in_flight:
            _require_running_review(document, path)
        try:
            content = path.read_bytes()
            existed = True
        except FileNotFoundError:
            content = b""
            existed = False
        event, existing_size = _prepare_journal_event(path, plan=plan, source_state=source_state, request=request, content=content, admission=document)
        if in_flight:
            _verify_ready_probes(document, plan, None, [request.node_id])
            if transitions := _records(document, "external_metadata_transitions"):
                _check_metadata_index(metadata_transition(transitions[-1]))
        with _journal_append(path, existed=existed) as append:
            append(event, existing_size)
            return event


def _verify_materialized_view(entry: dict[str, Any], node_id: str) -> None:
    """Verify the current worker input and its bound execution instructions."""
    worker_input = Path(_required_text(entry, "worker_input_path"))
    expected_input = _json_bytes(entry)
    if _read_regular_file_no_follow(worker_input) != expected_input:
        msg = f"worker input differs from its materialized dispatch: {node_id} ({worker_input})"
        raise ValueError(msg)
    if _read_regular_file_no_follow(Path(_required_text(entry, "worker_execution_path"))) != execution_view_bytes(entry, expected_input):
        msg = f"worker execution view differs from its canonical dispatch: {node_id}"
        raise ValueError(msg)


def _dispatches_by_node(dispatch_set: dict[str, Any], *, plan: GraphPlan, source_state: tuple[str, str, str]) -> dict[str, dict[str, Any]]:  # noqa: C901
    """Verify the dispatch set against the plan and source state, then index every planned node by ID."""
    _verify_validation_recoveries(plan)
    if _required_int(dispatch_set, "schema_version") != 1:
        msg = "dispatch set has an unsupported schema version"
        raise ValueError(msg)
    if _required_text(dispatch_set, "plan_digest") != graph_plan_digest(plan) or _state(dispatch_set, "source_state") != source_state:
        msg = "dispatch set belongs to a different plan or source state; use the matching dispatches or restart the review"
        raise ValueError(msg)
    expected_digest = _required_text(dispatch_set, "dispatch_set_digest")
    unsigned = dict(dispatch_set)
    unsigned.pop("dispatch_set_digest")
    if expected_digest != digest_json(unsigned):
        msg = "dispatch set digest does not match its content"
        raise ValueError(msg)
    entries: dict[str, dict[str, Any]] = {}
    verified_snapshots: set[RuntimeReference] = set()
    planned_modes = {node.node_id: node.mode for node in plan.actual_worker_nodes}
    for entry in _records(dispatch_set, "dispatches"):
        node_id = _required_text(entry, "node_id")
        dispatch = entry.get("dispatch")
        if node_id in entries or not isinstance(dispatch, dict) or dispatch.get("node_id") != node_id:
            msg = f"dispatch set has an invalid or duplicate node entry: {node_id}"
            raise ValueError(msg)
        if (snapshot := dispatch.get("runtime_snapshot")) is not None:
            reference = RuntimeReference.parse(snapshot)
            if reference not in verified_snapshots:
                verify_snapshot(reference)
                verified_snapshots.add(reference)
        _verify_materialized_view(entry, node_id)
        if planned_modes.get(node_id) == "independent-review":
            _independent_execution(dispatch)
        planned_coverage = next((context for context in plan.audit_delta_reviews if context["node_id"] == node_id), None)
        coverage = dispatch.get("coverage_reuse")
        if (None if coverage is None else _coverage_proof(coverage)) != planned_coverage:
            msg = f"dispatch coverage proof differs from its bound plan: {node_id}"
            raise ValueError(msg)
        shared = dispatch.get("shared_inspection_evidence")
        if isinstance(shared, dict) and "source_packet_path" in shared:
            packet = _read_regular_file_no_follow(Path(_required_text(shared, "source_packet_path")))
            if digest_bytes(packet) != _required_text(shared, "source_packet_digest"):
                msg = f"shared source packet differs from its materialized identity: {node_id}"
                raise ValueError(msg)
        entries[node_id] = entry
    if entries.keys() != planned_modes.keys():
        msg = "dispatch set does not contain exactly the planned nodes"
        raise ValueError(msg)
    return entries


def _explicit_synthesis_reuse_sources(
    plan: GraphPlan, source_state: tuple[str, str, str], entries: dict[str, dict[str, Any]], *, verified_transitions: frozenset[tuple[str, str]] = frozenset()
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Verify same-state source bindings for journal-driven consumers too."""
    reused_ids = {evidence_id for _requirement, evidence_id in plan.exact_reused_review_evidence}
    reused_ids -= {transition.evidence_id for transition in plan.audit_reuse_transitions}
    sources = []
    for source in _continuation_synthesis_sources(entries):
        if source.get("kind") in (None, "review") and _source_path_pair(source) in verified_transitions:
            continue
        bound_source = _load_evidence_source(source, require_normalized=True)
        if bound_source.evidence.evidence_id not in reused_ids:
            continue
        if not isinstance(bound_source, LoadedReviewSource) or bound_source.evidence.status not in {"completed", "no-findings"}:
            msg = "explicit synthesis reuse requires completed review evidence"
            raise ValueError(msg)
        expectation = bound_source.expectation
        if expectation.source_state != source_state:
            msg = "explicit synthesis reuse requires the same source state or a planner-bound audit reuse transition"
            raise ValueError(msg)
        evidence_id = bound_source.evidence.evidence_id
        requirements = {requirement for requirement, reused_id in plan.exact_reused_review_evidence if reused_id == evidence_id}
        identities = [item for item in plan.reused_review_identities if item.evidence_id == evidence_id]
        if {item.requirement_id for item in identities} != requirements or not requirements.issubset(expectation.requirement_ids):
            msg = f"explicit synthesis reuse evidence does not own its routed requirements: {evidence_id}"
            raise ValueError(msg)
        for identity in identities:
            if identity.mode not in {"audit", "independent-review"} or not identity.matches_review(expectation):
                msg = f"explicit synthesis reuse differs from its routed review identity: {identity.requirement_id}"
                raise ValueError(msg)
            if not identity.matches_target(expectation):
                msg = f"explicit synthesis reuse differs from its independent review target or path bounds: {identity.requirement_id}"
                raise ValueError(msg)
        sources.append((source, bound_source.normalized_document()))
    return sources


@dataclass(frozen=True)
class _JournalEvidence:
    """Journal state and verified records from one replay."""

    state: dict[str, str]
    head: str | None
    sources: dict[str, dict[str, Any]]
    records: list[EvidenceRecord]
    reused_sources: list[dict[str, str]]
    mutating_fix_ids: frozenset[str]


def _accepted_journal_sources(  # noqa: PLR0913 - blocked records and live input checks are independent choices.
    plan: GraphPlan,
    source_state: tuple[str, str, str],
    events: tuple[dict[str, Any], ...],
    entries: dict[str, dict[str, Any]],
    *,
    include_blocked: bool = False,
    check_current_inputs: bool = True,
) -> _JournalEvidence:
    """Recover verified source paths and records for accepted nodes and optionally include blocked nodes."""
    state, head = _fold_execution_journal(plan, source_state, events)
    latest = {str(event["node_id"]): event for event in events}
    last_evidence = {str(event["node_id"]): event["evidence"] for event in events if event["evidence"] is not None}
    sources: dict[str, dict[str, Any]] = {}
    records: list[EvidenceRecord] = []
    mutating_fixes: set[str] = set()
    for node in plan.actual_worker_nodes:
        status = state.get(node.node_id)
        blocked_evidence = status == "blocked" and latest[node.node_id]["evidence"] is not None
        include_record = status == "accepted" or (blocked_evidence and include_blocked)
        # Invalidating an immutable fix report revokes its conclusions but cannot undo the source edit.
        if not include_record and not (node.mode == "fix" and node.node_id in last_evidence):
            continue
        entry = entries[node.node_id]
        source = {"artifact_path": entry["artifact_path"], "metadata_path": entry["metadata_path"]}
        loaded = _load_evidence_source(source, require_normalized=True)
        verified, _limitations = _verified_journal_evidence(source, plan=plan, node=node, source_state=source_state, loaded=loaded)
        if verified != last_evidence[node.node_id]:
            msg = f"{status} artifact differs from journal: {node.node_id}"
            raise ValueError(msg)
        if node.mode == "fix" and loaded.evidence.source_mutated:
            mutating_fixes.add(node.node_id)
        if not include_record:
            continue
        record = _loaded_record(loaded)
        if record is not None:
            records.append(record)
        sources[node.node_id] = source
    reused = _verified_reused_sources(plan, source_state, check_current_inputs=check_current_inputs)
    records.extend(record for _source, record in reused)
    verified_transitions = frozenset(_source_path_pair(source) for source, _record in reused)
    for source, record in _explicit_synthesis_reuse_sources(plan, source_state, entries, verified_transitions=verified_transitions):
        sources[record["node_id"]] = source
        records.append(record)
    return _JournalEvidence(state, head, sources, records, [source for source, _record in reused], frozenset(mutating_fixes))


def _scheduling_barrier_state(document: dict[str, Any], plan: GraphPlan, state: dict[str, str], records: Sequence[EvidenceRecord]) -> dict[str, str]:
    """Keep the accepted history, but close the early gate when its inputs drift."""
    effective = state.copy()
    for record in records:
        if (
            isinstance(record, VerifiedValidationRecord)
            and record.record.node_id in plan.pre_review_validation_nodes
            and _metadata_evidence_blockers(document, [record], scheduling_plan=plan)
        ):
            effective[record.record.node_id] = "invalidated"
    return effective


def _probe_snapshot(recovery: ValidationRecovery, filename: str) -> bytes:
    """Read a unique digest-bound observation from the original failed attempt."""
    (item,) = (item for item in recovery["preserved_files"] if Path(item["path"]).name == filename)
    return _recovery_bytes(Path(item["path"]), item["digest"])


def _verify_ready_probes(document: dict[str, Any], plan: GraphPlan, dispatches: dict[str, dict[str, Any]] | None, ready: list[str]) -> None:
    """Require unchanged retry inputs both when scheduled and at journal admission."""
    for recovery in plan.validation_recoveries:
        if recovery["failure_kind"] != "tool-probe-timeout" or recovery["node_id"] not in ready:
            continue
        if dispatches is None:
            original = parse_json_object(_probe_snapshot(recovery, "dispatches.json"))
            (dispatch,) = (item["dispatch"] for item in original["dispatches"] if item["node_id"] == recovery["node_id"])
            _verify_recovery_plan(plan, recovery, _probe_snapshot(recovery, "lifecycle.json"))
        else:
            dispatch = dispatches[recovery["node_id"]]["dispatch"]
        _verify_probe_workspace(dispatch, parse_json_object(_probe_snapshot(recovery, "after-workspace.json"))["records"])
        _verify_probe_source(_probe_snapshot(recovery, "after-capture.json"), dispatch["repository_root"], document)


def _shared_output_blockers(dispatch: dict[str, Any], previous: set[Path]) -> list[str]:
    """Recheck only sealed directory grants that an earlier validator could have changed."""
    shared = {
        path: kind
        for path, kind in dispatch["timing_prerequisite"].get("write_paths", {}).items()
        if kind == "directory" and any(outputs_overlap(Path(path), root) for root in previous)
    }
    return private_output_blockers(shared) if shared else []


def next_ready_nodes(document: dict[str, Any], *, journal_events: tuple[dict[str, Any], ...], dispatch_set: dict[str, Any]) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    """Return only dependency-ready dispatches from a verified execution journal."""
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "next-ready requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(document, "source_state")
    current_source_state = _state(document, "current_source_state")
    if current_source_state != _current_metadata_state(document):
        msg = "next-ready current recapture differs from the plan-bound source state"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    dispatches = _dispatches_by_node(dispatch_set, plan=plan, source_state=source_state)
    journal = _accepted_journal_sources(plan, source_state, journal_events, dispatches)
    if transitions := _records(document, "external_metadata_transitions"):
        latest_transition = metadata_transition(transitions[-1])
        _check_metadata_index(latest_transition)
        if isinstance(latest_transition, (ExternalMetadataTransition, ExternalSourceTransition)) and not journal.mutating_fix_ids:
            verify_live_snapshot(latest_transition.after)
    state = journal.state
    validation_reconciliation = _validation_reconciliation(plan, journal.records)
    metadata_blockers = _metadata_evidence_blockers(document, journal.records)
    barrier_state = _scheduling_barrier_state(document, plan, state, journal.records) if metadata_blockers else state
    accepted = {node_id for node_id, lifecycle in state.items() if lifecycle == "accepted"}
    blocked = {node_id for node_id, lifecycle in state.items() if lifecycle == "blocked"}
    invalidated = {node_id for node_id, lifecycle in state.items() if lifecycle == "invalidated"}
    awaiting_replan = {node_id for node_id, lifecycle in state.items() if lifecycle == "awaiting-replan"}
    in_flight = {node_id for node_id, lifecycle in state.items() if lifecycle == "in-flight"}
    latest = {event["node_id"]: event for event in journal_events}
    blockers = ["blocked nodes prevent completion: " + ", ".join(sorted(blocked))] if blocked else []
    blockers.extend(validation_reconciliation["blockers"])
    blockers.extend(metadata_blockers)
    stop_reason = _review_stop_reason(document)
    if stop_reason is not None:
        blockers.append("review stopped: " + stop_reason)
    resolved_early = journal_resolutions(plan, state, latest)
    failed_early = [
        node_id
        for node_id in plan.pre_review_validation_nodes
        if node_id not in resolved_early and (latest.get(node_id, {}).get("evidence") or {}).get("evidence_status") == "failed"
    ]
    if failed_early:
        blockers.append("pre-review validation failed: " + ", ".join(failed_early))
    pending_validation = sorted(
        {item["validation_unit_id"] for item in validation_reconciliation["requirements"] if item["resolution"] == "planned"} - accepted
    )
    needs_replan = awaiting_replan | journal.mutating_fix_ids
    if needs_replan:
        blockers.append("source mutation requires a fresh plan: " + ", ".join(sorted(needs_replan)))
    ready: list[str] = []
    waiting: list[dict[str, Any]] = []
    previous_outputs = {Path(path) for node_id in accepted for path in dispatches[node_id]["dispatch"].get("timing_prerequisite", {}).get("write_paths", {})}
    for node in () if stop_reason is not None or needs_replan else plan.actual_worker_nodes:
        if node.node_id in accepted | awaiting_replan | blocked | in_flight:
            continue
        if pending_audits := _pending_source_audits(plan, state, node):
            waiting.append({"node_id": node.node_id, "pending_source_audits": pending_audits})
            continue
        barrier = pending_validation_barrier(plan, barrier_state, latest, node.node_id)
        if barrier:
            waiting.append({"node_id": node.node_id, "pre_review_validation_blockers": list(barrier)})
            continue
        if node.mode == "synthesis" and (validation_reconciliation["blockers"] or pending_validation):
            waiting.append({"node_id": node.node_id, "validation_blockers": validation_reconciliation["blockers"], "missing_validators": pending_validation})
            continue
        missing = tuple(predecessor for predecessor in node.predecessors if predecessor not in accepted)
        if missing:
            waiting.append({"missing_predecessors": list(missing), "node_id": node.node_id})
        elif node.mode == "validation" and (timing := timing_blocker(dispatches[node.node_id]["dispatch"])) is not None:
            waiting.append({"node_id": node.node_id, "timing_prerequisite": timing})
        elif node.mode == "validation" and (unsafe := _shared_output_blockers(dispatches[node.node_id]["dispatch"], previous_outputs)):
            waiting.append({"node_id": node.node_id, "preflight_blocker": " ".join(unsafe)})
        else:
            ready.append(node.node_id)
    _verify_ready_probes(document, plan, dispatches, ready)
    node_ids = {node.node_id for node in plan.actual_worker_nodes}
    complete = not blockers and accepted == node_ids
    return {
        "blockers": blockers,
        "stop_reason": stop_reason,
        "complete": complete,
        "journal": {
            "event_count": len(journal_events),
            "head_digest": journal.head,
            "plan_digest": graph_plan_digest(plan),
            "source_state": list(source_state),
        },
        "lifecycle": {
            "accepted_node_ids": sorted(accepted),
            "awaiting_replan_node_ids": sorted(awaiting_replan),
            "blocked_node_ids": sorted(blocked),
            "in_flight_node_ids": sorted(in_flight),
            "invalidated_node_ids": sorted(invalidated),
        },
        "ready_dispatches": [dispatches[node_id] for node_id in ready],
        "ready_node_ids": ready,
        "reused_evidence_ids": [item.evidence_id for item in plan.audit_reuse_transitions],
        "reused_sources": journal.reused_sources,
        "schema_version": 1,
        **({"phase_accounting": phase_accounting(plan, journal_events, dispatches)} if plan.pre_review_validation_nodes else {}),
        "validation_reconciliation": validation_reconciliation,
        "waiting": waiting,
    }


def _coordinator_lane_entry(original: dict[str, Any], store: Path, pending: dict[Path, tuple[bytes, int]]) -> dict[str, Any]:
    """Rebind an unstarted adaptive node and its preflight, preserving outputs."""
    if needs_fresh_judgment(original["dispatch"]):
        msg = "coverage reconciliation requires a fresh worker"
        raise ValueError(msg)
    if original["dispatch"]["mode"] == "independent-review":
        msg = "independent review requires a fresh worker. Wait for available worker capacity and resume the current dispatch."
        raise ValueError(msg)
    if any(Path(original[field]).exists(follow_symlinks=False) for field in ("artifact_path", "metadata_path", "worker_payload_path") if field in original):
        msg = f"coordinator lane node already has execution output: {original['node_id']}"
        raise ValueError(msg)
    entry = json.loads(canonical_json(original))
    node_id = entry["node_id"]
    entry["worker_input_path"] = str(store / f"{node_id}.worker-input.json")
    entry["worker_execution_path"] = str(store / f"{node_id}.execution.json")
    contract_path = store / f"{node_id}.worker-payload-contract.json"
    entry["worker_payload_contract_path"] = str(contract_path)
    dispatch = entry["dispatch"]
    dispatch.update({"execution_location": "coordinator", "worker_created": False, "fresh_context": False})
    if "protocol_input_paths" in dispatch:
        dispatch["protocol_input_paths"] = [entry[field] for field in ("worker_input_path", "worker_execution_path", "worker_payload_contract_path")]
    persistence = dispatch["worker_payload_persistence"]
    persistence["input_path"] = str(contract_path)
    for field in ("command", "review_command", "publish_command"):
        command = persistence[field]
        command[command.index("--input") + 1] = str(contract_path)
    entry["worker_prompt"] = _worker_prompt(entry["result_contract"], dispatch)
    bind_execution_instructions(entry)
    entry_bytes = _json_bytes(entry)
    contract = read_json_object(Path(original["worker_payload_contract_path"]))
    contract["compiler_preflight"] = {"worker_input_path": entry["worker_input_path"], "digest": digest_bytes(entry_bytes)}
    _queue_materialized_write(pending, Path(entry["worker_input_path"]), entry_bytes, mode=0o444)
    _queue_materialized_write(pending, Path(entry["worker_execution_path"]), execution_view_bytes(entry, entry_bytes), mode=0o444)
    _queue_materialized_write(pending, contract_path, _json_bytes(contract), mode=0o444)
    return entry


def schedule_ready(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Publish one capacity-aware adaptive schedule and immutable continuation."""
    _reserve_operation_paths(document, args)
    binding = _graph_plan(document["plan"]).review_lifecycle.run_control
    with run_control_lock(binding, journal=args.journal):
        return _schedule_ready_locked(document, args)


def _schedule_ready_locked(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Select the current lanes without reviving a terminal run."""
    plan = _graph_plan(document["plan"])
    if plan.execution_profile not in {"grouped", "mixed"}:
        msg = "schedule-ready requires an adaptive grouped or mixed profile"
        raise ValueError(msg)
    current = _with_current_capture({**document, "journal_path": str(args.journal)}, args.current_capture)
    source_state = _state(document, "source_state")
    events, _state_view, head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    dispatch_set = read_json_object(args.dispatches)
    ready = next_ready_nodes(current, journal_events=events, dispatch_set=dispatch_set)
    if ready["stop_reason"] is not None:
        result = {**ready, "status": "stopped", "worker_node_ids": [], "coordinator_node_id": None, "cancel_node_ids": ready["lifecycle"]["in_flight_node_ids"]}
        with publish_files_once(_launch_outputs(args, args.output, result, {}), mode=0o444, description="terminal schedule"):
            return result
    entries = {entry["node_id"]: entry for entry in dispatch_set["dispatches"]}
    selection = select_execution_lanes(document, modes={node.node_id: node.mode for node in plan.actual_worker_nodes}, entries=entries, ready=ready)
    lineage = {
        "previous_dispatch_set_digest": dispatch_set["dispatch_set_digest"],
        "previous_dispatches_path": str(args.dispatches.resolve()),
        "journal_head": head,
        "scheduling_input": document,
    }
    source_paths = {"journal_path": str(args.journal.resolve()), "current_capture_path": str(args.current_capture.resolve())}
    # Timing preparation can change lane selection without advancing the journal.
    identity = digest_json({"lineage": lineage, **source_paths, "selection": selection})
    store = _publication_path(document, f"schedule-{identity[7:23]}")
    for root in {_required_text(entry["dispatch"], "repository_root") for entry in entries.values()}:
        _require_external_store(store.parent, Path(root))
    pending: dict[Path, tuple[bytes, int]] = {}
    coordinator_id = selection["coordinator_node_id"]
    if coordinator_id is not None and entries[coordinator_id]["dispatch"]["execution_location"] == "worker":
        entries[coordinator_id] = _coordinator_lane_entry(entries[coordinator_id], store, pending)
        dispatch_set = {**dispatch_set, "dispatches": [entries[entry["node_id"]] for entry in dispatch_set["dispatches"]], "scheduling_lineage": lineage}
        dispatch_set.pop("dispatch_set_digest")
        dispatch_set["dispatch_set_digest"] = digest_json(dispatch_set)
    lifecycle = {
        key: value
        for key, value in document.items()
        if key not in {"artifact_store", "worker_capacity", "creation_failure", "reserved_node_ids", "preflight_blocked_nodes", "worker_requirements"}
    }
    paths = {
        "dispatches_path": str(store / "dispatches.json"),
        "lifecycle_input_path": str(store / "lifecycle.json"),
        "schedule_input_path": str(store / "schedule-input.json"),
        **source_paths,
    }
    selected_ids = [*selection["worker_node_ids"], *([coordinator_id] if coordinator_id is not None else [])]
    schedule_input = {
        **lifecycle,
        "artifact_store": document["artifact_store"],
        "reserved_node_ids": selection["reserved_node_ids"],
        "preflight_blocked_nodes": selection["preflight_blocked_nodes"],
        "worker_requirements": selection["worker_requirements"],
    }
    failure = selection["creation_failure"]
    if failure is not None and failure["node_id"] not in selected_ids:
        if failure["failure_kind"] == "capacity" and failure["attempts"] == 1 and selection["creation_failure_action"] != "bounded-retry":
            failure = {**failure, "retry_ineligible": True}
        schedule_input["creation_failure"] = failure
    lane_blockers = [*selection["creation_failure_blockers"], *selection["capacity_blockers"]]
    result = {
        **ready,
        **selection,
        **paths,
        "status": "scheduled" if selected_ids else ("blocked" if lane_blockers else "waiting"),
        "blockers": [*ready["blockers"], *lane_blockers],
        "ready_node_ids": selected_ids,
        "ready_dispatches": [entries[node_id] for node_id in selected_ids],
        "lineage": lineage,
        "continuation_path": str(store / "continuation.json"),
    }
    for filename, content in (
        ("dispatches.json", dispatch_set),
        ("lifecycle.json", lifecycle),
        ("schedule-input.json", schedule_input),
        ("continuation.json", {**paths, **selection, "lineage": lineage}),
    ):
        _queue_materialized_write(pending, store / filename, _json_bytes(content), mode=0o444)
    _publish_materialization_with_result(store, pending, args.output, result, args)
    return result


def fallback_to_coordinator(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Publish one unstarted adaptive fallback while preserving the current journal."""
    _reserve_operation_paths(document, args)
    binding = _graph_plan(document["plan"]).review_lifecycle.run_control
    with run_control_lock(binding, journal=args.journal):
        return _fallback_to_coordinator_locked(document, args)


def _fallback_to_coordinator_locked(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Rebind one unstarted node only while the review is active."""
    _require_running_review(document, args.journal)
    plan = _graph_plan(document["plan"])
    source_state = _state(document, "source_state")
    current_state = _current_metadata_state(document)
    if _capture_source_state(args.current_capture) != current_state:
        msg = "fallback current capture differs from plan-bound source state"
        raise ValueError(msg)
    if plan.execution_profile not in {"grouped", "mixed"} or document.get("worker_created") is not False:
        msg = "coordinator fallback requires an adaptive profile and worker_created=false"
        raise ValueError(msg)
    reason = _required_text(document, "reason")
    node_id = _required_text(document, "node_id")
    events, state, head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    dispatch_set = read_json_object(args.dispatches)
    entries = _dispatches_by_node(dispatch_set, plan=plan, source_state=source_state)
    records = _accepted_journal_sources(plan, source_state, events, entries, include_blocked=True).records
    if blockers := _metadata_evidence_blockers(document, records, scheduling_plan=plan):
        raise ValueError("; ".join(blockers))
    if node_id not in entries or state.get(node_id) not in {None, "invalidated"}:
        msg = "fallback requires a planned node with an unstarted pending or invalidated current attempt"
        raise ValueError(msg)
    ready = next_ready_nodes({**document, "current_source_state": list(current_state)}, journal_events=events, dispatch_set=dispatch_set)
    if node_id not in ready["ready_node_ids"]:
        msg = f"fallback node is not dependency-ready: {node_id}"
        raise ValueError(msg)
    original = entries[node_id]
    if original["dispatch"]["execution_location"] != "worker":
        msg = f"fallback node is not assigned to a worker: {node_id}"
        raise ValueError(msg)
    identity = digest_json({"dispatch_set_digest": dispatch_set["dispatch_set_digest"], "node_id": node_id, "journal_head": head})
    store = _publication_path(document, f"fallback-{identity[7:23]}")
    pending: dict[Path, tuple[bytes, int]] = {}
    entry = _coordinator_lane_entry(original, store, pending)
    updated = {**dispatch_set, "dispatches": [entry if item["node_id"] == node_id else item for item in dispatch_set["dispatches"]]}
    updated.pop("dispatch_set_digest")
    updated["dispatch_set_digest"] = digest_json(updated)
    lifecycle = {"plan": document["plan"], "source_state": list(source_state)}
    if "external_metadata_transitions" in document:
        lifecycle["external_metadata_transitions"] = document["external_metadata_transitions"]
    dispatches_path = store / "dispatches.json"
    lifecycle_path = store / "lifecycle.json"
    for path, content in ((dispatches_path, updated), (lifecycle_path, lifecycle)):
        _queue_materialized_write(pending, path, _json_bytes(content), mode=0o444)
    _publish_materialized_writes(store, pending)
    return {
        "schema_version": 1,
        "status": "transitioned",
        "node_id": node_id,
        "execution_location": "coordinator",
        "worker_created": False,
        "reason": reason,
        "source_state": list(source_state),
        "dispatches_path": str(dispatches_path),
        "lifecycle_input_path": str(lifecycle_path),
        "journal_path": str(args.journal.resolve()),
        "worker_input_path": entry["worker_input_path"],
        "lineage": {"previous_dispatch_set_digest": dispatch_set["dispatch_set_digest"], "journal_head": head},
    }


def _late_validation_quality_blockers(  # noqa: C901
    requirement: ValidationRequirement, *, repository_root: Path, authorization: str
) -> tuple[str, ...]:
    """Reject audit-authored proof obligations that cannot validate the captured epoch."""
    blockers = plan_validation_outputs({requirement.requirement_id: requirement}, repository_root, fresh={requirement.requirement_id}).blockers[
        requirement.requirement_id
    ]
    recipes = benchmark_recipes(repository_root)
    cargo_manifest = repository_root / "Cargo.toml"
    benches: dict[str, set[str]] = {}
    if cargo_manifest.is_file():
        manifest = tomllib.loads(cargo_manifest.read_text(encoding="utf-8"))
        for raw in manifest.get("bench", []):
            if isinstance(raw, dict) and isinstance(raw.get("name"), str):
                required = raw.get("required-features", [])
                if isinstance(required, list) and all(isinstance(item, str) for item in required):
                    benches[raw["name"]] = set(cast("list[str]", required))
    for command in requirement.commands:
        identity = benchmark_identity(command)
        if identity is None:
            continue
        for target in identity.targets:
            required = benches.get(target, set())
            canonical_name = f"bench-{target.replace('_', '-')}"
            recipe = recipes.get(canonical_name)
            missing = [] if identity.all_features else sorted(required - identity.features)
            if missing:
                detail = f"cargo benchmark target {target} is missing required features: {', '.join(missing)}"
                if recipe is not None:
                    detail += f"; inspect the repository canonical recipe just {canonical_name}"
                blockers.append(detail)
            elif (
                recipe is not None
                and (canonical := equivalent_recipe(identity, recipe, canonical_name)) is not None
                and (command != canonical or requirement.canonical_recipe != canonical)
            ):
                blockers.append(f"cargo benchmark target {target} must use the repository canonical recipe {canonical}")
    if not requirement.requires_isolation:
        blockers.extend(
            f"working directory does not exist in the captured current state: {directory}"
            for directory in requirement.working_directories
            if not Path(directory).is_dir()
        )
    epoch_text = f"{requirement.request} {requirement.selection_reason} {requirement.expected_evidence}"
    post_remediation = r"\b(?:post[- ]remediation|(?:after|following|once)\s+(?:the\s+)?(?:remediation|repair|fix(?:es|ed)?))\b"
    if authorization == "review-only" and re.search(post_remediation, epoch_text, re.IGNORECASE):
        blockers.append("review-only late validation cannot require post-remediation evidence from the unchanged source epoch")
    return tuple(blockers)


def _software_doi_recheck_ids(document: dict[str, Any], records: list[dict[str, Any]], additions: tuple[ValidationRequirement, ...]) -> set[str]:
    """Bind requested canonical follow-ups to accepted failed executions."""
    doi_rechecks = _records(document, "software_doi_rechecks")
    recheck_ids: set[str] = set()
    for recheck in doi_rechecks:
        requirement_id = _required_text(recheck, "requirement_id")
        evidence_id = _required_text(recheck, "evidence_id")
        original = next((record for record in records if record["evidence_id"] == evidence_id), None)
        addition = next((item for item in additions if item.requirement_id == requirement_id), None)
        if original is None or addition is None or requirement_id in recheck_ids:
            msg = "software DOI recheck requires accepted original evidence and one new canonical command"
            raise ValueError(msg)
        inspect_canonical_recheck(original, recheck, addition.doi_plan)
        recheck_ids.add(requirement_id)
    return recheck_ids


def _expanded_validation_bindings(
    document: dict[str, Any], plan: GraphPlan, discoveries: dict[tuple[str, str, str], dict[str, Any]], addition_ids: set[str]
) -> dict[tuple[str, str, str], ValidationRequirementBinding]:
    """Admit aliases only through verified immutable discovery identities."""
    existing = {requirement for unit in plan.coalesced_validation_units for requirement in unit.requirement_ids}
    bindings = _validation_binding_map(plan)
    declared_bindings: set[tuple[str, str, str]] = set()
    for raw in _records(document, "validation_requirement_bindings"):
        binding = _validation_requirement_binding(raw)
        identity = (binding.originating_evidence_id, binding.requirement_id, binding.requirement_digest)
        discovery = discoveries.get(identity)
        if discovery is None:
            msg = "validation requirement binding does not name an exact accepted requirement"
            raise ValueError(msg)
        if identity in declared_bindings:
            msg = "validation requirement binding origins must be unique"
            raise ValueError(msg)
        declared_bindings.add(identity)
        if identity in bindings and bindings[identity] != binding:
            msg = "validation requirement binding cannot replace an existing origin binding"
            raise ValueError(msg)
        if discovery["resolution"] == "planned" and bindings.get(identity) != binding:
            msg = "validation requirement binding cannot replace an already planned obligation"
            raise ValueError(msg)
        if binding.planned_requirement_id not in existing | addition_ids:
            msg = "validation requirement binding names an unknown planned requirement"
            raise ValueError(msg)
        bindings[identity] = binding
    return bindings


def _software_doi_recheck_bindings(
    document: dict[str, Any], records: Sequence[EvidenceRecord], mappings: tuple[ValidationEvidenceMapping, ...]
) -> tuple[SoftwareDoiRecheck, ...]:
    """Retain parsed original evidence and its exact new planned owner."""
    nodes = {mapping.requirement_id: mapping.validation_unit_id for mapping in mappings}
    originals = {_record_document(record)["evidence_id"]: record for record in records}
    bindings = []
    for request in _records(document, "software_doi_rechecks"):
        node_id, original = nodes.get(request["requirement_id"]), originals.get(request["evidence_id"])
        if node_id is None or original is None:
            msg = "software DOI recheck requires a new planned validator and accepted original evidence"
            raise ValueError(msg)
        bindings.append(
            SoftwareDoiRecheck(
                node_id=node_id,
                requirement_id=request["requirement_id"],
                execution_index=request["execution_index"],
                original_report=request["original_report"],
                original_record_json=original.report_json if isinstance(original, VerifiedValidationRecord) else canonical_json(original),
            )
        )
    return tuple(bindings)


def _bind_doi_execution(proposal: dict[str, Any], discoveries: list[dict[str, Any]]) -> dict[str, Any]:
    """Expand an accepted DOI request without asking the coordinator to retype its execution or destination."""
    identifier = _required_text(proposal, "requirement_id")
    pending = [
        item["requirement"]
        for item in discoveries
        if item["requirement_id"] == identifier and item["resolution"] in {"requires-expansion", "identity-conflict"}
    ]
    if not any("doi_plan" in row for row in pending):
        return proposal
    if any(row.get("doi_plan") != pending[0].get("doi_plan") for row in pending):
        msg = f"validation requirement {identifier} needs distinct bindings for conflicting DOI executions"
        raise ValueError(msg)
    requirement = pending[0]
    plan = DoiPlan.from_document(requirement["doi_plan"])
    execution = doi_execution(plan, requirement["working_directory"])
    if "doi_check" in proposal or any(proposal.get(key, value) != value for key, value in execution.items()):
        msg = f"validation requirement {identifier} conflicts with its bound DOI execution"
        raise ValueError(msg)
    return {**proposal, **execution}


def _parse_validation_additions(document: dict[str, Any], repository_root: Path, discoveries: list[dict[str, Any]]) -> tuple[ValidationRequirement, ...]:
    """Require a single invocation for each canonical DOI recheck before constructing the plan."""
    raw_requirements = [_bind_doi_execution(item, discoveries) for item in _records(document, "validation_requirements")]
    doi_requirement_ids = {_required_text(item, "requirement_id") for item in _records(document, "software_doi_rechecks")}
    for raw in raw_requirements:
        raw_input = {key: value for key, value in raw.items() if key != "doi_plan" or not isinstance(value, DoiPlan)}
        require_schema_definition(raw_input, PLANNING_SCHEMA, "validationRequirement")
        if raw["requirement_id"] in doi_requirement_ids and (
            raw["commands"] or (raw.get("doi_plan") is None and "doi_check" not in raw) or len(raw["working_directories"]) != 1
        ):
            msg = "software DOI recheck requires one canonical DOI plan and one working directory"
            raise ValueError(msg)
    return validation_requirements_from_document({"validation_requirements": list(raw_requirements)}, repository_root)


def _expanded_validation_plan(
    document: dict[str, Any], plan: GraphPlan, records: Sequence[EvidenceRecord], repository_root: Path, *, authorization: str
) -> GraphPlan:
    """Plan newly requested validations and reject an expansion that leaves unresolved requirement identities."""
    reconciliation = _validation_reconciliation(plan, records)
    discoveries = {(item["originating_evidence_id"], item["requirement_id"], item["requirement_digest"]): item for item in reconciliation["requirements"]}
    addition_ids = {_required_text(row, "requirement_id") for row in _records(document, "validation_requirements")}
    bindings = _expanded_validation_bindings(document, plan, discoveries, addition_ids)
    resolved = [{**item, "requirement_id": bindings[key].planned_requirement_id} if key in bindings else item for key, item in discoveries.items()]
    additions = _parse_validation_additions(document, repository_root, resolved)
    reports = [_record_document(record) for record in records]
    rechecks = _software_doi_recheck_ids(document, reports, additions)
    existing = {requirement for unit in plan.coalesced_validation_units for requirement in unit.requirement_ids}
    discovered = {item["requirement_id"] for item in resolved if item["resolution"] != "planned"}
    source_state = _state(document, "source_state")
    for item in additions:
        quality_blockers = _late_validation_quality_blockers(item, repository_root=repository_root, authorization=authorization)
        if quality_blockers:
            msg = f"late validation requirement {item.requirement_id} failed quality gate: " + "; ".join(quality_blockers)
            raise ValueError(msg)
        if item.requirement_id not in discovered | rechecks or item.requirement_id in existing or item.source_state != source_state or not item.required:
            msg = f"late validation must be a new, required, source-matching discovered identity: {item.requirement_id}"
            raise ValueError(msg)
    units, mappings = coalesce_validation_requirements(additions, reserved_node_ids=tuple(node.node_id for node in plan.actual_worker_nodes))
    retained = set(plan.retained_review_paths)
    retained.update(path for report in reports for path, _ in report.get("runtime_inputs", ()))
    output_errors = plan_validation_outputs(
        {unit.node_id: unit for unit in (*plan.coalesced_validation_units, *units)}, repository_root, retained=retained
    ).blockers
    if errors := sorted({error for problems in output_errors.values() for error in problems}):
        msg = "late validation output conflicts: " + "; ".join(errors)
        raise ValueError(msg)
    exclusions = list(plan.validation_exclusions)
    for raw in _records(document, "user_exclusions"):
        exclusion = ValidationExclusion(
            _required_text(raw, "originating_evidence_id"),
            _required_text(raw, "requirement_id"),
            parse_sha256_digest(raw.get("requirement_digest"), "requirement_digest"),
            _required_text(raw, "reason"),
        )
        if (exclusion.originating_evidence_id, exclusion.requirement_id, exclusion.requirement_digest) not in discoveries:
            msg = "user exclusion does not name an exact accepted validation requirement"
            raise ValueError(msg)
        if exclusion not in exclusions:
            exclusions.append(exclusion)
    validator = next((node for node in plan.actual_worker_nodes if node.mode == "validation"), None)
    if validator is None:
        msg = "validation expansion requires the existing baseline validator"
        raise ValueError(msg)
    added_nodes = _validation_nodes(units, skill_path=validator.skill_path, skill_digest=validator.skill_digest, reference_digests=validator.reference_digests)
    nodes = _schedule_with_barriers(
        (
            *(
                replace(node, predecessors=(*node.predecessors, *(unit.node_id for unit in units))) if node.mode == "synthesis" else node
                for node in plan.actual_worker_nodes
            ),
            *added_nodes,
        ),
        plan.pre_review_validation_nodes,
        independent_review_after_audits=plan.independent_review_after_audits,
    )
    epochs = _partition_execution_epochs(nodes, WorkerBudget(plan.worker_budget, plan.recovery_finalization_reserve)) if plan.execution_epochs else ()
    expanded = replace(
        plan,
        actual_worker_nodes=nodes,
        complete_node_count=len(nodes),
        coalesced_validation_units=(*plan.coalesced_validation_units, *units),
        selected_validation_units=(*plan.selected_validation_units, *(unit.node_id for unit in units)),
        validation_evidence_mapping=(*plan.validation_evidence_mapping, *mappings),
        validation_exclusions=tuple(exclusions),
        validation_requirement_bindings=tuple(bindings[identity] for identity in sorted(bindings)),
        software_doi_rechecks=(*plan.software_doi_rechecks, *_software_doi_recheck_bindings(document, records, mappings)),
        retained_review_paths=tuple(sorted(retained)),
        execution_epochs=epochs,
        current_epoch_node_ids=epochs[0].node_ids if epochs else tuple(node.node_id for node in nodes),
        requires_continuation=len(epochs) > 1,
    )
    remaining = _validation_reconciliation(expanded, records)
    if remaining["blockers"]:
        msg = "validation expansion leaves unresolved identities: " + "; ".join(remaining["blockers"])
        raise ValueError(msg)
    return expanded


def _require_validation_expansion_quiescent(
    plan: GraphPlan, state: dict[str, str], sources: dict[str, dict[str, Any]], source_state: tuple[str, str, str]
) -> None:
    """Retain verified source uncertainties without admitting active or mutated work."""
    if any(status in {"in-flight", "awaiting-replan"} for status in state.values()):
        msg = "validation expansion requires quiescent execution without active or source-mutated nodes; preserve the current dispatches and journal"
        raise ValueError(msg)
    if any(state.get(node.node_id) == "blocked" and (node.mode != "audit" or node.node_id not in sources) for node in plan.actual_worker_nodes):
        msg = "validation expansion can retain only compiled blocked source audits; recover other blocked nodes before expansion"
        raise ValueError(msg)
    for node_id, status in state.items():
        if status != "blocked":
            continue
        evidence = _load_evidence_source(sources[node_id], require_normalized=True).evidence
        if evidence.source_mutated or evidence.git_mutated or evidence.fingerprints.before != source_state or evidence.fingerprints.after != source_state:
            msg = f"blocked audit expansion requires unchanged source observations: {node_id}"
            raise ValueError(msg)


def _relocation_record(raw: dict[str, Any]) -> ValidationRecovery:
    """Authenticate the decision and the exact set of retained observations together."""
    change = raw["build_directory_change"]
    require_schema_definition(change, _RUNTIME_OPERATION_INPUT_SCHEMA, "buildDirectoryChange")
    expected = {
        "node_id",
        "source_state",
        "attempt_id",
        "failure_kind",
        "checks_started",
        "reason",
        "remedy",
        "environment",
        "permission_change",
        "previous_environment",
        "previous_plan_digest",
        "previous_journal_head",
        "preserved_files",
        "build_directory_change",
        "build_directory_rule",
        "retained_audits",
    }
    if (
        set(raw) != expected
        or raw["checks_started"] is not False
        or raw["permission_change"] != "none"
        or raw["node_id"] != change["node_id"]
        or raw["reason"] != change["maintainer_decision"]
        or not isinstance(raw["retained_audits"], dict)
        or raw["attempt_id"] != "validation-recovery:" + digest_json({key: value for key, value in raw.items() if key != "attempt_id"})[7:23]
    ):
        msg = "invalid preflight build directory decision or history"
        raise ValueError(msg)
    _state(raw, "source_state")
    paths = [Path(ControlReference.from_document(row).path).name for row in _records(raw, "preserved_files")]
    if sorted(paths) != ["capture.json", "dispatches.json", "execution.jsonl", "lifecycle.json", "preflight.json"]:
        msg = "missing original preflight relocation inputs"
        raise ValueError(msg)
    return cast("ValidationRecovery", deepcopy(raw))


def _relocation_preflight(plan: GraphPlan, change: dict[str, Any], root: Path, *, held: bool) -> dict[str, Any]:
    """Reapply command policy and all executor and grant checks to this unit."""
    options = {key: change[key] for key in ("command_policy", "cache_paths", "execution_prerequisites")}
    report = preflight_validation({"plan": parse_json_object(canonical_json(asdict(plan))), "repository_root": str(root), **options})
    result = _relocation_unit(report["units"], change["node_id"], "preflight")
    blockers = result["blockers"]
    # The maintainer's hold must be the sole blocker on the previous plan.
    if (held and (len(blockers) != 1 or not blockers[0].startswith("command policy:"))) or (not held and blockers):
        msg = "relocation failed preflight: " + "; ".join(blockers)
        raise ValueError(msg)
    return result


def _relocation_audits(plan: GraphPlan, journal: _JournalEvidence, change: dict[str, Any]) -> tuple[frozenset[str], dict[str, str], list[dict[str, Any]]]:
    """Reinspect location-dependent judgments and bind digest transfers to specific accepted audits."""
    audits = [item for item in journal.records if isinstance(item, dict) and item.get("mode") != "synthesis"]
    direct = {_required_text(item, "node_id") for item in audits if depends_on_location(item, change)}
    if not direct <= journal.sources.keys() or not set(change.get("reinspect_node_ids", ())) <= direct:
        msg = "reinspection requires a current journal-bound source judgment"
        raise ValueError(msg)
    affected = {child for node in direct for child in _review_descendants(plan, node)}
    reinspect = frozenset(item["node_id"] for item in audits if item["node_id"] in affected)
    root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
    observations = []
    for item in audits:
        node_id = item["node_id"]
        if node_id in reinspect:
            reason = {"reason_code": RELOCATION, "reason": change["maintainer_decision"]} if node_id in direct else _audit_restart_reason()
            decision = {"disposition": "recheck", "reasons": [reason], "replacement_node_ids": [node_id]}
            observations.append(_delivery_observation(item, journal.sources[node_id], decision, root))
    retained = {_required_text(item, "evidence_id"): _required_text(item, "artifact_digest") for item in audits if item["node_id"] not in reinspect}
    return reinspect, retained, observations


def _relocation_plan(
    plan: GraphPlan, document: dict[str, Any], journal: _JournalEvidence, entries: dict[str, dict[str, Any]], revised: ValidationUnit
) -> tuple[GraphPlan, frozenset[str], dict[str, str], list[dict[str, Any]]]:
    """Apply the same ordering barrier to executed and exactly reused reviews."""
    reinspect, retained, superseded = _relocation_audits(plan, journal, document["build_directory_change"])
    preserved = _dispatch_evidence_paths(plan, entries) | set(plan.retained_review_paths)
    if any(item["mode"] == "audit" for item in superseded):
        prior_paths: list[dict[str, str]] = []
        plan, reused = _replace_independent_reuse(plan, document, journal, prior_paths)
        superseded.extend(reused)
        preserved.update(item["path"] for item in prior_paths)
        for item in reused:
            retained.pop(item["evidence_id"], None)
    updated = replace(
        plan,
        audit_delta_reviews=tuple(item for item in plan.audit_delta_reviews if item["node_id"] not in reinspect),
        coalesced_validation_units=tuple(revised if unit.node_id == revised.node_id else unit for unit in plan.coalesced_validation_units),
        retained_review_paths=tuple(sorted(preserved)),
    )
    return updated, reinspect, retained, superseded


def _relocation_history(
    document: dict[str, Any], args: argparse.Namespace, entries: dict[str, dict[str, Any]], capture_bytes: bytes, observations: dict[str, Any]
) -> tuple[Path, list[dict[str, str]]]:
    """Archive immutable parent bytes before any replacement is issued."""
    plan = _graph_plan(document["plan"])
    root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
    history = _publication_path(document, "build-history-" + digest_json(document)[7:23])
    if history.is_relative_to(root):
        msg = "relocation history must remain outside the repository"
        raise ValueError(msg)
    _reserve_publication_paths(plan, entries, (history,))
    history.mkdir(parents=True, exist_ok=True)
    snapshots = {
        "lifecycle.json": canonical_json({key: document[key] for key in ("plan", "source_state", "external_metadata_transitions") if key in document}).encode(),
        "execution.jsonl": _read_regular_file_no_follow(args.journal) if args.journal.exists() else b"",
        "dispatches.json": _read_regular_file_no_follow(args.dispatches),
        "capture.json": capture_bytes,
        "preflight.json": _json_bytes(observations),
    }
    files = []
    for name, content in snapshots.items():
        path = history / name
        _write_bytes_atomically_once(path, content, mode=0o444)
        files.append({"path": str(path), "digest": digest_bytes(content)})
    return history, files


def _reserve_relocation(document: dict[str, Any], manifest: Path, plan: GraphPlan, updated: GraphPlan) -> None:
    """Retire both entry points before exposing any replacement dispatch, allowing an identical retry."""
    store = _validation_store(document, "relocated", updated)
    continuation = store / "continuation.json"
    marker = _json_bytes({"relocation_request": digest_json(document), "continuation_path": str(continuation)})
    timing, parent = manifest.with_suffix(".superseded.json"), _audit_replacement_marker(plan)
    for path in (timing, parent):
        _preflight_compile_destination(path, marker)
    if not timing.exists() and any(
        path.exists(follow_symlinks=False) for path in (*_ContinuationPaths.at(store).destinations, continuation, store / "artifacts")
    ):
        msg = "relocation requires a fresh continuation destination"
        raise ValueError(msg)
    _write_bytes_atomically_once(timing, marker, mode=0o444)
    _write_bytes_atomically_once(parent, marker, mode=0o444)


def _relocate_build(document: dict[str, Any], args: argparse.Namespace, plan: GraphPlan) -> dict[str, Any]:
    """Admit a single output-only change under both the run and parent journal locks."""
    _require_running_review(document, args.journal, relocation_retry=digest_json(document))
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "reconcile-validation-requirements")
    if set(document) - {"plan", "artifact_store", "source_state", "external_metadata_transitions", "build_directory_change"}:
        msg = "build directory changes cannot be combined with validation expansion or exclusions"
        raise ValueError(msg)
    change = document["build_directory_change"]
    node = change["node_id"]
    state = _state(document, "source_state")
    root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
    capture_bytes = _read_regular_file_no_follow(args.current_capture)
    _verify_probe_source(capture_bytes, str(root), document)
    entries = _continuation_entries(plan, state, args.dispatches, args.journal, getattr(args, "output", None))
    unit = next((item for item in plan.coalesced_validation_units if item.node_id == node), None)
    if unit is None or unit.source_state != state or any(item["node_id"] == node for item in plan.validation_recoveries):
        msg = "expected a source-matching, unrecovered validation unit"
        raise ValueError(msg)
    events, statuses, head = read_execution_journal(args.journal, plan=plan, source_state=state)
    journal = _accepted_journal_sources(plan, state, events, entries, include_blocked=True)
    _require_validation_expansion_quiescent(plan, statuses, journal.sources, state)
    require_unstarted(entries[node], unit, events)
    if blockers := _metadata_evidence_blockers(document, journal.records, scheduling_plan=plan):
        raise ValueError("; ".join(blockers))
    rule = checked_rule(entries, unit, change, root)
    revised = relocated_unit(unit, change, root, rule=rule)
    updated, reinspect, retained, superseded = _relocation_plan(plan, document, journal, entries, revised)
    original = _relocation_preflight(plan, change, root, held=True)
    preflight = _relocation_preflight(updated, change, root, held=False)
    workspaces = {
        "original": entries[node]["dispatch"],
        "replacement": {"repository_root": str(root), "validation_unit": parse_json_object(canonical_json(asdict(revised)))},
    }
    snapshots = {name: capture_workspace_snapshot(dispatch) for name, dispatch in workspaces.items()}
    observations = {"original": original, "replacement": preflight, "reinspect_node_ids": sorted(reinspect), "workspaces": snapshots}
    history, files = _relocation_history(document, args, entries, capture_bytes, observations)
    updated = _retain_review_history(updated, history, _current_metadata_state(document), superseded)
    record = {
        "failure_kind": RELOCATION,
        "checks_started": False,
        "node_id": node,
        "source_state": list(state),
        "reason": change["maintainer_decision"],
        "remedy": "use the project target directory",
        "permission_change": "none",
        "environment": revised.environment,
        "previous_environment": unit.environment,
        "previous_plan_digest": graph_plan_digest(plan),
        "previous_journal_head": head,
        "preserved_files": files,
        "build_directory_change": change,
        "build_directory_rule": rule,
        "retained_audits": retained,
    }
    record["attempt_id"] = "validation-recovery:" + digest_json(record)[7:23]
    updated = replace(updated, validation_recoveries=(*plan.validation_recoveries, _relocation_record(record)))
    superseded_ids = {item["evidence_id"] for item in superseded}
    records = [item for item in journal.records if _record_document(item)["evidence_id"] not in superseded_ids]
    manifest = Path(entries[node]["dispatch"]["timing_prerequisite"]["manifest_path"])

    def reserve() -> None:
        # Run only after journal migration, evidence checks and dispatch
        # staging succeed, while still holding the original timing lock.
        require_unstarted(entries[node], unit, events)
        if checked_rule(entries, unit, change, root) != rule or any(
            capture_workspace_snapshot(dispatch) != snapshots[name] for name, dispatch in workspaces.items()
        ):
            msg = "build directory policy or validation workspace changed during relocation"
            raise ValueError(msg)
        _verify_probe_source(capture_bytes, str(root), document)
        _reserve_relocation(document, manifest, plan, updated)

    with exclusive_regular_lock(manifest.with_suffix(".prepare.lock")):
        result = _publish_validation_continuation(
            document,
            args,
            plan,
            updated,
            entries,
            journal.sources,
            records,
            head,
            capture_bytes=capture_bytes,
            status="relocated",
            before_publish=reserve,
            journal_events=events,
            replaced_node_id=node,
            reinspect=reinspect,
        )
        result.update(preflight=preflight, reinspect_node_ids=sorted(reinspect))
    return result


def reconcile_validation_requirements(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Inspect late requirements or publish a source-preserving plan revision."""
    if "build_directory_change" in document:
        plan = _graph_plan(document["plan"])
        with run_control_lock(plan.review_lifecycle.run_control, journal=args.journal):
            return _relocate_build(document, args, plan)
    with exclusive_regular_lock(journal_lock_path(args.journal)):
        return _reconcile_validation_locked(document, args)


def _reconcile_validation_locked(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Keep the parent journal stable until the validation continuation is durable."""
    _require_running_review(document, args.journal)
    plan = _graph_plan(document["plan"])
    source_state = _state(document, "source_state")
    capture_bytes = _read_regular_file_no_follow(args.current_capture)
    capture = parse_json_object(capture_bytes)
    if _capture_fingerprints(capture) != _current_metadata_state(document):
        msg = "validation reconciliation current capture differs from plan-bound source state"
        raise ValueError(msg)
    events, state, head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    entries = _continuation_entries(plan, source_state, args.dispatches, args.journal, getattr(args, "output", None))
    journal_evidence = _accepted_journal_sources(plan, source_state, events, entries, include_blocked=True)
    sources, records = journal_evidence.sources, journal_evidence.records
    if blockers := _metadata_evidence_blockers(document, records, scheduling_plan=plan):
        raise ValueError("; ".join(blockers))
    reconciliation = _validation_reconciliation(plan, records)
    if document.get("software_doi_rechecks") and not document.get("validation_requirements"):
        msg = "software DOI rechecks require new canonical validation requirements"
        raise ValueError(msg)
    if not document.get("validation_requirements") and not document.get("validation_requirement_bindings") and not document.get("user_exclusions"):
        return {"schema_version": 1, "status": "requires-expansion" if reconciliation["blockers"] else "resolved", **reconciliation}
    _require_validation_expansion_quiescent(plan, state, sources, source_state)
    first_entry = next(iter(entries.values()), None)
    if first_entry is None:
        msg = "validation expansion requires an existing dispatch"
        raise ValueError(msg)
    sample = first_entry["dispatch"]
    retained = _dispatch_evidence_paths(plan, entries)
    retained.update(plan.retained_review_paths)
    retained.update(str(path.resolve()) for path in (args.journal, args.current_capture, args.dispatches, getattr(args, "output", None)) if path is not None)
    expanded = _expanded_validation_plan(
        document,
        replace(plan, retained_review_paths=tuple(sorted(retained))),
        records,
        Path(sample["repository_root"]),
        authorization=_continuation_authorization(plan, sample),
    )
    if plan.capture_request.get("capture_mode") == "staged":
        require_captured_doi_inputs((unit.doi_plan for unit in expanded.coalesced_validation_units if unit.doi_plan is not None), source_snapshot(capture))
    if replace(expanded, retained_review_paths=plan.retained_review_paths) == plan:
        return {"schema_version": 1, "status": "resolved", **reconciliation}
    return _publish_validation_continuation(
        document, args, plan, expanded, entries, sources, records, head, capture_bytes=capture_bytes, status="expanded", journal_events=events
    )


def _migrate_validation_journal(
    plan: GraphPlan, source_state: tuple[str, str, str], events: tuple[dict[str, Any], ...], retained: set[str], *, replaced_node_id: str | None
) -> tuple[dict[str, Any], ...]:
    """Preserve admission history in order while leaving replaced validation owed."""
    plan_digest = graph_plan_digest(plan)
    keep = retained | set(plan.pre_review_validation_nodes)
    migrated: list[dict[str, Any]] = []
    state: dict[str, str] = {}

    def append(original: dict[str, Any]) -> None:
        """Replay an event against the new plan and append it with updated sequence and digest bindings."""
        event = {
            **original,
            "affected_node_ids": list(_apply_journal_transition(plan, state, node_id=original["node_id"], status=original["status"])),
            "plan_digest": plan_digest,
            "previous_event_digest": migrated[-1]["event_digest"] if migrated else None,
            "sequence": len(migrated) + 1,
        }
        event.pop("event_digest", None)
        event["event_digest"] = digest_json(event)
        migrated.append(event)

    for event in events:
        if event["node_id"] in keep:
            append(event)
    if replaced_node_id in state and state[replaced_node_id] in {"accepted", "blocked", "in-flight"}:
        append(
            {
                "node_id": replaced_node_id,
                "status": "invalidated",
                "evidence": None,
                "reason": "Validation recovery preserves prior admission history; the replacement attempt remains required.",
                "schema_version": 1,
                "source_state": list(source_state),
            }
        )
    # The full barrier and attempt-identity checks must pass before publication.
    _fold_execution_journal(plan, source_state, tuple(migrated))
    return tuple(migrated)


def _verify_replayed_journal(path: Path, prefix: bytes, plan: GraphPlan, source_state: tuple[str, str, str]) -> None:
    """An existing retry can already have valid events. Never rewind its journal on replay."""
    with exclusive_regular_lock(journal_lock_path(path)):
        current = _read_regular_file_no_follow(path)
        _require_journal_prefix(path, current, prefix)
        _read_execution_journal_content(current, path=path, plan=plan, source_state=source_state)


def _verify_probe_source(raw: bytes, repository: str, document: dict[str, Any]) -> None:
    """Recheck the exact capture being published just before reserving the retry."""
    capture = parse_json_object(raw)
    if capture.get("repository_root") != repository or _capture_fingerprints(capture) != _current_metadata_state(document):
        msg = "probe recovery requires the current capture from the dispatched checkout"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
    verify_live_source(capture)


def _verify_probe_workspace(dispatch: dict[str, Any], expected: list[dict[str, Any]]) -> None:
    """A log or ignored output may change while retry evidence is being saved."""
    if capture_workspace_snapshot(dispatch)["records"] != expected:
        msg = "tool probe recovery requires the original post-execution workspace"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class _ProbeReservation:
    """Bind a single retry marker to the verified post-execution workspace."""

    path: Path
    dispatch: dict[str, Any]

    def verify(self, capture: bytes, document: dict[str, Any]) -> None:
        """Recheck both inputs just before the marker becomes visible."""
        _verify_probe_workspace(self.dispatch, self.dispatch["workspace_after"])
        _verify_probe_source(capture, self.dispatch["repository_root"], document)


def _validation_store(document: dict[str, Any], status: str, expanded: GraphPlan) -> Path:
    return _publication_path(document, f"validation-{status}-{graph_plan_digest(expanded)[7:23]}")


def _publish_validation_continuation(  # noqa: PLR0913, PLR0917
    document: dict[str, Any],
    args: argparse.Namespace,
    plan: GraphPlan,
    expanded: GraphPlan,
    entries: dict[str, dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    records: Sequence[EvidenceRecord],
    head: str | None,
    *,
    capture_bytes: bytes,
    status: str,
    journal_events: tuple[dict[str, Any], ...],
    replaced_node_id: str | None = None,
    reservation: _ProbeReservation | None = None,
    reinspect: frozenset[str] = frozenset(),
    before_publish: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Publish a continuation, preserving verified acceptance and unrelated blocks."""
    source_state = _state(document, "source_state")
    first_entry = next(iter(entries.values()), None)
    if first_entry is None:
        msg = "validation continuation requires an existing dispatch"
        raise ValueError(msg)
    sample = first_entry["dispatch"]
    store = _validation_store(document, status, expanded)
    continuation_path = reservation.path if reservation else store / "continuation.json"
    replay = (reservation is not None or status == "relocated") and continuation_path.exists(follow_symlinks=False)
    if replay:
        previous = parse_json_object(_read_regular_file_no_follow(continuation_path))
        if previous.get("lifecycle_input_path") != str(store / "lifecycle.json"):
            msg = f"refusing to overwrite non-identical immutable artifact: {continuation_path}"
            raise ValueError(msg)
    state, _head = _fold_execution_journal(plan, source_state, journal_events)
    retained = {
        node.node_id: entries[node.node_id]
        for node in expanded.actual_worker_nodes
        if state.get(node.node_id) in {"accepted", "blocked"}
        and node.node_id != replaced_node_id
        and node.mode != "synthesis"
        and node.node_id not in reinspect
    }
    for node in expanded.actual_worker_nodes:
        if node.node_id in retained and node.node_id in sources:
            _verified_journal_evidence(sources[node.node_id], plan=expanded, node=node, source_state=source_state)
    migrated = _migrate_validation_journal(expanded, source_state, journal_events, set(retained), replaced_node_id=replaced_node_id)
    paths = _ContinuationPaths.at(store)
    dispatches = materialize_dispatches(
        {
            "artifact_store": str(store / "artifacts"),
            "authorization": _continuation_authorization(expanded, sample),
            "plan": json.loads(canonical_json(asdict(expanded))),
            "repository_root": sample["repository_root"],
            "source_state": list(source_state),
            "external_metadata_transitions": document.get("external_metadata_transitions", []),
            "state_verification_command": sample["state_verification_command"],
            "sources": _continuation_synthesis_sources(entries),
        },
        preserved_entries=retained,
        publication=_ContinuationOutputs((*paths.reserved, continuation_path, store / "ready"), getattr(args, "output", None), before_publish=before_publish),
    )
    lifecycle = {"plan": json.loads(canonical_json(asdict(expanded))), "source_state": list(source_state)}
    if "external_metadata_transitions" in document:
        lifecycle["external_metadata_transitions"] = document["external_metadata_transitions"]
    manifest = paths.manifest("current_capture_path")
    continuation = {**manifest, "next_ready_output_dir": str(store / "ready")}
    # Publish the manifest last: partial progress is retryable, never a complete continuation.
    outputs = {
        paths.dispatches: _json_bytes(dispatches),
        paths.lifecycle: _json_bytes(lifecycle),
        paths.journal: "".join(canonical_json(event) + "\n" for event in migrated).encode(),
        paths.capture: capture_bytes,
        continuation_path: _json_bytes(continuation),
    }

    for path, content in outputs.items():
        if replay and path == paths.journal:
            _verify_replayed_journal(path, content, expanded, source_state)
            continue
        check = (lambda: reservation.verify(capture_bytes, document)) if reservation and path == continuation_path and not replay else None
        _write_bytes_atomically_once(path, content, mode=0o600 if path == paths.journal else 0o444, before_link=check)
    return {
        "schema_version": 1,
        "status": status,
        "source_state": list(source_state),
        "lifecycle_input": lifecycle,
        **manifest,
        "continuation": continuation,
        "continuation_path": str(continuation_path),
        "retained_node_ids": sorted(retained),
        "retained_blocked_node_ids": sorted(node_id for node_id in retained if state.get(node_id) == "blocked"),
        "superseded_synthesis_node_ids": [node.node_id for node in plan.actual_worker_nodes if node.mode == "synthesis"],
        "lineage": {"previous_plan_digest": graph_plan_digest(plan), "previous_journal_head": head, "previous_journal_path": str(args.journal.resolve())},
        "validation_reconciliation": _validation_reconciliation(expanded, records),
    }


def _audit_replacement_marker(plan: GraphPlan) -> Path:
    """Locate the replacement marker beside the bound control identity, keyed by the current plan digest."""
    binding = require_run_control(plan.review_lifecycle.run_control)
    return Path(binding.identity.path).parent / f"{_AUDIT_REPLACEMENT_PREFIX}{graph_plan_digest(plan)[7:]}.json"


def _validate_continuation_exclusions(exclusions: tuple[dict[str, str], ...], inputs: AuditInputIdentity, evidence: ReviewEvidence) -> None:
    """Require each partial exclusion to name this specialist and a skill or instruction bound to its audit."""
    for item in exclusions:
        if item["catalog_id"] not in evidence.requirement_ids or item["policy_source"] not in {evidence.skill_path, *dict(inputs.instruction_digests)}:
            msg = "partial scope exclusion requires this specialist and its bound skill or instructions"
            raise ValueError(msg)


def _partial_audit_context(document: dict[str, Any], capture: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Bind partial-audit exclusions and inherited inputs to the original compiled audit evidence."""
    source = {key: entry[key] for key in ("artifact_path", "metadata_path")}
    bound_source = _load_evidence_source(source, require_normalized=True)
    record = bound_source.to_document()
    if not isinstance(bound_source, LoadedReviewSource) or bound_source.expectation.audit_input_identity is None or record is None:
        msg = "partial audit requires compiled input identities"
        raise ValueError(msg)
    expectation, evidence = bound_source.expectation, bound_source.evidence
    inputs = bound_source.expectation.audit_input_identity
    snapshot = source_snapshot(capture)
    if snapshot.source_state != expectation.source_state or snapshot.repository_root != entry["dispatch"]["repository_root"]:
        msg = "partial audit requires unchanged original source and repository"
        raise ValueError(msg)
    exclusions = scope_exclusions(document.get("review_scope_exclusions", []))
    _validate_continuation_exclusions(exclusions, inputs, evidence)
    if not record["files_inspected"] and not exclusions:
        msg = "partial audit continuation requires progress: new inspection or policy classification"
        raise ValueError(msg)
    units = partial_coverage_units(record, inputs.owned_paths, excluded_paths(exclusions, evidence.requirement_ids))
    return {
        **source,
        "origin": asdict(snapshot),
        "target": asdict(snapshot),
        "units": units,
        "evidence_id": evidence.evidence_id,
        "artifact_digest": evidence.raw_result_digest,
        "original_findings": record["findings"],
        "original_validation_requirements": record["validation_requirements"],
        "original_handoffs": record["handoffs"],
        "original_audit_context": {key: record[key] for key in ("execution_facts", "validation_limits", "unresolved_uncertainties") if key in record},
        "original_git_context": audit_git_context(record),
        "instruction_digests": [[path, _file_identity_digest(path)] for path, _digest in inputs.instruction_digests],
        "metadata_transitions": [],
        "partial_audit": {"review_scope_exclusions": list(exclusions)},
    }


def _partial_audit_plan(plan: GraphPlan, old: WorkerNode, context: dict[str, Any], new_id: str, dispositions: tuple[dict[str, Any], ...]) -> GraphPlan:
    """Replace the audit assignment and recompute captured-path ownership after applying its exclusions."""
    exclusions = scope_exclusions(context["partial_audit"]["review_scope_exclusions"])
    excluded = excluded_paths(exclusions, old.requirement_ids)
    updated = replace(
        plan,
        actual_worker_nodes=tuple(
            replace(node, coverage=tuple(path for path in node.coverage if path not in excluded)) if node.node_id == new_id else node
            for node in plan.actual_worker_nodes
        ),
        routing_decisions=tuple(
            replace(item, review_surface=tuple(path for path in item.review_surface if path not in excluded))
            if item.requirement_id in old.requirement_ids
            else item
            for item in plan.routing_decisions
        ),
        review_scope_exclusions=scope_exclusions([*plan.review_scope_exclusions, *exclusions]),
        audit_delta_reviews=(*plan.audit_delta_reviews, {**context, "node_id": new_id}),
    )
    if not plan.captured_path_inventory:
        return updated
    ownership = _audit_ownership(updated)
    inventory = captured_path_inventory(
        tuple(context["target"]["captured_scope_paths"]), ownership, set(ownership), [*plan.captured_path_inventory["dispositions"], *dispositions]
    )
    if inventory["unassessed_captured_paths"]:
        msg = "partial scope correction requires captured_path_dispositions for newly unassigned paths: " + ", ".join(inventory["unassessed_captured_paths"])
        raise ValueError(msg)
    return replace(updated, captured_path_inventory=inventory)


def replace_invalidated_audit(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Retire a mistaken judgment without editing source or sealed evidence."""
    plan = _graph_plan(document["plan"])
    with run_control_lock(plan.review_lifecycle.run_control, journal=args.journal):
        return _replace_invalidated_audit_locked(document, args, plan)


def continue_partial_audit(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Retain completed inspection and assign the remaining applicable paths."""
    plan = _graph_plan(document["plan"])
    with run_control_lock(plan.review_lifecycle.run_control, journal=args.journal):
        return _replace_invalidated_audit_locked(document, args, plan, partial=True)


def _replacement_plan(plan: GraphPlan, record: dict[str, Any], *, partial: bool = False) -> GraphPlan:
    """Give the affected dependency closure new node and evidence identities."""
    mapping = record["replacement_node_ids"]
    rename = lambda node_id: mapping.get(node_id, node_id)  # noqa: E731 - local identity projection.
    return replace(
        plan,
        actual_worker_nodes=tuple(
            replace(
                node, node_id=rename(node.node_id), predecessors=tuple(map(rename, node.predecessors)), synthesis_dependency=rename(node.synthesis_dependency)
            )
            for node in plan.actual_worker_nodes
        ),
        requirement_to_node=tuple((requirement, rename(node_id)) for requirement, node_id in plan.requirement_to_node),
        routing_decisions=tuple(replace(decision, synthesis_dependency=rename(decision.synthesis_dependency)) for decision in plan.routing_decisions),
        synthesis_nodes=tuple(map(rename, plan.synthesis_nodes)),
        current_epoch_node_ids=tuple(map(rename, plan.current_epoch_node_ids)),
        execution_epochs=tuple(replace(epoch, node_ids=tuple(map(rename, epoch.node_ids))) for epoch in plan.execution_epochs),
        audit_delta_reviews=tuple(item for item in plan.audit_delta_reviews if item["node_id"] not in mapping),
        audit_replacements=plan.audit_replacements if partial else (*plan.audit_replacements, record),
        audit_continuations=(*plan.audit_continuations, record) if partial else plan.audit_continuations,
    )


def _replaced_independent_observations(
    plan: GraphPlan, entries: dict[str, dict[str, Any]], events: tuple[dict[str, Any], ...], source_state: tuple[str, str, str], mapping: dict[str, str]
) -> list[dict[str, Any]]:
    """Recover the last verified judgment even when invalidation already removed it from active evidence."""
    last = {event["node_id"]: event["evidence"] for event in events if event.get("evidence") is not None}
    observations = []
    for node in plan.actual_worker_nodes:
        if node.mode != "independent-review" or node.node_id not in mapping or node.node_id not in last:
            continue
        source = {key: entries[node.node_id][key] for key in ("artifact_path", "metadata_path")}
        loaded = _load_evidence_source(source, require_normalized=True)
        verified, _ = _verified_journal_evidence(source, plan=plan, node=node, source_state=source_state, loaded=loaded)
        if not isinstance(loaded, LoadedReviewSource) or verified != last[node.node_id]:
            msg = f"superseded independent review differs from journal: {node.node_id}"
            raise ValueError(msg)
        reason = (
            {"reason_code": "invalidated", "reason": "The prior independent judgment was invalidated before resuming."}
            if mapping[node.node_id] == node.node_id
            else _audit_restart_reason()
        )
        decision = {"disposition": "recheck", "reasons": [reason], "replacement_node_ids": [mapping[node.node_id]]}
        root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
        observations.append(_delivery_observation(loaded.normalized_document(), source, decision, root))
    return observations


def _replace_independent_reuse(
    plan: GraphPlan, document: dict[str, Any], journal: _JournalEvidence, preserved: list[dict[str, str]]
) -> tuple[GraphPlan, list[dict[str, Any]]]:
    """Restore exact reuse as fresh work and keep the earlier artifacts off limits to the worker."""
    stale: dict[str, list[dict[str, str]]] = {}
    _apply_restarted_audit_barrier(plan, (), stale)
    if not stale:
        return plan, []
    updated, restarted = _restore_reused_reviews(plan, stale, Path(document.get("routing_catalog_path", DEFAULT_ROUTING_CATALOG)))
    records = {item["evidence_id"]: item for item in journal.records if isinstance(item, dict)}
    bound = {item.evidence_id: {"artifact_path": item.artifact_path, "metadata_path": item.metadata_path} for item in plan.audit_reuse_transitions}
    root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
    observations = []
    for evidence_id in sorted(stale):
        review = records.get(evidence_id)
        if review is None:
            msg = f"audit replacement requires verified independent evidence: {evidence_id}"
            raise ValueError(msg)
        source = bound.get(evidence_id) or journal.sources[review["node_id"]]
        replacements = [item for item in restarted if evidence_id in item["replaced_evidence_ids"]]
        observations.append(_delivery_observation(review, source, _replaced_review_decision(evidence_id, replacements), root))
        paths = [source["artifact_path"], source["metadata_path"]]
        if payload := read_json_object(Path(source["metadata_path"])).get("worker_payload_path"):
            paths.append(payload)
        preserved.extend({"path": path, "digest": digest_bytes(_read_regular_file_no_follow(Path(path)))} for path in paths)
    return updated, observations


def _retain_review_history(
    plan: GraphPlan, history: Path, state: tuple[str, str, str], observations: list[dict[str, Any]], preserved: list[dict[str, str]] | None = None
) -> GraphPlan:
    """Make the superseded judgments available to delivery without exposing them to the new reviewers."""
    if not observations:
        return plan
    reference, content = _delivery_history_artifact(
        history, {"before_state": state, "after_state": state, "transition_kind": "audit-replacement", "observations": observations}
    )
    _write_bytes_atomically_once(Path(reference.path), content, mode=0o444)
    if preserved is not None:
        preserved.append({"path": reference.path, "digest": reference.digest})
    return replace(plan, delivery_history=(*plan.delivery_history, reference))


def _replace_invalidated_audit_locked(document: dict[str, Any], args: argparse.Namespace, plan: GraphPlan, *, partial: bool = False) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915 - one serialized replacement transaction.
    """Publish the replacement plan and continuation under the caller's lock after checking current source state."""
    source_state = _state(document, "source_state")
    capture_bytes = _read_regular_file_no_follow(args.current_capture)
    capture = parse_json_object(capture_bytes)
    if _capture_fingerprints(capture) != _current_metadata_state(document):
        msg = "audit replacement requires unchanged source state"
        raise ValueError(msg)
    node_id = _required_text(document, "node_id")
    reason = _required_text(document, "reason")
    request_identity = digest_json(document)
    marker = _audit_replacement_marker(plan)
    entries = _continuation_entries(plan, source_state, args.dispatches, args.journal, getattr(args, "output", None))
    if marker.exists() or marker.is_symlink():
        prior = read_control_document(marker)
        if prior.get("request_identity") != request_identity:
            msg = "audit plan already superseded; follow the replacement continuation"
            raise ValueError(msg)
        result_bytes = _read_regular_file_no_follow(Path(prior["result_path"]))
        if digest_bytes(result_bytes) != prior["result_digest"]:
            msg = "audit replacement result changed"
            raise ValueError(msg)
        return parse_json_object(result_bytes)
    _require_running_review(document, args.journal)
    events, state, head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    node = next((node for node in plan.actual_worker_nodes if node.node_id == node_id), None)
    statuses = {"accepted", "blocked"} if partial else {"invalidated"}
    if node is None or node.mode != "audit" or state.get(node_id) not in statuses:
        msg = "partial continuation requires a compiled partial audit" if partial else "audit replacement requires an explicitly invalidated audit"
        raise ValueError(msg)
    accepted = [event for event in events if event["node_id"] == node_id and event["status"] in ({"accepted", "blocked"} if partial else {"accepted"})]
    if not accepted:
        msg = "audit replacement requires prior accepted evidence"
        raise ValueError(msg)
    verified, _limitations = _verified_journal_evidence(entries[node_id], plan=plan, node=node, source_state=source_state)
    if verified != accepted[-1]["evidence"]:
        msg = "invalidated audit evidence differs from its accepted journal record"
        raise ValueError(msg)
    if any(status in {"in-flight", "awaiting-replan"} for status in state.values()):
        msg = "audit replacement requires quiescent execution"
        raise ValueError(msg)
    if not partial and any(
        item["skill_id"] == node.skill_id and item["requirement_ids"] == list(node.requirement_ids) and tuple(item["source_state"]) == source_state
        for item in plan.audit_replacements
    ):
        msg = "audit replacement allowance exhausted for this contract and source state"
        raise ValueError(msg)
    affected = _review_descendants(plan, node_id)
    if any(status == "invalidated" and other_id not in affected for other_id, status in state.items()):
        msg = "audit replacement requires no unrelated invalidated nodes; preserve their invalidation history"
        raise ValueError(msg)
    if any(node.mode == "validation" and node.node_id in affected for node in plan.actual_worker_nodes):
        msg = "audit replacement cannot replace validator execution identities"
        raise ValueError(msg)
    record = {
        "node_id": node_id,
        "skill_id": node.skill_id,
        "requirement_ids": list(node.requirement_ids),
        "reason": reason,
        "source_state": list(source_state),
        "previous_plan_digest": graph_plan_digest(plan),
        "previous_journal_head": head,
        "originating_evidence_id" if partial else "invalidated_evidence_id": accepted[-1]["evidence"]["evidence_id"],
    }
    context = _partial_audit_context(document, capture, entries[node_id]) if partial else None
    # Classification is part of the transition identity, including every reason.
    identity_input = {**record, "partial_audit": context["partial_audit"]} if context is not None else record
    identity = digest_json(identity_input)[7:23]
    record["replacement_node_ids"] = {old: f"{old}-replacement-{identity}" for old in sorted(affected)}
    repository = Path(entries[node_id]["dispatch"]["repository_root"]).resolve()
    history = _publication_path(document, f"audit-history-{identity}")
    if history.resolve() != history:
        msg = "audit replacement history directory must not traverse symlinks"
        raise ValueError(msg)
    if history.is_relative_to(repository) or repository.is_relative_to(history):
        msg = "audit replacement history must be outside the repository"
        raise ValueError(msg)
    history.mkdir(parents=True, exist_ok=True)
    preserved = []
    for name, content in {
        "lifecycle.json": canonical_json({key: document[key] for key in ("plan", "source_state", "external_metadata_transitions") if key in document}).encode(),
        "execution.jsonl": _read_regular_file_no_follow(args.journal),
        "dispatches.json": _read_regular_file_no_follow(args.dispatches),
    }.items():
        path = history / name
        _write_bytes_atomically_once(path, content, mode=0o444)
        preserved.append({"path": str(path), "digest": digest_bytes(content)})
    for old in sorted(affected):
        paths = [entries[old][field] for field in ("artifact_path", "metadata_path", "worker_payload_path")]
        if Path(entries[old]["metadata_path"]).exists() and (sealed := read_json_object(Path(entries[old]["metadata_path"])).get("worker_payload_path")):
            paths.append(sealed)
        for path_text in dict.fromkeys(paths):
            path = Path(path_text)
            if path.exists():
                preserved.append({"path": str(path), "digest": digest_bytes(_read_regular_file_no_follow(path))})
    journal_evidence = _accepted_journal_sources(plan, source_state, events, entries, include_blocked=True)
    sources, records = journal_evidence.sources, journal_evidence.records
    observations = _replaced_independent_observations(plan, entries, events, source_state, record["replacement_node_ids"])
    expanded, reused = _replace_independent_reuse(plan, document, journal_evidence, preserved)
    expanded = _retain_review_history(expanded, history, _current_metadata_state(document), observations + reused, preserved)
    record["preserved_files"] = preserved
    record["forbidden_artifacts"] = sorted({*forbidden_artifacts("", {old: entries[old] for old in affected}), *(item["path"] for item in preserved)})
    expanded = _replacement_plan(expanded, record, partial=partial)
    if context is not None:
        expanded = _partial_audit_plan(expanded, node, context, record["replacement_node_ids"][node_id], _records(document, "captured_path_dispositions"))
    result = _publish_validation_continuation(
        document,
        args,
        plan,
        expanded,
        entries,
        sources,
        records,
        head,
        capture_bytes=capture_bytes,
        status="audit-continued" if partial else "audit-replaced",
        journal_events=events,
        replaced_node_id=node_id,
    )
    result["audit_continuation" if partial else "audit_replacement"] = record
    result_path = history / "result.json"
    result_bytes = _json_bytes(result)
    _write_bytes_atomically_once(result_path, result_bytes, mode=0o444)
    _write_bytes_atomically_once(
        marker,
        canonical_json(
            {
                "request_identity": request_identity,
                "result_path": str(result_path),
                "result_digest": digest_bytes(result_bytes),
                "continuation_path": result["continuation_path"],
            }
        ).encode(),
        mode=0o444,
    )
    return result


def _recovery_bytes(path: Path, digest: str) -> bytes:
    """Read the original validation attempt without trusting mutable paths."""
    content = _read_regular_file_no_follow(path)
    if digest_bytes(content) != digest:
        msg = "preserved validation recovery evidence changed"
        raise ValueError(msg)
    return content


def _verify_validation_recoveries(plan: GraphPlan) -> None:
    """Keep every failed attempt available and bound to its revision."""
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for recovery in plan.validation_recoveries:
        identity = (recovery["node_id"], tuple(recovery["source_state"]))
        if identity in seen:
            msg = "validation recovery budget exhausted for this node and source state"
            raise ValueError(msg)
        seen.add(identity)
        for artifact in recovery["preserved_files"]:
            path = Path(_required_text(artifact, "path"))
            content = _recovery_bytes(path, _required_text(artifact, "digest"))
            if path.name == "lifecycle.json":
                _verify_recovery_plan(plan, recovery, content)
    for replacement in (*plan.audit_replacements, *plan.audit_continuations):
        for artifact in _records(replacement, "preserved_files"):
            if digest_bytes(_read_regular_file_no_follow(Path(artifact["path"]))) != artifact["digest"]:
                msg = "preserved audit replacement evidence changed"
                raise ValueError(msg)


def _verify_recovery_plan(plan: GraphPlan, recovery: ValidationRecovery, original: bytes) -> None:
    """Verify the failed executor against the preserved plan before trusting the requested remedy."""
    prior = parse_json_object(original)["plan"]
    node_id = recovery["node_id"]
    original_unit = next((item for item in _records(prior, "coalesced_validation_units") if item["node_id"] == node_id), None)
    if original_unit is None or original_unit["source_state"] != recovery["source_state"] or digest_json(prior) != recovery["previous_plan_digest"]:
        msg = "validation recovery requires the recorded validation node, plan and source state"
        raise ValueError(msg)
    if "previous_features" in recovery and recovery["previous_features"] != original_unit["features"]:
        msg = "recorded previous features must match the failed executor"
        raise ValueError(msg)
    expected = replace(_validation_unit(original_unit), environment=recovery["environment"])
    if not recovery["checks_started"] and recovery["failure_kind"] == RELOCATION:
        root = run_control_repository(require_run_control(plan.review_lifecycle.run_control))
        replacement = relocated_unit(_validation_unit(original_unit), recovery["build_directory_change"], root, rule=recovery["build_directory_rule"])
        if replacement not in plan.coalesced_validation_units or replacement.environment != recovery["environment"]:
            msg = "relocated validator differs from the retained workload or output policy"
            raise ValueError(msg)
        return
    for unit in plan.coalesced_validation_units:
        if unit.node_id != node_id or unit.source_state != expected.source_state:
            continue
        # An environment-only launch retry has no explicit replacement mode. Its authority stays with the retained executor.
        if "executor_permissions" not in recovery and executor_permissions(unit.features) != executor_permissions(expected.features):
            msg = f"{node_id} must keep the recorded executor permissions for environment-only recovery"
            raise ValueError(msg)
        if recovery["failure_kind"] == "tool-probe-timeout" and _planned_validation_digest(unit) != _planned_validation_digest(expected):
            msg = "tool probe recovery requires the original command, target, source and executor permissions"
            raise ValueError(msg)


class _ExecutorPreflight(NamedTuple):
    observations: dict[str, Any]
    blockers: list[str]
    launch_blockers: list[str]
    launch_warnings: list[str]


def _preflight_executor(unit: ValidationUnit, prerequisite: dict[str, Any] | None, repository_root: Path, grants: dict[str, str]) -> _ExecutorPreflight:
    """Inspect the unit's executor prerequisites and working directories and return observations and blockers."""
    observations: dict[str, Any] = {"host_executables": [], "uv_projects": []}
    if not unit.execution_ids:
        return _ExecutorPreflight(observations, [], [], [])
    blockers: list[str] = []
    if prerequisite is None:
        blockers.append("executor/native availability has not been inspected for this unit")
    else:
        permissions = executor_permissions(unit.features)
        if prerequisite.get("sandbox_permissions", "use_default") != permissions:
            blockers.append(f"executor permission requirement not selected: sandbox_permissions={permissions}")
        if not prerequisite["native_available"]:
            blockers.append("native environment unavailable: " + prerequisite["reason"])
        if not prerequisite["executables"]:
            blockers.append("executor executables have not been declared for this command-bearing unit")
        # Explicit contexts avoid pretending that shell parsing finds nested tools.
        observations, executable_blockers = inspect_executor_executables(prerequisite, repository_root)
        blockers.extend(executable_blockers)
    if unit.commands and grants:
        blockers.extend(private_output_blockers(grants))
    blockers.extend(
        f"executor working directory must be absolute before dispatch: {directory!r}; replan with {_workspace_path(directory, repository_root)}"
        for directory in unit.working_directories
        if not Path(directory).is_absolute()
    )
    blockers.extend(
        f"executor working directory unavailable: {directory}"
        for directory in unit.working_directories
        if not _workspace_path(directory, repository_root).is_dir()
    )
    launches, launch_blockers, launch_warnings = inspect_launches(unit, prerequisite or {}, observations["uv_projects"])
    if launches:
        observations["launches"] = launches
    return _ExecutorPreflight(observations, [*blockers, *launch_blockers], launch_blockers, launch_warnings)


def _preflight_outputs(unit: ValidationUnit, repository_root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Classify declared output locations and report conflicts with approved artifacts or workspace effects."""
    observations: list[dict[str, Any]] = []
    blockers: list[str] = []
    approved = {artifact.path: artifact for artifact in unit.allowed_artifacts}
    paths = tuple(dict.fromkeys((*unit.expected_workspace_effects, *approved)))
    try:
        _coverage_layout(unit, repository_root, paths)
    except (OSError, ValueError) as error:
        blockers.append(f"cannot use coverage output layout: {format_exception_diagnostics(error)}")
    for path in paths:
        try:
            resolved = _unit_output(unit, repository_root, path).resolve()
            if not resolved.is_relative_to(repository_root) or (unit.requires_isolation and path in unit.expected_workspace_effects):
                _verified_artifact_status(str(resolved), "outside-repository", repository_root, unit.isolation_root)
            status = _git_path_status(repository_root, resolved)
            exists = resolved.exists() or resolved.is_symlink()
        except (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError) as error:
            blockers.append(f"cannot inspect output {path}: {format_exception_diagnostics(error)}")
            continue
        observations.append(
            {"path": path, "exists": exists, "repository_status": status, "required": path in approved and approved[path].artifact_digest is not None}
        )
        if status not in {"ignored", "outside-repository"}:
            blockers.append(f"expected_workspace_effects must name concrete ignored/output paths, not prose or source files: {path} ({status})")
        if path in approved and status != approved[path].repository_status:
            blockers.append(f"permitted output status differs from plan: {path}")
    return observations, blockers


def _retained_doi_nodes(plan: GraphPlan, continuation: dict[str, str], repository: Path) -> set[str]:
    """Exempt only the exact reports already accepted in this continuation's journal."""
    dispatches = read_json_object(Path(continuation["dispatches_path"]))
    state = _state(dispatches, "source_state")
    entries = _dispatches_by_node(dispatches, plan=plan, source_state=state)
    events, _, _ = read_execution_journal(Path(continuation["journal_path"]), plan=plan, source_state=state)
    journal = _accepted_journal_sources(plan, state, events, entries)
    retained: set[str] = set()
    for record in journal.records:
        if not isinstance(record, VerifiedValidationRecord) or (doi := record.expectation.validation_unit.doi_plan) is None:
            continue
        payload = record.record.payload
        if not payload.executions or payload.executions[0].outcome.exit_code not in (0, 1):
            continue
        if any(
            matches_report_output(item.path, repository, doi.request.report)
            and item.digest_mode == "content-sha256-v1"
            and _live_artifact_identity(item, repository) == (item.digest, item.digest_mode)
            for item in payload.artifacts
        ):
            retained.add(record.record.node_id)
    return retained


def _inspect_cache_paths(document: dict[str, Any], repository_root: Path) -> list[dict[str, Any]]:
    """Observe host access independently of the validator's narrower write grants."""
    return [cache_observation(_workspace_path(raw, repository_root)) for raw in _text_list(document, "cache_paths")]


def preflight_validation(document: dict[str, Any]) -> dict[str, Any]:
    """Inspect launch prerequisites without running recipes or changing the plan."""
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "preflight-validation")
    plan = _graph_plan(document["plan"])
    _verify_validation_recoveries(plan)
    repository_root = Path(_required_text(document, "repository_root"))
    if not repository_root.is_absolute() or not repository_root.is_dir():
        msg = "preflight repository_root must be an existing absolute directory"
        raise ValueError(msg)
    repository_root = repository_root.resolve()
    policy = {item["command"]: item for item in _records(document, "command_policy")}
    if len(policy) != len(document["command_policy"]):
        msg = "preflight command policy contains duplicate commands"
        raise ValueError(msg)
    prerequisites = {item["node_id"]: item for item in _records(document, "execution_prerequisites")}
    if len(prerequisites) != len(document.get("execution_prerequisites", [])) or set(prerequisites) - {
        unit.node_id for unit in plan.coalesced_validation_units
    }:
        msg = "execution_prerequisites must name unique planned validation nodes"
        raise ValueError(msg)
    cache_checks = _inspect_cache_paths(document, repository_root)
    units: list[dict[str, Any]] = []
    planned = {unit.node_id: unit for unit in plan.coalesced_validation_units}
    # A canonical recheck consumes the sealed original. It cannot recreate it.
    originals = {
        binding.original.node_id
        for binding in plan.software_doi_rechecks
        if (doi := planned[binding.original.node_id].doi_plan) is not None and doi.request.report == binding.original_report
    }
    if "continuation" in document:
        originals.update(_retained_doi_nodes(plan, document["continuation"], repository_root))
    ownership = plan_validation_outputs(planned, repository_root, fresh=planned.keys() - originals, retained=plan.retained_review_paths)
    cache_paths = unclaimed_caches(cache_checks, ownership.grants)
    shared = shared_cache_warnings(planned.values(), repository_root, ownership.grants)
    for unit in plan.coalesced_validation_units:
        blockers = [unit.planning_blocker] if unit.planning_blocker is not None else []
        if not unit.execution_ids:
            blockers.append("no local command; retain the hosted or unexecutable obligation as blocked")
        for command in unit.commands:
            decision = policy.get(command)
            if decision is None or decision["disposition"] != "allowed":
                blockers.append(
                    f"command policy: {command}: {decision['reason'] if decision is not None else 'not reviewed, including nested recipes and fixtures'}"
                )
        outputs, output_blockers = _preflight_outputs(unit, repository_root)
        output_blockers.extend(ownership.blockers[unit.node_id])
        grants = {} if output_blockers else ownership.grants[unit.node_id]
        executor = _preflight_executor(unit, prerequisites.get(unit.node_id), repository_root, grants)
        blockers.extend(executor.blockers)
        if any(not item["accessible"] for item in cache_checks):
            blockers.append("declared executor cache is inaccessible; remedy it before dispatch")
        units.append(
            {
                "node_id": unit.node_id,
                "blockers": [*blockers, *output_blockers],
                "status": "blocked" if blockers or output_blockers else "ready",
                "expected_outputs": [artifact.path for artifact in unit.allowed_artifacts],
                "output_observations": outputs,
                "warnings": executor.launch_warnings
                + validation_warnings(unit, grants, prerequisites.get(unit.node_id), cache_paths)
                + shared.get(unit.node_id, []),
                "launch_blockers": executor.launch_blockers,
                "executor_observations": executor.observations,
                "executor_requirements": {"sandbox_permissions": executor_permissions(unit.features)},
                "configuration_errors": output_blockers,
                "execution_blockers": blockers,
                "repository_findings": [],
            }
        )
    return {
        "schema_version": 1,
        "plan_digest": graph_plan_digest(plan),
        "status": "blocked" if any(unit["blockers"] for unit in units) else "ready",
        "units": units,
        "cache_checks": cache_checks,
        **recipe_guidance(plan.coalesced_validation_units),
        "validation_reuse_prerequisite": validation_reuse_prerequisite(repository_root),
        "limits": (
            "Read-only prerequisite observations; do not certify command execution or sandbox write permission. "
            "Capture blocked evidence and continue independent audits when authorized."
        ),
    }


def recover_validation_launch(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Replace one proven unstarted validator after an explicit executor remedy."""
    return _recover_validation(document, args, checks_started=False)


def recover_validation_execution(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Retry one failed aggregate after a proven executor restriction or an authorized probe timeout."""
    return _recover_validation(document, args, checks_started=True)


def _verify_probe_timeout(diagnostic: str, log: bytes, unit: ValidationUnit) -> None:
    """Recognize a complete, timed version command in the original process diagnostic."""
    match = re.fullmatch(
        r"(?:Semgrep scanner verification failed: )?command timed out after (?P<seconds>[0-9]+(?:\.[0-9]+)?) seconds: "
        r"(?P<binary>[^;\r\n|&]+?) (?P<flags>(?:--disable-version-check )?--version)",
        diagnostic,
    )
    if match is None or not 0 < float(match["seconds"]) < float("inf"):
        msg = "tool probe recovery requires the timed-out version command and its positive deadline"
        raise ValueError(msg)
    binary = match["binary"]
    tool = re.split(r"[/\\]", binary)[-1].casefold().removesuffix(".exe")
    # The locked Semgrep verifier renders absolute paths unquoted, including spaces.
    semgrep = tool == "semgrep" and match["flags"] == "--disable-version-check --version"
    declared = match["flags"] == "--version" and re.search(rf"(?<![\w.-]){re.escape(tool)}(?![\w.-])", unit.toolchain, re.IGNORECASE) is not None
    executable = re.fullmatch(r"(?:(?:[A-Za-z]:)?[/\\](?:[^/\\\r\n]+[/\\])*)?[\w.+-]+", binary)
    # Allow a literal space-dash-space in a directory name, but no embedded
    # option or second absolute path in the unquoted diagnostic.
    if not (semgrep or declared) or executable is None or re.search(r"\s+(?:-(?! )|[/\\])", binary):
        msg = "tool probe recovery requires an identified executable and only version probe arguments"
        raise ValueError(msg)
    # The CLI prints to stderr and returns 1. In a pytest consumer the failure
    # can therefore surface as an assertion on that exit code.
    lines = re.sub(rb"\x1b\[[0-9;]*m", b"", log)
    prefix = rb"^(?:E[ \t]+)?(?:[\w.]*RuntimeError: |research-repo-tools: )?(?:Semgrep scanner verification failed: )?"
    suffix = rb"(?:; request research-repo-tools\[semgrep\].*)?[ \t\r]*$"
    probe = re.search(prefix + re.escape(diagnostic.encode()) + suffix, lines, re.MULTILINE)
    if probe is None or not _probe_is_only_failure(lines, probe):
        msg = "original log must show the complete tool probe timeout without an independent assertion failure"
        raise ValueError(msg)


def _probe_is_only_failure(log: bytes, probe: re.Match[bytes]) -> bool:
    """Require a standalone probe diagnostic or the known single pytest CLI failure."""
    if log.strip() == probe[0].strip():
        return True
    # Account for the known failure and runner summaries before inspecting the rest of the aggregate.
    other = log[: probe.start()] + log[probe.end() :]
    other = re.sub(rb"^=+ FAILURES =+$|\b0 (?:failed|errors?)\b", b"", other, flags=re.MULTILINE)
    other = re.sub(rb"^error: recipe \S+ failed on line \d+ with exit code 1\s*\Z", b"", other, count=1, flags=re.MULTILINE)
    # A direct version probe can follow successful commands in the same aggregate.
    if not probe[0].startswith(b"E ") and all(
        re.fullmatch(rb"\d+ (?:checks? |tests? )?passed(?: in [\d.]+s)?", line.strip()) for line in other.splitlines() if line.strip()
    ):
        return True
    other = re.sub(rb"^FAILED \S*semgrep\S*::\S+", b"", other, count=1, flags=re.MULTILINE)
    other, summaries = re.subn(rb"^[= \t]*1 failed\b", b"", other, count=1, flags=re.MULTILINE)
    other = re.sub(rb"\bAssertionError: assert 1 == 0[ \t]*$", b"", other, flags=re.MULTILINE)
    if re.search(rb"\b(?:fail(?:ed|ures?)?|errors?|panicked|panic|fatal)\b|\b\w*(?:Error|Exception):|^Traceback ", other, re.IGNORECASE | re.MULTILINE):
        return False
    return (
        probe[0].startswith(b"research-repo-tools: Semgrep scanner verification failed: ")
        and re.search(rb"^>[ \t]+assert main\([^\n]*['\"]semgrep['\"][^\n]*['\"]check-fixtures['\"]", log, re.MULTILINE) is not None
        and re.findall(rb"^E[ \t]+(?:AssertionError: )?assert ([^\r\n]+)", log, re.MULTILINE) == [b"1 == 0"]
        and summaries == 1
    )


def _doi_failure_receipt(document: dict[str, Any], verified: VerifiedValidationRecord, metadata: dict[str, Any]) -> bytes:
    """Recover only a permission denial retained by the Python operation itself."""
    failure = document["failure_evidence"]
    diagnostic = _required_text(failure, "diagnostic")
    receipt = _verified_workspace_audit(metadata, verified.artifact_bytes).get("doi_receipt")
    if not isinstance(receipt, str):
        msg = "DOI execution recovery requires the original timing receipt"
        raise TypeError(msg)
    finished = parse_json_object(receipt.encode().splitlines()[1])
    details = finished.get("failure")
    if (
        document["failure_kind"] != "executor-permission"
        or "log_path" in failure
        or finished.get("exit_code") != 2
        or not isinstance(details, dict)
        or type(details.get("errno")) is not int
        or details["errno"] not in (errno.EPERM, errno.EACCES)
        or details.get("diagnostic") != diagnostic
        or diagnostic not in verified.record.payload.executions[0].evidence
    ):
        msg = "DOI execution recovery requires its recorded permission denial"
        raise ValueError(msg)
    return receipt.encode()


def _execution_failure_log(document: dict[str, Any], root: Path, verified: VerifiedValidationRecord, metadata: dict[str, Any]) -> bytes:
    """Require the single failed aggregate's exact log and matching diagnostic."""
    unit = verified.expectation.validation_unit
    executions = verified.record.payload.executions
    # A failed aggregate may contain passed subchecks. Separately successful
    # commands are not retryable; this path never rewrites or splices a ledger.
    if (
        len(unit.execution_ids) != 1
        or len(executions) != 1
        or not isinstance(executions[0].outcome, FailedExecution)
        or verified.record.payload.status is not ValidationStatus.FAILED
    ):
        msg = "execution recovery requires one failed command; never replay separately passed commands"
        raise ValueError(msg)
    if unit.doi_plan is not None:
        return _doi_failure_receipt(document, verified, metadata)
    failure = document["failure_evidence"]
    diagnostic = _required_text(failure, "diagnostic")
    taplo_panic = bool(
        re.search(r"\b(?:darwin|macos)\b", unit.platform, re.IGNORECASE)
        and re.search(r"\btaplo\b", unit.toolchain, re.IGNORECASE)
        and "workspace-write" in unit.environment.casefold()
        and executor_permissions(unit.features) == "use_default"
        and re.search(
            r"panicked at [^\n]*system-configuration-[0-9.]+/src/dynamic_store\.rs:\d+(?::\d+)?:?\s*\n?Attempted to create a NULL object\.", diagnostic
        )
    )
    probe_timeout = document["failure_kind"] == "tool-probe-timeout"
    if (
        not probe_timeout
        and not taplo_panic
        and not re.search(r"PermissionError: \[Errno (?:1|13)\]|Operation not permitted|Permission denied|EACCES|EPERM", diagnostic)
    ):
        msg = "execution recovery requires a concrete executor permission-denial diagnostic or a bound macOS Taplo sandbox panic"
        raise ValueError(msg)
    log_path = _required_text(failure, "log_path")
    log = next((artifact for artifact in verified.record.payload.artifacts if artifact.path == log_path and artifact.kind == "log"), None)
    if log is None or log.digest_mode != "content-sha256-v1" or log_path not in executions[0].artifact_paths:
        msg = "execution recovery log must be an exact recorded log artifact of the failed command"
        raise ValueError(msg)
    log_bytes = _read_regular_file_no_follow(_workspace_path(log_path, root))
    diagnostic_in_log = diagnostic.encode("utf-8") in log_bytes
    if taplo_panic:
        # The panic spans lines, but compiled execution evidence is one line.
        # Normalize whitespace only for this signature; retain the raw byte digest.
        diagnostic_in_log = " ".join(diagnostic.split()) in " ".join(log_bytes.decode("utf-8", errors="replace").split())
    if digest_bytes(log_bytes) != log.digest or not diagnostic_in_log or diagnostic not in executions[0].evidence:
        msg = "execution recovery diagnostic or log differs from compiled failure evidence"
        raise ValueError(msg)
    if probe_timeout:
        if verified.record.payload.failure_kind is FailureKind.SOURCE:
            msg = "a recorded source failure cannot authorize a tool probe retry"
            raise ValueError(msg)
        _verify_probe_timeout(diagnostic, log_bytes, unit)
    return log_bytes


def _verify_failure_workspaces(dispatch: dict[str, Any], verified: VerifiedValidationRecord, metadata: dict[str, Any], snapshots: dict[str, bytes]) -> None:
    """Verify both original observations against the journal-bound compiler report before reserving a retry."""
    audit = _validation_workspace_audit(dispatch, verified.expectation.validation_unit)
    # Direct compilation receives records only. File-backed compilation also binds the exact bytes.
    original = _verified_workspace_audit(metadata, verified.artifact_bytes)
    for field in ("doi_receipt", "timing"):
        if field in original:
            audit[field] = original[field]
    if "observation_digests" in original:
        audit["observation_digests"] = {phase: digest_bytes(snapshots[f"{phase}-workspace.json"]) for phase in ("before", "after")}
    if audit != original:
        msg = "execution recovery workspace snapshots differ from compiled artifact identities or the original workspace audit"
        raise ValueError(msg)


def _execution_failure_snapshots(
    document: dict[str, Any], entry: dict[str, Any], metadata: dict[str, Any], verified: VerifiedValidationRecord, marker: Path | None
) -> tuple[dict[str, bytes], _ProbeReservation | None]:
    """Bind the failed execution to its captures, workspace observations and log."""
    unit = verified.expectation.validation_unit
    failure = document["failure_evidence"]
    dispatch: dict[str, Any] = {**entry["dispatch"]}
    evidence_name = "failure.jsonl" if unit.doi_plan is not None else "failure.log"
    snapshots = {evidence_name: _execution_failure_log(document, Path(dispatch["repository_root"]), verified, metadata)}
    current_state = _current_metadata_state(document)
    dispatch["external_metadata_transitions"] = document.get("external_metadata_transitions", [])
    for phase in ("before", "after"):
        capture_path = Path(failure[f"{phase}_capture"])
        capture_bytes = _read_regular_file_no_follow(capture_path)
        capture = parse_json_object(capture_bytes)
        if _capture_fingerprints(capture) != current_state:
            msg = "execution recovery requires unchanged before/after source captures"
            raise ValueError(msg)
        dispatch[f"{phase}_state"] = list(current_state)
        workspace_path = Path(failure[f"workspace_{phase}"])
        workspace_bytes = _read_regular_file_no_follow(workspace_path)
        workspace = _parse_workspace_observation(workspace_path, workspace_bytes, require_seal=False)
        if phase == "after":
            dispatch["source_capture"] = capture
            if (verified.archived_workspace_json is not None or "next_action" in workspace) and canonical_json(workspace) != verified.archived_workspace_json:
                msg = "execution recovery workspace differs from the compiled after observation"
                raise ValueError(msg)
            dispatch["workspace_after"] = _validation_after_records(workspace, workspace_path, dispatch)
            if "next_action" in workspace:
                verify_live_source(capture)
        else:
            observed = current_state if dispatch["external_metadata_transitions"] else None
            dispatch["workspace_before"] = _ordinary_workspace_records(workspace, workspace_path, unit.node_id, unit.source_state, observed)
        snapshots[f"{phase}-capture.json"] = capture_bytes
        snapshots[f"{phase}-workspace.json"] = workspace_bytes
    _verify_failure_workspaces(dispatch, verified, metadata, snapshots)
    reservation = _ProbeReservation(marker, dispatch) if marker is not None else None
    if reservation is not None:
        reservation.verify(snapshots["after-capture.json"], document)
    _body, artifacts = _validation_artifacts_body(unit, _workspace_snapshot(dispatch, "workspace_after"), passed=False)
    recorded_artifacts = _records(verified.to_document(), "artifacts")
    if len(artifacts) != len(recorded_artifacts) or any(
        any(asdict(artifact).get(key) != value for key, value in recorded.items()) for artifact, recorded in zip(artifacts, recorded_artifacts, strict=True)
    ):
        msg = "execution recovery workspace snapshots differ from compiled artifact identities"
        raise ValueError(msg)
    return snapshots, reservation


def _recover_validation(document: dict[str, Any], args: argparse.Namespace, *, checks_started: bool) -> dict[str, Any]:
    """Serialize the journal snapshot and retry reservation with compilation."""
    binding = _graph_plan(document["plan"]).review_lifecycle.run_control
    with run_control_lock(binding, journal=args.journal):
        return _recover_validation_locked(document, args, checks_started=checks_started)


def _probe_reservation(plan: GraphPlan, node_id: str, state: tuple[str, str, str], evidence_id: str) -> Path:
    """The final manifest reserves one retry across all journals sharing the failed attempt."""
    identity_path = Path(require_run_control(plan.review_lifecycle.run_control).identity.path)
    return identity_path.with_name(f"probe-{digest_json([node_id, state, evidence_id])[7:]}.json")


def _reservation_hint(marker: Path | None) -> str:
    """Point to a prior reservation without granting permission to dispatch its work."""
    if marker is None or not marker.is_file(follow_symlinks=False):
        return ""
    return f". No new retry authorized. Inspect the existing continuation for this failed attempt at {marker}"


def _require_unchanged_launch_workspace(audit: dict[str, Any]) -> None:
    """Even permitted coverage parent creation contradicts an unstarted launch."""
    if audit.get("changed_paths") or (
        audit.get("observed") and (not audit.get("before_records_digest") or audit["before_records_digest"] != audit.get("after_records_digest"))
    ):
        msg = "launch recovery requires an unchanged validation workspace"
        raise ValueError(msg)


def _verify_launch_recovery(record: VerifiedValidationRecord, metadata: dict[str, Any], dispatch: dict[str, Any], denial: dict[str, Any] | None) -> None:
    """Require a verified failed spawn or a coordinator denial for the original unstarted launch."""
    audit = _verified_workspace_audit(metadata, record.artifact_bytes)
    _require_unchanged_launch_workspace(audit)
    if denial is None:
        if not record.blocked_before_start:
            msg = "launch recovery requires verified evidence that no command started"
            raise ValueError(msg)
        return
    original = audit.get("blocked_timing")
    if not original or original["receipts"] or _required_text(denial, "diagnostic") not in record.record.payload.limitations:
        msg = "coordinator denial requires an unreceipted launch and the blocked worker's exact diagnostic"
        raise ValueError(msg)
    timing = completed_timing(dispatch, list(_records(record.to_document(), "executions")), blocked=True, prelaunch_denial=denial)
    if not timing.get("launch_blocked") or timing["manifest"] != original["manifest"]:
        msg = "coordinator denial differs from the compiled launch"
        raise ValueError(msg)


def _recover_validation_locked(document: dict[str, Any], args: argparse.Namespace, *, checks_started: bool) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    """Publish one source-preserving attempt without relaxing either entry gate."""
    _require_running_review(document, args.journal)
    operation = "recover-validation-execution" if checks_started else "recover-validation-launch"
    require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, operation)
    plan = _graph_plan(document["plan"])
    _verify_validation_recoveries(plan)
    source_state = _state(document, "source_state")
    node_id = _required_text(document, "node_id")
    probe_timeout = checks_started and document["failure_kind"] == "tool-probe-timeout"
    previous = next((item for item in plan.validation_recoveries if item["node_id"] == node_id and tuple(item["source_state"]) == source_state), None)
    marker = None
    if probe_timeout:
        node = next((item for item in plan.actual_worker_nodes if item.node_id == node_id and item.mode == "validation"), None)
        if node is not None:
            original = previous["previous_evidence_id"] if previous is not None and previous["checks_started"] else _expected_evidence_id(node, plan)
            marker = _probe_reservation(plan, node_id, source_state, original)
    capture_bytes = _read_regular_file_no_follow(args.current_capture)
    if _capture_fingerprints(parse_json_object(capture_bytes)) != _current_metadata_state(document):
        msg = "validation recovery requires unchanged source state" + _reservation_hint(marker)
        raise ValueError(msg)
    events, state, head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    entries = _continuation_entries(plan, source_state, args.dispatches, args.journal, getattr(args, "output", None))
    unit = next((item for item in plan.coalesced_validation_units if item.node_id == node_id), None)
    expected_status = "accepted" if checks_started else "blocked"
    if unit is None or state.get(node_id) != expected_status or not unit.execution_ids or unit.planning_blocker is not None:
        msg = (
            "execution recovery requires accepted failed owner evidence from an executable validator"
            if checks_started
            else "recovery requires a blocked executable validator, not a planning or check failure"
        )
        raise ValueError(msg)
    if any(status in {"in-flight", "awaiting-replan"} for status in state.values()):
        msg = "validation recovery requires quiescent execution without active or source-mutated nodes"
        raise ValueError(msg)
    if previous is not None:
        msg = "validation recovery budget exhausted for this node and source state" + _reservation_hint(marker)
        raise ValueError(msg)
    environment = _required_text(document, "environment")
    permission_change = _required_text(document, "permission_change")
    if permission_change.strip().casefold() != "none" and "executor_permissions" not in document:
        msg = "permission recovery requires explicit executor_permissions for the replacement dispatch"
        raise ValueError(msg)
    features = remedied_features(unit.features, document["executor_permissions"]) if "executor_permissions" in document else unit.features
    if not checks_started or probe_timeout:
        _require_execution_remedy(document, unit.features)
    if probe_timeout:
        features = unit.features
        if environment.strip() == unit.environment.strip():
            msg = "tool probe recovery requires a changed environment for the authorized remedy"
            raise ValueError(msg)
    elif not checks_started and environment.strip() == unit.environment.strip() and permission_change.strip().casefold() == "none":
        msg = "recovery requires a recorded environment or permission change"
        raise ValueError(msg)
    journal_evidence = _accepted_journal_sources(plan, source_state, events, entries, include_blocked=True)
    sources, records = journal_evidence.sources, journal_evidence.records
    # A launch that never started has no Git-dependent conclusion to carry forward.
    pending = [
        record
        for record in records
        if not (not checks_started and isinstance(record, VerifiedValidationRecord) and record.record.node_id == node_id and record.blocked_before_start)
    ]
    if blockers := _metadata_evidence_blockers(document, pending, scheduling_plan=plan):
        raise ValueError("; ".join(blockers))
    failed_source = sources.get(node_id)
    if failed_source is None:
        msg = "recovery requires compiled, journal-bound launch-failure evidence"
        raise ValueError(msg)
    bound_source = _load_evidence_source(failed_source, require_normalized=True)
    if not isinstance(bound_source, VerifiedValidationRecord):
        msg = "recovery requires normalized validation evidence"
        raise ValueError(msg)  # noqa: TRY004 - preserve the invalid-evidence diagnostic for recovery.
    evidence = bound_source.evidence
    metadata = read_json_object(Path(failed_source["metadata_path"]))
    if probe_timeout and marker != _probe_reservation(plan, node_id, source_state, evidence.evidence_id):
        msg = "probe reservation does not match the journal-bound validation attempt"
        raise ValueError(msg)
    execution_snapshots = {}
    reservation = None
    if checks_started:
        if probe_timeout and bound_source.expectation.validation_unit != unit:
            msg = "tool probe recovery requires the exact failed validation unit"
            raise ValueError(msg)
        try:
            if probe_timeout:
                _verify_probe_source(capture_bytes, entries[node_id]["dispatch"]["repository_root"], document)
            execution_snapshots, reservation = _execution_failure_snapshots(document, entries[node_id], metadata, bound_source, marker)
            _require_execution_remedy(document, bound_source.expectation.validation_unit.features)
        except (OSError, ValueError) as error:
            if not (hint := _reservation_hint(marker)):
                raise
            msg = f"{error}{hint}"
            if isinstance(error, EvaluationBoundaryError):
                raise EvaluationBoundaryError(error.kind, msg) from error
            raise ValueError(msg) from error
    elif bound_source.record.payload.status is not ValidationStatus.BLOCKED or any(
        isinstance(item.outcome, (PassedExecution, FailedExecution)) for item in bound_source.record.payload.executions
    ):
        msg = "checks already started; preserve their results as owner evidence"
        raise ValueError(msg)
    else:
        _verify_launch_recovery(bound_source, metadata, entries[node_id]["dispatch"], document.get("prelaunch_denial"))
    if unit.doi_plan is not None:
        require_fresh_doi_report(Path(unit.doi_plan.request.report))
    recovery = {key: document[key] for key in ("node_id", "failure_kind", "checks_started", "reason", "remedy", "environment", "permission_change")}
    if "prelaunch_denial" in document:
        recovery["prelaunch_denial"] = document["prelaunch_denial"]
    if "executor_permissions" in document:
        recovery.update(executor_permissions=document["executor_permissions"], previous_features=list(unit.features))
    if checks_started:
        recovery.update(failure_evidence=document["failure_evidence"], previous_evidence_id=evidence.evidence_id)
    if probe_timeout:
        recovery["retry_authorized"] = document["retry_authorized"]
    recovery.update(
        {
            "source_state": list(source_state),
            "previous_environment": unit.environment,
            "previous_plan_digest": graph_plan_digest(plan),
            "previous_journal_head": head,
        }
    )
    identity = digest_json(recovery)[7:23]
    recovery["attempt_id"] = f"validation-recovery:{identity}"
    history_kind = "execution" if checks_started else "launch"
    history = _publication_path(document, f"{history_kind}-history-{identity}")
    history.mkdir(parents=True, exist_ok=True)
    preserved: list[dict[str, str]] = []
    # Snapshot the journal: future appends must not invalidate historical evidence.
    snapshots = {
        **execution_snapshots,
        "lifecycle.json": canonical_json({key: document[key] for key in ("plan", "source_state", "external_metadata_transitions") if key in document}).encode(),
        "execution.jsonl": _read_regular_file_no_follow(args.journal),
        "dispatches.json": _read_regular_file_no_follow(args.dispatches),
    }
    for name, content in snapshots.items():
        path = history / name
        _write_bytes_atomically_once(path, content, mode=0o444)
        preserved.append({"path": str(path), "digest": digest_bytes(content)})
    for path_text in [failed_source["artifact_path"], failed_source["metadata_path"], metadata.get("worker_payload_path")]:
        if path_text is not None:
            path = Path(path_text).resolve()
            preserved.append({"path": str(path), "digest": digest_bytes(_read_regular_file_no_follow(path))})
    recovery["preserved_files"] = preserved
    expanded = replace(
        plan,
        validation_recoveries=(*plan.validation_recoveries, _validation_recovery_record(recovery)),
        coalesced_validation_units=tuple(
            replace(item, environment=environment, features=features) if item.node_id == node_id else item for item in plan.coalesced_validation_units
        ),
    )
    retained_sources = {key: value for key, value in sources.items() if key != node_id}
    retained_records = [record for record in records if _record_document(record).get("node_id") != node_id]
    return _publish_validation_continuation(
        document,
        args,
        plan,
        expanded,
        entries,
        retained_sources,
        retained_records,
        head,
        capture_bytes=capture_bytes,
        status="recovered",
        journal_events=events,
        replaced_node_id=node_id,
        reservation=reservation,
    )


def _reconciled_handoffs(
    plan: GraphPlan, normalized_by_evidence: dict[str, dict[str, Any]], accepted_review_ids: tuple[str, ...]
) -> tuple[list[dict[str, Any]], tuple[str, ...], tuple[str, ...]]:
    """Match accepted handoffs to routing decisions and return ordered records, unresolved IDs, and blockers."""
    decisions = {decision.catalog_id: decision for decision in plan.routing_decisions}
    requirement_nodes = dict(plan.requirement_to_node)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    blockers: list[str] = []
    unresolved: list[str] = []
    resolved_dispositions = {"exact-evidence-reused", "selected", "user-excluded"}
    for evidence_id in accepted_review_ids:
        normalized = normalized_by_evidence.get(evidence_id, {})
        for raw in normalized.get("handoffs", []):
            if not isinstance(raw, dict):
                continue
            handoff_id = _required_text(raw, "handoff_id")
            catalog_id = _required_text(raw, "catalog_id")
            if handoff_id in seen:
                blockers.append(f"duplicate handoff identity {handoff_id}")
                continue
            seen.add(handoff_id)
            decision = decisions.get(catalog_id)
            disposition = decision.disposition if decision is not None else "unknown-catalog"
            resolved = disposition in resolved_dispositions
            routed_node_id = requirement_nodes.get(decision.requirement_id) if decision is not None else None
            record = {
                "catalog_id": catalog_id,
                "disposition": disposition,
                "handoff_id": handoff_id,
                "originating_evidence_id": evidence_id,
                "originating_node_id": normalized.get("node_id"),
                "resolution": "resolved-by-current-plan" if resolved else "new-routing-trigger",
                "routed_node_id": routed_node_id,
            }
            records.append(record)
            if not resolved:
                unresolved.append(handoff_id)
                blockers.append(
                    f"handoff {handoff_id} from {catalog_id} on node {normalized.get('node_id')} remains {disposition} and requires routing expansion"
                )
    return sorted(records, key=lambda item: str(item["handoff_id"])), tuple(sorted(unresolved)), tuple(blockers)


def reconcile_handoffs(document: dict[str, Any]) -> dict[str, Any]:
    """Resolve already-covered handoffs and return only genuine routing triggers."""
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "reconcile-handoffs requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(document, "source_state")
    planned_node_ids = {node.node_id for node in plan.actual_worker_nodes}
    exact_reuse_ids = {evidence_id for _requirement_id, evidence_id in plan.exact_reused_review_evidence}
    normalized: dict[str, dict[str, Any]] = {}
    accepted: list[str] = []
    for source in _evidence_sources(document, plan):
        bound_source = _load_evidence_source(source, require_normalized=True)
        if not isinstance(bound_source, LoadedReviewSource):
            continue
        expectation, evidence = bound_source.expectation, bound_source.evidence
        record = bound_source.to_document()
        if review_source_state_blockers(plan, expectation, evidence, source_state) or not assess_review_evidence(expectation, evidence).satisfies_requirements:
            continue
        if evidence.node_id not in planned_node_ids and evidence.evidence_id not in exact_reuse_ids:
            continue
        if record is not None:
            normalized[evidence.evidence_id] = record
            accepted.append(evidence.evidence_id)
    records, unresolved, blockers = _reconciled_handoffs(plan, normalized, tuple(sorted(accepted)))
    return {
        "blockers": list(blockers),
        "handoffs": records,
        "new_routing_triggers": [record for record in records if record["handoff_id"] in unresolved],
        "schema_version": 1,
        "status": "resolved" if not unresolved else "requires-expansion",
        "unresolved_handoff_ids": list(unresolved),
    }


def _delivery_validation_coverage(item: dict[str, Any], accepted: dict[str, Any], snapshot: ReviewSourceSnapshot | None) -> dict[str, Any]:
    """Add source-bound hosted coverage while retaining the observer's platform as a separate field."""
    if item["execution"] != "hosted":
        return item
    return {
        **{key: value for key, value in item.items() if key != "platform"},
        "observer_platform": item["platform"],
        **hosted_coverage(accepted.get(item["node_id"], {}), snapshot),
    }


def _proof_limitations(plan: GraphPlan) -> list[dict[str, Any]]:
    """Keep endpoint proof limits visible through subsequent repair and report steps."""
    epochs = plan.review_lifecycle.interleaved_repair_epochs
    return [{**asdict(MissingIntermediateCapture()), "repair_epochs": list(epochs)}] if epochs else []


def _delivery_snapshot(document: dict[str, Any], snapshots: Sequence[ReviewSourceSnapshot]) -> ReviewSourceSnapshot | None:
    """Use one verified inventory for review scope and hosted validation coverage."""
    current = _current_metadata_state(document)
    if capture := document.get("delivery_capture"):
        verify_live_source(capture)
        snapshot = source_snapshot(capture)
        if snapshot.source_state != current:
            msg = "delivery scope differs from the current reviewed capture"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        return snapshot
    if "scholarly_doi_resolutions" in document:
        msg = "scholarly DOI reconciliation requires a full current capture"
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    return next((snapshot for snapshot in snapshots if snapshot.source_state == current), None)


def _delivery_history_status(
    plan: GraphPlan, accepted: dict[str, Any], current_state: tuple[str, str, str], *, document: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Check structural coverage and, for delivery or proof, require individual finding judgments."""
    history, verifications = _historical_delivery(plan.delivery_history, accepted, current_state, plan)
    if document is not None:
        _reconcile_rechecked_findings(document.get("finding_reconciliations", {}), history, current_state)
    # A narrowed review can split one prior artifact across several paths.
    # Retain each finding's decision, with one readiness blocker per artifact.
    reasons: dict[str, set[str]] = {}
    for item in history:
        if item["findings"] and item["current_disposition"] == "awaiting-verification":
            reasons.setdefault(item["evidence_id"], set()).add("is awaiting verification")
        for decision in item.get("finding_dispositions", ()):
            if decision["disposition"] == "needs-reconciliation":
                reasons.setdefault(item["evidence_id"], set()).add("needs reconciliation")
            elif decision["disposition"] == "still-open":
                reasons.setdefault(item["evidence_id"], set()).add("has an open finding")
    blockers = [f"historical evidence {key} {' and '.join(sorted(values))}" for key, values in reasons.items()]
    return history, verifications, blockers


def _reconcile_rechecked_findings(submitted: object, history: list[dict[str, Any]], state: tuple[str, str, str]) -> None:
    """Bind coordinator judgments to individual findings only after the blind reviews have returned."""
    if not isinstance(submitted, dict) or not all(isinstance(key, str) and _single_line(key) for key in submitted):
        msg = "finding reconciliations require an object keyed by finding disposition ID"
        raise ValueError(msg)
    pending = submitted.copy()
    for item in history:
        if item["current_disposition"] != "rechecked" or not item["findings"]:
            continue
        owners = item.get("current_owners", [(item["current_evidence_id"], item["current_artifact_digest"])])
        decisions = []
        for index, finding in enumerate(item["findings"]):
            identity = digest_json([item["node_id"], item["evidence_id"], item["artifact_digest"], index, finding, owners, state])
            decision = {"id": identity}
            disposition = "needs-reconciliation"
            if identity in pending:
                raw = pending.pop(identity)
                if not isinstance(raw, dict) or set(raw) != {"disposition", "reason"}:
                    msg = "finding reconciliation requires a disposition and reason"
                    raise ValueError(msg)
                disposition = _required_text(raw, "disposition")
                if disposition not in {"resolved", "dismissed", "still-open"}:
                    msg = "unknown finding reconciliation disposition"
                    raise ValueError(msg)
                if not _validation_line(raw["reason"]):
                    msg = "finding reconciliation requires a nonblank single-line reason"
                    raise ValueError(msg)
                decision["reason"] = raw["reason"]
            decision["disposition"] = disposition
            decisions.append(decision)
        item["finding_dispositions"] = decisions
    if pending:
        msg = "stale or unknown finding reconciliation ID"
        raise ValueError(msg)


def _delivery_doi_resolutions(submission: dict[str, Any] | None, records: dict[str, dict[str, Any]], blockers: list[str]) -> dict[str, dict[str, Any]]:
    """Bind reviewer judgments to unique current local validation artifacts."""
    if submission is None:
        return {}
    require_schema_definition(submission, _SYNTHESIS_PAYLOAD_SCHEMA, "routineScholarlyDoiResolutions")
    resolutions = {}
    submitted = {item["evidence_id"]: item for item in submission["resolutions"]}
    counts = Counter(item["evidence_id"] for item in submission["resolutions"])
    for identity, item in submitted.items():
        record = records.get(identity)
        if counts[identity] != 1 or record is None or item["artifact_digest"] != record["artifact_digest"] or record["status"] != "failed":
            blockers.append(f"scholarly DOI resolution requires a unique current failed validation artifact: {identity}")
            continue
        resolutions[identity] = item["scholarly_doi_resolution"]
    return resolutions


def _delivery_validation_blockers(
    validations: list[dict[str, Any]],
    evidence: Sequence[EvidenceRecord],
    document: dict[str, Any],
    snapshot: ReviewSourceSnapshot | None,
    *,
    control: RunControlBinding | None = None,
) -> list[str]:
    """Keep the failed execution visible and change only its own readiness disposition."""
    local = {item["node_id"]: item for item in validations if item["execution"] == "local"}
    validators = [item for item in evidence if isinstance(item, VerifiedValidationRecord)]
    stale = set(_text_list(document, "stale_evidence_ids"))
    counts = Counter(item.record.evidence_id for item in validators)
    nodes = Counter(item.record.node_id for item in validators)
    records = {
        item.record.evidence_id: item.to_document()
        for item in validators
        if item.record.node_id in local
        and counts[item.record.evidence_id] == nodes[item.record.node_id] == 1
        and item.record.evidence_id not in stale
        and snapshot is not None
        and local[item.record.node_id]["status"] in {"passed", "failed"}
        and item.expectation.validation_unit.doi_plan is not None
        and (item.record.source_inputs == snapshot or not validation_applicability(item, target=snapshot, current_unit=item.expectation.validation_unit))
    }
    blockers: list[str] = []
    resolutions = _delivery_doi_resolutions(document.get("scholarly_doi_resolutions"), records, blockers)
    for identity, record in records.items():
        if record["status"] != "failed":
            continue
        review = delivery_doi_review(record, resolutions.get(identity), records, control=control)
        if "error" in review:
            blockers.append(f"scholarly DOI resolution for {identity}: {review['error']}")
        if review["checks"]:
            local[record["node_id"]]["scholarly_doi"] = review
    for item in validations:
        status = item.get("delivered_source_status", item["status"])
        if item["required"] and status not in {"passed", "reused"} and not item.get("scholarly_doi", {}).get("reconciled"):
            blockers.append(f"required validation {item['node_id']}: {status}")
    return blockers


def _delivery_recovery_history(plan: GraphPlan, state: tuple[str, str, str], validations: list[dict[str, Any]], accepted: dict[str, dict[str, Any]]) -> None:
    """Report the failed attempt alongside the current outcome without counting it as a second obligation."""
    _verify_validation_recoveries(plan)
    rows = {row["node_id"]: row for row in validations}
    for recovery in plan.validation_recoveries:
        if recovery["checks_started"] and tuple(recovery["source_state"]) == state and recovery["node_id"] in rows:
            item = rows[recovery["node_id"]]
            item["execution_recovery"] = {
                "attempt_id": recovery["attempt_id"],
                "failure_kind": recovery["failure_kind"],
                "remedy": recovery["remedy"],
                "previous_status": "failed",
                "previous_evidence_id": recovery["previous_evidence_id"],
                "replacement_status": item["status"],
                "replacement_evidence_id": accepted.get(item["node_id"], {}).get("evidence_id"),
            }


def _delivery_evidence(document: dict[str, Any], plan: GraphPlan) -> tuple[list[EvidenceRecord], list[str]]:
    """Apply one source, dispatch and plan boundary to delivery and explicit follow-ups."""
    state = _state(document, "source_state")
    if _state(document, "current_source_state") != _current_metadata_state(document):
        msg = "delivery report requires the current reviewed capture"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    evidence_records: list[EvidenceRecord] = []
    rejected = []
    for source in _evidence_sources(document, plan):
        bound_source = _plan_evidence(source, plan)
        expectation = bound_source.expectation
        evidence = bound_source.evidence
        record = _loaded_record(bound_source)
        if record is None or (
            isinstance(bound_source, LoadedReviewSource) and review_source_state_blockers(plan, bound_source.expectation, bound_source.evidence, state)
        ):
            rejected.append(evidence.evidence_id)
            continue
        node = next((item for item in plan.actual_worker_nodes if item.node_id == evidence.node_id), None)
        reused_ids = {identity for _requirement, identity in plan.exact_reused_review_evidence}
        if node is None and evidence.evidence_id not in reused_ids:
            rejected.append(evidence.evidence_id)
            continue
        if node is not None and (evidence.requirement_ids, evidence.skill_digest, evidence.reference_digests) != (
            node.requirement_ids,
            node.skill_digest,
            node.reference_digests,
        ):
            rejected.append(evidence.evidence_id)
            continue
        if isinstance(expectation, ValidationEvidenceExpectation) and expectation.validation_unit not in plan.coalesced_validation_units:
            rejected.append(evidence.evidence_id)
            continue
        evidence_records.append(record)
    return evidence_records, rejected


def _recheck_doi_transport(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Accept only a unique current validator discovered through the signed journal."""
    if "sources" in document:
        msg = "DOI transport recheck requires journal discovery without explicit sources"
        raise ValueError(msg)
    current = _finalize_document_from_files(document, args, for_delivery=True)
    plan = _graph_plan(current["plan"])
    _require_running_review(current, args.journal)
    snapshot = _delivery_snapshot(current, [])
    evidence, _rejected = _delivery_evidence(current, plan)
    candidates = [item for item in evidence if isinstance(item, VerifiedValidationRecord) and item.record.evidence_id == args.evidence_id]
    if snapshot is None or len(candidates) != 1 or args.evidence_id in current.get("stale_evidence_ids", []):
        msg = "DOI transport recheck requires one current accepted validation and a full capture"
        raise ValueError(msg)
    return recheck_transport(candidates[0].to_document(), args.execution_index, snapshot, plan.review_lifecycle.run_control)


def report_delivery(document: dict[str, Any]) -> dict[str, Any]:
    """Report verified current evidence and outstanding work without certifying a proof."""
    plan = _graph_plan(document["plan"])
    state = _state(document, "source_state")
    evidence_records, rejected = _delivery_evidence(document, plan)
    blockers = [*plan.blockers, *plan.routing_completion_blockers, *_metadata_evidence_blockers(document, evidence_records)]
    records = [_record_document(record) for record in evidence_records]
    accepted = {record["node_id"]: record for record in records}
    incomplete = [node.node_id for node in plan.actual_worker_nodes if node.node_id not in accepted or accepted[node.node_id]["status"] == "blocked"]
    pending_semantic = [node.node_id for node in plan.actual_worker_nodes if node.mode != "synthesis" and node.node_id in incomplete]
    transitions = tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions"))
    history, verifications, history_blockers = _delivery_history_status(plan, accepted, _current_metadata_state(document), document=document)
    blockers.extend(history_blockers)
    historical_gates = {item["node_id"] for item in history if item["current_disposition"] == "historical-scheduling-gate"}
    validations = [
        {
            "node_id": unit.node_id,
            "requirement_ids": list(unit.requirement_ids),
            "platform": unit.platform,
            "execution": "hosted"
            if native_target(transitions, unit.node_id) is not None or not unit.execution_ids or accepted.get(unit.node_id, {}).get("native_ci")
            else "local",
            "required": unit.required,
            "status": "historical-only" if unit.node_id in historical_gates else accepted.get(unit.node_id, {}).get("status", "pending-or-unavailable"),
        }
        for unit in plan.coalesced_validation_units
    ]
    snapshots = [*plan.reuse_source_snapshots, *(transition.after for transition in transitions)]
    snapshots.extend(source_snapshot(record["source_inputs"]) for record in records if record.get("source_inputs"))
    current_snapshot = _delivery_snapshot(document, snapshots)
    validations = [_delivery_validation_coverage(item, accepted, current_snapshot) for item in validations]
    _delivery_recovery_history(plan, state, validations, accepted)
    blockers.extend(_delivery_validation_blockers(validations, evidence_records, document, current_snapshot, control=plan.review_lifecycle.run_control))
    blockers.extend(f"rejected evidence: {identity}" for identity in rejected)
    handoffs = reconcile_handoffs(document)
    blockers.extend(handoffs["blockers"])
    blockers.extend(_validation_reconciliation(plan, records)["blockers"])
    if (reason := _review_stop_reason(document)) is not None:
        blockers.append("review stopped: " + reason)
    remaining = [{"evidence_id": record["evidence_id"], "findings": record["findings"]} for record in records if record.get("findings")]
    return {
        "schema_version": 1,
        "status": "reported",
        **({"review_scope": capture_summary(asdict(current_snapshot), specialist_inspections(records))} if current_snapshot is not None else {}),
        "delivery_profile": "routine",
        "graph_proof_status": "not-certified",
        "proof_limitations": _proof_limitations(plan),
        "review_lifecycle": asdict(plan.review_lifecycle),
        "repairs_completed": plan.review_lifecycle.repairs_completed,
        "current_source_state": list(_current_metadata_state(document)),
        "incomplete_node_ids": incomplete,
        "pending_semantic_node_ids": pending_semantic,
        "validation": validations,
        "local_validation": [item for item in validations if item["execution"] == "local"],
        "hosted_ci": [item for item in validations if item["execution"] == "hosted"],
        "outstanding_hosted_ci": [item for item in validations if item["execution"] == "hosted" and item["delivered_source_status"] != "passed"],
        "remaining_findings": remaining,
        "source_history": history,
        "post_handoff_verifications": verifications,
        "blockers": blockers,
        "repository_readiness": "blocked" if blockers or pending_semantic or remaining else "verification-complete",
        "summary": {"accepted_evidence": len(records), "pending_nodes": len(incomplete), "remaining_finding_groups": len(remaining)},
    }


def finalize_proof(document: dict[str, Any]) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    """Derive and verify the final repository proof from persisted evidence sources."""
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "finalize-proof requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    _verify_validation_recoveries(plan)
    source_state = _state(document, "source_state")
    current_source_state = _state(document, "current_source_state")
    if current_source_state != _current_metadata_state(document):
        msg = "finalize-proof current recapture differs from the plan-bound source state"
        raise ValueError(msg)
    expectation = repository_review_proof_expectation(plan, source_state=source_state)
    stale_ids = set(_text_list(document, "stale_evidence_ids"))
    sources = _evidence_sources(document, plan)

    loaded: dict[str, LoadedEvidenceSource] = {}
    duplicate_evidence: set[str] = set()
    for source in sources:
        item = _plan_evidence(source, plan, require_normalized=False)
        evidence_id = item.evidence.evidence_id
        if evidence_id in loaded:
            duplicate_evidence.add(evidence_id)
        loaded[evidence_id] = item
    preblockers = list(_text_list(document, "lifecycle_blockers"))
    if (reason := _review_stop_reason(document)) is not None:
        preblockers.append("review stopped: " + reason)
    normalized_by_evidence: dict[str, dict[str, Any]] = {
        evidence_id: report for evidence_id, item in loaded.items() if (report := item.to_document()) is not None
    }
    normalized_records = list(normalized_by_evidence.values())
    successful_validation = {
        record["node_id"] for record in normalized_records if record.get("mode") == "validation" and record["status"] in {"passed", "reused"}
    }
    successful_validation.update(resolved_records(plan, {record["node_id"]: record for record in normalized_records}))
    preblockers.extend(
        f"pre-review validation has not passed: {node_id}" for node_id in plan.pre_review_validation_nodes if node_id not in successful_validation
    )
    synthesis_bundle = {"records": normalized_records, "plan_context": _synthesis_plan_context(plan, normalized_records)}
    for item in loaded.values():
        if isinstance(item, LoadedReviewSource) and item.expectation.mode == "synthesis":
            try:
                payload = _canonical_worker_payload(item.artifact_bytes, expectation=item.expectation)
                validate_synthesis(payload, item.expectation.predecessor_evidence_ids, synthesis_bundle)
            except ValueError as error:
                preblockers.append(f"synthesis reconciliation failed for {item.evidence.evidence_id}: {error}")
    preblockers.extend(_metadata_evidence_blockers(document, [record for item in loaded.values() if (record := _loaded_record(item)) is not None]))
    if duplicate_evidence:
        preblockers.append("duplicate evidence sources: " + ", ".join(sorted(duplicate_evidence)))

    node_candidates: dict[str, list[str]] = {}
    eligible_ids: set[str] = set()
    planned_by_id = {node.node_id: node for node in plan.actual_worker_nodes}
    exact_reuse_ids = {evidence_id for _requirement_id, evidence_id in expectation.exact_reused_review_evidence}
    for evidence_id, item in loaded.items():
        if evidence_id in stale_ids:
            continue
        record_expectation, evidence = item.expectation, item.evidence
        if isinstance(item, LoadedReviewSource):
            assessment = assess_review_evidence(item.expectation, item.evidence)
        else:
            assessment = assess_validation_evidence(item.expectation, item.evidence)
        # Proof completeness records a verified failed execution without calling it a pass.
        if assessment.satisfies_requirements or (isinstance(item, VerifiedValidationRecord) and assessment.feasible and evidence.status == "failed"):
            eligible_ids.add(evidence_id)
            planned_node = planned_by_id.get(evidence.node_id)
            if planned_node is None and evidence_id not in exact_reuse_ids:
                preblockers.append(f"current proof-eligible evidence maps to an unplanned node: {evidence_id} -> {evidence.node_id}")
                continue
            if planned_node is not None and record_expectation.requirement_ids != planned_node.requirement_ids:
                preblockers.append(f"evidence requirement IDs do not match planned node {evidence.node_id}: {evidence_id}")
                continue
            if isinstance(record_expectation, ReviewEvidenceExpectation) and planned_node is not None:
                expected_reason = "; ".join(planned_node.selection_reasons) or f"planner selected {planned_node.skill_id}"
                if record_expectation.selection_reason != expected_reason:
                    preblockers.append(f"evidence selection reason does not match planned node {evidence.node_id}: {evidence_id}")
                    continue
            node_candidates.setdefault(evidence.node_id, []).append(evidence_id)

    node_evidence: dict[str, str] = {}
    for node in plan.actual_worker_nodes:
        candidates = node_candidates.get(node.node_id, [])
        if len(candidates) == 1:
            node_evidence[node.node_id] = candidates[0]
        elif len(candidates) > 1:
            preblockers.append(f"multiple current proof-eligible evidence records map to node {node.node_id}: " + ", ".join(sorted(candidates)))

    reused_mapping = dict(expectation.exact_reused_review_evidence)
    missing_reuse = tuple(sorted(evidence_id for evidence_id in reused_mapping.values() if evidence_id not in eligible_ids))
    if missing_reuse:
        preblockers.append("exact routed reuse lacks current satisfying evidence: " + ", ".join(missing_reuse))

    review_requirement_evidence = tuple(
        sorted(
            (
                *((requirement_id, node_evidence[node_id]) for requirement_id, node_id in expectation.review_requirement_nodes if node_id in node_evidence),
                *expectation.exact_reused_review_evidence,
            )
        )
    )
    validation_requirement_evidence = tuple(
        sorted((requirement_id, node_evidence[node_id]) for requirement_id, node_id in expectation.validation_requirement_nodes if node_id in node_evidence)
    )
    planned_node_evidence = tuple((node.node_id, node_evidence[node.node_id]) for node in plan.actual_worker_nodes if node.node_id in node_evidence)
    review_node_ids = {node.node_id for node in plan.actual_worker_nodes if node.mode != "validation"}
    validation_node_ids = {node.node_id for node in plan.actual_worker_nodes if node.mode == "validation"}
    accepted_review_ids = tuple(
        sorted(
            {
                *(evidence_id for node_id, evidence_id in planned_node_evidence if node_id in review_node_ids),
                *(evidence_id for _requirement_id, evidence_id in expectation.exact_reused_review_evidence if evidence_id in eligible_ids),
            }
        )
    )
    accepted_validation_ids = tuple(sorted(evidence_id for node_id, evidence_id in planned_node_evidence if node_id in validation_node_ids))
    accepted_ids = set(accepted_review_ids) | set(accepted_validation_ids)
    handoff_reconciliation, unresolved_handoff_ids, handoff_blockers = _reconciled_handoffs(plan, normalized_by_evidence, accepted_review_ids)
    resolved_handoff_ids = tuple(sorted(str(record["handoff_id"]) for record in handoff_reconciliation if record["resolution"] == "resolved-by-current-plan"))
    routing_discoveries = tuple(
        sorted(
            (
                discovery
                for evidence_id in accepted_review_ids
                if isinstance(item := loaded[evidence_id], LoadedReviewSource)
                for discovery in item.evidence.routing_discoveries
            ),
            key=lambda discovery: discovery.handoff_id,
        )
    )
    preblockers.extend(handoff_blockers)
    validation_reconciliation = _validation_reconciliation(
        plan, [normalized_by_evidence[evidence_id] for evidence_id in accepted_review_ids if evidence_id in normalized_by_evidence]
    )
    preblockers.extend(validation_reconciliation["blockers"])
    for evidence_id in accepted_review_ids:
        evidence = loaded[evidence_id].evidence
        if isinstance(evidence, ReviewEvidence) and evidence.validation_requirement_ids and evidence_id not in normalized_by_evidence:
            preblockers.append(f"validation requirements lack compiler-bound normalized context: {evidence_id}")

    verifier_id = _required_text(document, "verifier_id", "review-graph-runtime")
    manifest_id = _required_text(document, "manifest_id", f"manifest:{expectation.plan_digest.removeprefix('sha256:')[:16]}")
    manifest = create_artifact_manifest(
        manifest_id=manifest_id,
        verifier_id=verifier_id,
        artifacts=tuple(
            (evidence_id, loaded[evidence_id].evidence.raw_result_artifact_id, loaded[evidence_id].artifact_bytes) for evidence_id in sorted(accepted_ids)
        ),
    )
    final_synthesis_evidence_id = node_evidence.get(expectation.final_synthesis_identity[0], "missing:repository-synthesis")
    proof = RepositoryReviewProof(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        proof_id=_required_text(document, "proof_id", f"proof:{expectation.plan_digest.removeprefix('sha256:')[:16]}"),
        plan_digest=expectation.plan_digest,
        source_state=source_state,
        planned_node_evidence=planned_node_evidence,
        required_review_requirement_ids=expectation.required_review_requirement_ids,
        review_requirement_evidence=review_requirement_evidence,
        exact_reused_review_evidence=expectation.exact_reused_review_evidence,
        accepted_review_evidence_ids=accepted_review_ids,
        required_validation_requirement_ids=expectation.required_validation_requirement_ids,
        validation_requirement_evidence=validation_requirement_evidence,
        accepted_validation_evidence_ids=accepted_validation_ids,
        stale_evidence_ids=tuple(sorted(stale_ids)),
        unresolved_handoff_ids=unresolved_handoff_ids,
        final_synthesis_evidence_id=final_synthesis_evidence_id,
        artifact_manifest_id=manifest.manifest_id,
        artifact_manifest_digest=manifest.manifest_digest,
        verifier_id=verifier_id,
        resolved_handoff_ids=resolved_handoff_ids,
        routing_discoveries=routing_discoveries,
    )
    review_records = tuple(
        (item.expectation, item.evidence) for evidence_id in accepted_review_ids if isinstance(item := loaded[evidence_id], LoadedReviewSource)
    )
    validation_records = tuple(
        (item.expectation, item.evidence) for evidence_id in accepted_validation_ids if isinstance(item := loaded[evidence_id], VerifiedValidationRecord)
    )
    verifier = TrustedArtifactVerifier(
        verifier_id=verifier_id,
        digest_algorithm="sha256",
        artifacts=tuple(
            ArtifactPayload(artifact_id=loaded[evidence_id].evidence.raw_result_artifact_id, content=loaded[evidence_id].artifact_bytes)
            for evidence_id in sorted(accepted_ids)
        ),
    )
    assessment = assess_evidence_bundle(
        expectation, proof, review_records=review_records, validation_records=validation_records, artifact_manifest=manifest, trusted_verifier=verifier
    )
    blockers = (*preblockers, *assessment.blockers)
    validation_statuses = tuple(
        item.evidence.status for item in loaded.values() if isinstance(item, VerifiedValidationRecord) and item.evidence.node_id in validation_node_ids
    )
    if "failed" in validation_statuses:
        repository_validation_status = "failed"
    elif "blocked" in validation_statuses or "not-applicable" in validation_statuses:
        repository_validation_status = "blocked"
    elif len(accepted_validation_ids) != len(validation_node_ids) or validation_reconciliation["blockers"]:
        repository_validation_status = "incomplete"
    else:
        repository_validation_status = "passed"
    graph_proof_status = "complete" if not blockers else "incomplete"
    accepted_independent_list: list[str] = []
    for evidence_id in accepted_review_ids:
        evidence = loaded[evidence_id].evidence
        if isinstance(evidence, ReviewEvidence) and evidence.mode == "independent-review":
            accepted_independent_list.append(evidence_id)
    accepted_independent = tuple(accepted_independent_list)
    final_record = normalized_by_evidence.get(final_synthesis_evidence_id)
    accepted = {record["node_id"]: record for evidence_id, record in normalized_by_evidence.items() if evidence_id in accepted_ids}
    history, _, history_blockers = _delivery_history_status(plan, accepted, current_source_state, document=document)
    readiness_blockers = [*blockers, *history_blockers]
    return {
        "artifact_manifest": asdict(manifest),
        **({"source_history": history} if any("finding_dispositions" in item for item in history) else {}),
        "blockers": list(blockers),
        "graph_proof_status": graph_proof_status,
        "proof_limitations": _proof_limitations(plan),
        "validation_recoveries": list(plan.validation_recoveries),
        "audit_replacements": list(plan.audit_replacements),
        "audit_continuations": list(plan.audit_continuations),
        "review_scope_exclusions": list(plan.review_scope_exclusions),
        "handoff_reconciliation": handoff_reconciliation,
        "independent_review_metrics": {
            "accepted_evidence_count": len(accepted_independent),
            "semantic_agreement": "not-inferred-from-structural-acceptance",
            "specialist_recall": "requires-independent-adjudication",
            "structurally_accepted_evidence_ids": list(accepted_independent),
        },
        "proof": asdict(proof),
        "repository_validation_status": repository_validation_status,
        "repository_readiness": final_record.get("readiness_verdict", "blocked") if final_record is not None and not readiness_blockers else "blocked",
        "readiness_blockers": readiness_blockers,
        "software_doi_resolutions": [item for item in final_record.get("validation_reconciliation", []) if "software_doi_resolution" in item]
        if final_record is not None and not blockers
        else [],
        "scholarly_doi_resolutions": [item for item in final_record.get("validation_reconciliation", []) if "scholarly_doi_resolution" in item]
        if final_record is not None and not blockers
        else [],
        "reviewed_source_state": list(source_state),
        "current_source_state": list(current_source_state),
        "external_metadata_transitions": document.get("external_metadata_transitions", []),
        "validation_reconciliation": validation_reconciliation,
        "schema_version": 1,
        "status": graph_proof_status,
        "summary": {
            "accepted_review_evidence": len(accepted_review_ids),
            "accepted_validation_evidence": len(accepted_validation_ids),
            "planned_nodes": len(plan.actual_worker_nodes),
            "unresolved_handoffs": len(unresolved_handoff_ids),
        },
    }


def _runtime_subparser(subparsers: Any, operation: str, help_text: str, *, contract_text: str | None = None) -> argparse.ArgumentParser:
    """Register an operation's common input and output options and link its schema and example in CLI help."""
    schema_reference = f"{_RUNTIME_OPERATION_INPUT_SCHEMA}#/$defs/{operation}"
    example_reference = f"{_RUNTIME_OPERATION_EXAMPLES}#/{operation}"
    epilog = f"Input schema: {schema_reference}\nValid example: {example_reference}"
    if contract_text is not None:
        epilog += "\n\n" + contract_text
    parser = subparsers.add_parser(operation, description=help_text, epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter, help=help_text)
    if not isinstance(parser, argparse.ArgumentParser):
        msg = f"runtime parser factory returned an invalid parser for {operation}"
        raise TypeError(msg)
    parser.add_argument("--full-output", action="store_true", help="print the complete result instead of a compact artifact receipt")
    return parser


def _argument_parser() -> argparse.ArgumentParser:  # noqa: PLR0915
    """Build the runtime CLI and add the file, lifecycle, scheduling, and publication options for each operation."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    control_parser = _runtime_subparser(subparsers, "review-control", "check repair budget, extend it explicitly, authorize a comprehensive restart, or stop")
    for flag in ("input", "output", "journal", "dispatches", "current-capture"):
        control_parser.add_argument("--" + flag, type=Path, required=True)
    resume_parser = _runtime_subparser(subparsers, "resume-after-external-metadata", "resume after verified external staging without changing Git")
    resume_parser.add_argument("--input", type=Path, required=True)
    resume_parser.add_argument("--output", type=Path, required=True)
    commit_parser = _runtime_subparser(subparsers, "resume-after-authorized-commit", "reconcile reviewed bytes with an authorized commit and exact-commit CI")
    commit_parser.add_argument("--input", type=Path, required=True)
    commit_parser.add_argument("--output", type=Path, required=True)
    compile_parser = _runtime_subparser(subparsers, "compile-review", "compile a compact review payload")
    compile_parser.add_argument("--input", type=Path, required=True)
    compile_parser.add_argument("--artifact", type=Path, required=True)
    compile_parser.add_argument("--metadata", type=Path, required=True)
    independent_parser = _runtime_subparser(subparsers, "compile-independent-review", "compile a structured independent review")
    independent_parser.add_argument("--input", type=Path, required=True)
    independent_parser.add_argument("--artifact", type=Path, required=True)
    independent_parser.add_argument("--metadata", type=Path, required=True)
    validation_parser = _runtime_subparser(
        subparsers,
        "compile-validation",
        "compile a compact validation payload",
        contract_text="For input-selection, plan a log per command before execution and use compile-node with both sealed workspace observations.",
    )
    validation_parser.add_argument("--input", type=Path, required=True)
    validation_parser.add_argument("--artifact", type=Path, required=True)
    validation_parser.add_argument("--metadata", type=Path, required=True)
    node_parser = _runtime_subparser(subparsers, "compile-node", "compile and journal one materialized node by node ID")
    node_parser.add_argument("--input", type=Path, required=True)
    node_parser.add_argument("--dispatches", type=Path, required=True)
    node_parser.add_argument("--node-id", required=True)
    node_parser.add_argument("--payload", type=Path, help="deprecated; when supplied, must equal the materialized worker payload path")
    node_parser.add_argument("--before-capture", type=Path, required=True)
    node_parser.add_argument("--after-capture", type=Path, required=True)
    node_parser.add_argument("--workspace-before", type=Path)
    node_parser.add_argument("--workspace-after", type=Path)
    node_parser.add_argument("--journal", type=Path, required=True, help=_INITIAL_JOURNAL_HELP)
    node_parser.add_argument("--status", choices=sorted(_REVIEW_STATUSES), help="review only, must match the published status")
    node_parser.add_argument("--limitation", action="append", help="review only, repeat to match the entire published limitations list")
    node_parser.add_argument(
        "--output", type=Path, required=True, help="operation-result JSON path; must be distinct from the compiled artifact and metadata paths"
    )
    persist_parser = _runtime_subparser(subparsers, "persist-worker-payload", "validate and atomically publish one materialized worker payload")
    persist_parser.add_argument("--input", type=Path, required=True)
    persist_parser.add_argument("--payload-stdin", action="store_true", required=True, help="read payload bytes from standard input")
    persist_parser.add_argument(
        "--approval-identity", help="bind an explicitly approved retry to the exact validated payload bytes, input mode, and materialized target"
    )
    review_write_parser = _runtime_subparser(
        subparsers, "review-worker-payload-write", "validate standard-input worker payload bytes and emit their artifact-write review without publishing"
    )
    review_write_parser.add_argument("--input", type=Path, required=True)
    publish_parser = _runtime_subparser(subparsers, "publish-worker-payload", "review and publish identical standard-input bytes in one invocation")
    publish_parser.add_argument("--input", type=Path, required=True)
    publish_parser.add_argument("--approval-identity")
    synthesis_parser = _runtime_subparser(subparsers, "synthesis-bundle", "build a compact synthesis bundle")
    synthesis_parser.add_argument("--input", type=Path, required=True)
    synthesis_parser.add_argument("--output", type=Path, required=True)
    routing_parser = _runtime_subparser(subparsers, "routing-projection", "project the complete consulted routing catalog")
    routing_parser.add_argument("--input", type=Path, required=True)
    routing_parser.add_argument("--output", type=Path, required=True)
    routing_parser.add_argument("--catalog", type=Path, default=DEFAULT_ROUTING_CATALOG)
    routing_parser.add_argument("--skill-root", type=Path, action="append")
    dispatch_parser = _runtime_subparser(subparsers, "materialize-dispatches", "derive exact dispatch bases from a graph plan")
    dispatch_parser.add_argument("--input", type=Path, required=True)
    dispatch_parser.add_argument("--output", type=Path, required=True, help="operation-result JSON path; must be outside the artifact store")
    timing_parser = _runtime_subparser(subparsers, "prepare-validation-timing", "bind an explicit execution-tool shell policy before validator creation")
    timing_parser.add_argument("--input", type=Path, required=True, help="materialized validator worker-payload contract")
    timing_parser.add_argument("--shell-policy", type=Path, help="operator-approved literal shell_argv JSON")
    preflight_parser = _runtime_subparser(subparsers, "preflight-validation", "inspect command policy, caches and validation obligations before fanout")
    preflight_parser.add_argument("--input", type=Path, required=True)
    preflight_parser.add_argument("--output", type=Path, required=True)
    snapshot_parser = _runtime_subparser(subparsers, "snapshot-workspace", "capture runtime-owned validation workspace evidence")
    snapshot_parser.add_argument("--input", type=Path, required=True)
    snapshot_parser.add_argument("--dispatches", type=Path)
    snapshot_parser.add_argument("--node-id")
    snapshot_parser.add_argument("--current-capture", type=Path, required=True)
    snapshot_parser.add_argument("--output", type=Path, required=True)
    mutation_parser = _runtime_subparser(subparsers, "advance-after-mutation", "recapture and replan one serialized repair epoch")
    mutation_parser.add_argument("--input", type=Path, required=True)
    mutation_parser.add_argument("--output", type=Path, required=True)
    verification_parser = _runtime_subparser(subparsers, "verify-post-handoff", "verify a requested post-handoff fix on its observed content and staging")
    verification_parser.add_argument("--input", type=Path, required=True)
    verification_parser.add_argument(
        "--output", type=Path, required=True, help="operation-result JSON path outside the reviewed checkout and run control store"
    )
    external_source_parser = _runtime_subparser(subparsers, "resume-after-external-source", "reconcile attributed source edits without spending agent repairs")
    external_source_parser.add_argument("--input", type=Path, required=True)
    external_source_parser.add_argument("--output", type=Path, required=True)
    handoff_parser = _runtime_subparser(subparsers, "reconcile-handoffs", "resolve covered handoffs and return new routing triggers")
    handoff_parser.add_argument("--input", type=Path, required=True)
    handoff_parser.add_argument("--output", type=Path, required=True)
    validation_parser = _runtime_subparser(subparsers, "reconcile-validation-requirements", "inspect or expand late validation without changing source state")
    validation_parser.add_argument("--input", type=Path, required=True)
    validation_parser.add_argument("--journal", type=Path, required=True)
    validation_parser.add_argument("--dispatches", type=Path, required=True)
    validation_parser.add_argument("--current-capture", type=Path, required=True)
    validation_parser.add_argument("--output", type=Path, required=True)
    for operation, description in (
        ("replace-invalidated-audit", "replace an accepted audit invalidated for applying the wrong semantic checklist"),
        ("continue-partial-audit", "preserve completed inspection and review remaining applicable paths on unchanged source"),
        ("recover-validation-launch", "retry one proven unstarted validator after an executor remedy"),
        ("recover-validation-execution", "retry one failed aggregate after a proven executor restriction or authorized tool probe timeout"),
    ):
        recovery_parser = _runtime_subparser(subparsers, operation, description)
        recovery_parser.add_argument("--input", type=Path, required=True)
        recovery_parser.add_argument("--journal", type=Path, required=True)
        recovery_parser.add_argument("--dispatches", type=Path, required=True)
        recovery_parser.add_argument("--current-capture", type=Path, required=True)
        recovery_parser.add_argument("--output", type=Path, required=True)
    fallback_parser = _runtime_subparser(subparsers, "fallback-to-coordinator", "transition one unstarted adaptive node without rebinding accepted evidence")
    fallback_parser.add_argument("--input", type=Path, required=True)
    fallback_parser.add_argument("--journal", type=Path, required=True)
    fallback_parser.add_argument("--dispatches", type=Path, required=True)
    fallback_parser.add_argument("--current-capture", type=Path, required=True)
    fallback_parser.add_argument("--output", type=Path, required=True)
    schedule_parser = _runtime_subparser(subparsers, "schedule-ready", "reserve an adaptive coordinator audit lane alongside available workers")
    schedule_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="initial bootstrap bundle or schedule_input_path after a repair or scheduling round. A bare lifecycle requires --artifact-store.",
    )
    schedule_parser.add_argument("--journal", type=Path, required=True)
    schedule_parser.add_argument("--dispatches", type=Path, required=True)
    schedule_parser.add_argument("--current-capture", type=Path, required=True)
    schedule_parser.add_argument("--output", type=Path, required=True)
    schedule_parser.add_argument("--worker-capacity", type=Path, help="fresh aggregate capacity JSON; required when scheduling a bootstrap bundle")
    schedule_parser.add_argument("--worker-requirements", type=Path, help="per-node worker/model requirements JSON array, retained in scheduling lineage")
    schedule_parser.add_argument("--artifact-store", type=Path, help="explicit scheduling artifact store override")
    journal_parser = _runtime_subparser(
        subparsers,
        "journal-append",
        "append one verified graph lifecycle event",
        contract_text=(
            "Status field contract:\n"
            "  in-flight       artifact/metadata/kind/reason forbidden\n"
            "  accepted        artifact and metadata required; kind optional; reason forbidden\n"
            "  blocked         artifact and metadata optional as a pair; kind optional with evidence; reason required\n"
            "  invalidated     artifact/metadata/kind forbidden; reason required\n"
            "  awaiting-replan artifact/metadata/kind forbidden; reason required"
        ),
    )
    journal_parser.add_argument("--input", type=Path, required=True)
    journal_parser.add_argument("--journal", type=Path, required=True, help=_INITIAL_JOURNAL_HELP)
    journal_parser.add_argument("--node-id", required=True)
    journal_parser.add_argument("--status", choices=sorted(_JOURNAL_STATUSES), required=True, help="lifecycle status; see the status field contract below")
    journal_parser.add_argument("--artifact", type=Path, help="compiled evidence artifact; paired with --metadata")
    journal_parser.add_argument("--metadata", type=Path, help="compiled evidence metadata; paired with --artifact")
    journal_parser.add_argument("--kind", choices=("review", "validation"), help="optional evidence kind; requires artifact and metadata")
    journal_parser.add_argument("--reason", help="required for blocked, invalidated, and awaiting-replan; forbidden otherwise")
    ready_parser = _runtime_subparser(subparsers, "next-ready", "compute dependency-ready graph nodes")
    ready_parser.add_argument("--dispatches", type=Path, required=True)
    ready_parser.add_argument("--current-capture", type=Path, required=True)
    ready_parser.add_argument("--input", type=Path, required=True)
    ready_parser.add_argument("--journal", type=Path, required=True, help=_INITIAL_JOURNAL_HELP)
    ready_parser.add_argument("--compact", action="store_true", help="return node IDs and immutable worker-input references without embedded dispatches")
    ready_output = ready_parser.add_mutually_exclusive_group(required=True)
    ready_output.add_argument("--output", type=Path)
    ready_output.add_argument(
        "--output-dir", type=Path, help="runtime-managed immutable next-ready generations; receipt reports output.path, output.digest and output_generation"
    )
    final_parser = _runtime_subparser(subparsers, "finalize-proof", "derive and verify the repository proof")
    final_parser.add_argument("--current-capture", type=Path, required=True)
    final_parser.add_argument("--dispatches", type=Path)
    final_parser.add_argument("--input", type=Path, required=True)
    final_parser.add_argument("--journal", type=Path, help=_INITIAL_JOURNAL_HELP)
    final_parser.add_argument("--output", type=Path, required=True)
    delivery_parser = _runtime_subparser(subparsers, "report-delivery", "report fixes, verified evidence and pending CI without formal certification")
    for parser_with_history in (final_parser, delivery_parser):
        parser_with_history.add_argument("--finding-reconciliations", type=Path, help="coordinator dispositions for findings after fresh review")
    delivery_parser.add_argument("--scholarly-doi-resolutions", type=Path, help="reviewer evidence for failed DOI checks on the current captured source")
    transport = _runtime_subparser(subparsers, "recheck-doi-transport", "retry only failed DOI transport observations once against the original source")
    transport.add_argument("--evidence-id", required=True)
    transport.add_argument("--execution-index", type=int, required=True)
    for flag in ("input", "output", "dispatches", "journal", "current-capture"):
        delivery_parser.add_argument("--" + flag, type=Path, required=True)
        transport.add_argument("--" + flag, type=Path, required=True)
    return parser


def _journal_request_from_args(args: argparse.Namespace) -> JournalEventRequest:
    """Build the journal request and require artifact and metadata paths to be supplied together."""
    if (args.artifact is None) != (args.metadata is None):
        msg = "journal evidence requires both --artifact and --metadata"
        raise ValueError(msg)
    source = None
    if args.artifact is not None and args.metadata is not None:
        source = {"artifact_path": str(args.artifact), "metadata_path": str(args.metadata)}
        if args.kind is not None:
            source["kind"] = args.kind
    elif args.kind is not None:
        msg = "--kind requires --artifact and --metadata"
        raise ValueError(msg)
    has_evidence = source is not None
    if args.status == "accepted" and not has_evidence:
        msg = "accepted journal event requires --artifact and --metadata"
        raise ValueError(msg)
    if args.status in {"in-flight", "invalidated", "awaiting-replan"} and has_evidence:
        msg = f"{args.status} journal event forbids --artifact, --metadata, and --kind"
        raise ValueError(msg)
    if args.status in {"blocked", "invalidated", "awaiting-replan"} and args.reason is None:
        msg = f"{args.status} journal event requires --reason"
        raise ValueError(msg)
    if args.status in {"in-flight", "accepted"} and args.reason is not None:
        msg = f"{args.status} journal event forbids --reason"
        raise ValueError(msg)
    return JournalEventRequest(args.node_id, args.status, source=source, reason=args.reason)


def _next_ready_from_files(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Restore the plan and journal and report the next eligible dispatches with their execution paths."""
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "next-ready requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(document, "source_state")
    document = _with_current_capture({**document, "journal_path": str(args.journal)}, args.current_capture)
    with exclusive_regular_lock(journal_lock_path(args.journal)):
        journal_events, _state_view, _head_digest = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    result = next_ready_nodes(document, journal_events=journal_events, dispatch_set=read_json_object(args.dispatches))
    if not getattr(args, "compact", False):
        return result
    compact = dict(result)
    compact["compact"] = True
    compact["ready_dispatches"] = [
        {
            "dispatch": {
                key: entry["dispatch"][key]
                for key in (
                    "skill_id",
                    "skill_path",
                    "mode",
                    "selection_reason",
                    "execution_location",
                    "executor_requirements",
                    "timing_prerequisite",
                    "validation_observations",
                )
                if key in entry["dispatch"]
            },
            "node_id": entry["node_id"],
            "result_contract": entry["result_contract"],
            "worker_input_path": entry["worker_input_path"],
            "worker_execution_path": entry["worker_execution_path"],
        }
        for entry in result["ready_dispatches"]
    ]
    return compact


def _with_current_capture(document: dict[str, Any], capture_path: Path, *, for_delivery: bool = False) -> dict[str, Any]:
    """Return a copy of the input with the current capture's three source fingerprints."""
    capture = read_json_object(capture_path)
    output = dict(document)
    output["current_source_state"] = list(_capture_fingerprints(capture))
    if "repository_state_format" in capture and tuple(output["current_source_state"]) != _current_metadata_state(document):
        verify_live_source(capture)
    if for_delivery and "repository_state_format" in capture:
        output["delivery_capture"] = capture
    return output


def _finalize_document_from_files(document: dict[str, Any], args: argparse.Namespace, *, for_delivery: bool = False) -> dict[str, Any]:
    """Bind finalization to the current capture and any supplied journal and dispatch evidence."""
    output = _with_current_capture(document, args.current_capture, for_delivery=for_delivery)
    if (decisions := getattr(args, "finding_reconciliations", None)) is not None:
        output["finding_reconciliations"] = read_json_object(decisions)
    if args.journal is not None:
        output["journal_path"] = str(args.journal)
    if (args.dispatches is None) != (args.journal is None):
        msg = "finalize-proof source discovery requires both --dispatches and --journal"
        raise ValueError(msg)
    if args.dispatches is None or "sources" in output:
        return output
    raw_plan = output.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "finalize-proof requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(output, "source_state")
    with exclusive_regular_lock(journal_lock_path(args.journal)):
        events, lifecycle, _head = read_execution_journal(args.journal, plan=plan, source_state=source_state)
    entries = _dispatches_by_node(read_json_object(args.dispatches), plan=plan, source_state=source_state)
    sources = _accepted_journal_sources(plan, source_state, events, entries, include_blocked=True).sources
    output["sources"] = list(sources.values())
    latest = {str(event["node_id"]): event for event in events}
    output["lifecycle_blockers"] = [
        f"{status} node {node_id}: {latest[node_id].get('reason') or 'execution has not completed'}"
        for node_id, status in lifecycle.items()
        if status in {"blocked", "in-flight", "awaiting-replan", "invalidated"}
    ]
    return output


def _capture_fingerprints(capture: dict[str, Any]) -> tuple[str, str, str]:
    """Read the scope, worktree, and repository identities in protocol order."""
    return (
        _required_text(capture, "scope_fingerprint"),
        _required_text(capture, "captured_worktree_fingerprint"),
        _required_text(capture, "repository_state_fingerprint"),
    )


def _capture_source_state(path: Path) -> tuple[str, str, str]:
    """Read the canonical fingerprint triple from a capture file."""
    return _capture_fingerprints(read_json_object(path))


def _lifecycle_dispatch(document: dict[str, Any], dispatches_path: Path, node_id: str) -> tuple[GraphPlan, dict[str, Any], list[str]]:
    """Restore the plan, select the requested dispatch, and identify artifacts excluded from that worker's view."""
    raw_plan = document.get("plan")
    if not isinstance(raw_plan, dict):
        msg = "lifecycle operation requires a plan object"
        raise TypeError(msg)
    plan = _graph_plan(raw_plan)
    source_state = _state(document, "source_state")
    entries = _dispatches_by_node(read_json_object(dispatches_path), plan=plan, source_state=source_state)
    try:
        entry = entries[node_id]
    except KeyError:
        msg = f"dispatch set has no planned node {node_id}"
        raise ValueError(msg) from None
    # Current peer locations constrain acceptance without amending the immutable
    # dispatch used to bind this worker's publication and protocol reads.
    return plan, json.loads(canonical_json(entry)), forbidden_artifacts(node_id, entries)


def _stale_staged_validation() -> EvaluationBoundaryError:
    """A changed index changes the validation target of a staged-only review."""
    msg = "index changed for staged-only validation. Preserve the execution, recapture the staged scope and replan. Metadata recovery is unavailable"
    return EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)


def _validation_staging(dispatch: dict[str, Any], before: dict[str, Any], after: dict[str, Any]) -> ExternalMetadataTransition | None:
    """Prove a worktree validation began at its dispatch and crossed only index or branch metadata."""
    origin, observed = source_snapshot(before), source_snapshot(after)
    if origin.capture_mode == "staged":
        raise _stale_staged_validation()
    if origin.source_state != _current_metadata_state(dispatch):
        msg = "validation recovery requires the dispatched worktree and initial capture"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    if origin == observed:
        return None
    staging = ExternalMetadataTransition(origin, observed)
    try:
        staging.verify()
    except ValueError as error:
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, str(error)) from error
    return staging


def _validation_captures(dispatch: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Require both complete observations and verify any framework receipts."""
    observations = dispatch["validation_observations"]
    return {phase: _read_source_observation(dispatch, phase, Path(observations[phase]["capture_path"])) for phase in ("before", "after")}


def _workspace_dispatch(document: dict[str, Any], args: argparse.Namespace) -> tuple[dict[str, Any], tuple[str, str, str]]:
    """Resolve the worker contract or coordinator view without accepting node overrides."""
    if "compiler_preflight" in document:
        dispatch = _publication_dispatch(document)
        if dispatch.get("mode") != "validation" or args.dispatches is not None or args.node_id is not None:
            msg = "contract workspace snapshots require a bound validator identity without caller node overrides"
            raise ValueError(msg)
        expected = _current_metadata_state(dispatch)
    else:
        if args.dispatches is None or args.node_id is None:
            msg = "lifecycle workspace snapshots require --dispatches and --node-id"
            raise ValueError(msg)
        _plan, entry, _current_artifacts = _lifecycle_dispatch(document, args.dispatches, args.node_id)
        dispatch = entry.get("dispatch")
        expected = _current_metadata_state(document)
    if not isinstance(dispatch, dict) or dispatch.get("mode") != "validation":
        msg = f"workspace snapshots apply only to validation nodes: {args.node_id}"
        raise ValueError(msg)
    return dispatch, expected


def _verify_changed_validation_capture(dispatch: dict[str, Any], capture: dict[str, Any]) -> None:
    """Check both dispatched observations before archiving logs for a changed target."""
    captures = _validation_captures(dispatch)
    if captures["after"] != capture:
        msg = "validation capture changed during workspace observation"
        raise EvaluationBoundaryError(RejectionKind.STALE_CAPTURE, msg)
    before = captures["before"]
    if before["capture_mode"] == capture["capture_mode"] == "staged" and _capture_fingerprints(before) == _current_metadata_state(dispatch):
        # Preserve evidence only. Staged scope changes always require recapture and replanning.
        return
    _validation_staging(dispatch, before, capture)


def _snapshot_workspace_from_files(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Capture the validator's workspace under its bound dispatch and record the observed source state."""
    dispatch, expected = _workspace_dispatch(document, args)
    capture = read_json_object(args.current_capture)
    observed = _capture_fingerprints(capture)
    after = dispatch.get("validation_observations", {}).get("after", {})
    # Both the worker contract and the lifecycle form have verified the dispatch.
    bound_after = str(args.current_capture.absolute()) == after.get("capture_path") and str(args.output.absolute()) == after.get("workspace_path")
    extra: dict[str, Any] = {"capture_digest": digest_json(capture)}
    if observed != expected:
        if not bound_after:
            msg = "workspace snapshot capture differs from the plan-bound source state"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        _verify_changed_validation_capture(dispatch, capture)
    snapshot = capture_workspace_snapshot(dispatch)
    if not bound_after:
        _verify_retry_start(dispatch, snapshot["records"])
    if bound_after:
        extra["validation_log_archives"] = _snapshot_validation_logs(dispatch, snapshot, args.output.absolute())
        if observed != expected or (
            "index_fingerprint" in capture and live_index_fingerprint(Path(dispatch["repository_root"])) != capture["index_fingerprint"]
        ):
            extra["next_action"] = (
                EvaluationRejection(RejectionKind.STALE_CAPTURE).as_dict()["recovery"]
                if capture.get("capture_mode") == "staged"
                else asdict(ReconcileValidationAction())
            )
    return {**snapshot, "observed_source_state": list(observed), **extra}


def _workspace_seal(path: Path) -> Path:
    """Keep the workspace byte digest separate from the worker's snapshot and capture receipt."""
    return path.with_name(path.name + ".sha256")


def _publish_workspace_observation(path: Path, raw: bytes) -> None:
    """Serialize writers across both links so only an interrupted publication can change its seal."""
    seal = _workspace_seal(path)
    digest = (digest_bytes(raw) + "\n").encode()
    with exclusive_regular_lock(path.with_name(f".{path.name}.workspace.lock")):
        _preflight_compile_destination(path, raw)
        if not path.exists(follow_symlinks=False) and seal.exists(follow_symlinks=False):
            previous = _read_regular_file_no_follow(seal)
            if previous != digest and re.fullmatch(rb"sha256:[0-9a-f]{64}\n", previous):
                seal.unlink()
        _write_bytes_atomically_once(seal, digest, mode=0o444)
        _write_bytes_atomically_once(path, raw, mode=0o644)


def _verify_workspace_capture(workspace: dict[str, Any], capture: dict[str, Any], phase: str) -> None:
    """Bind a custom capture to the bytes observed by its workspace command."""
    if workspace.get("capture_digest") != digest_json(capture):
        msg = f"custom validation {phase} capture differs from its workspace observation"
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)


def _read_workspace_observation(path: Path, *, require_seal: bool = False) -> dict[str, Any]:
    """Read and verify the same bytes before using any artifact identity from a saved observation."""
    return _parse_workspace_observation(path, _read_regular_file_no_follow(path), require_seal=require_seal)


def _parse_workspace_observation(path: Path, raw: bytes, *, require_seal: bool) -> dict[str, Any]:
    """Verify the bytes retained for both ordinary compilation and failure recovery."""
    snapshot = parse_json_object(raw)
    seal = _workspace_seal(path)
    sealed = require_seal or "capture_digest" in snapshot or "validation_log_archives" in snapshot or seal.exists(follow_symlinks=False)
    if sealed and _read_regular_file_no_follow(seal) != (digest_bytes(raw) + "\n").encode():
        msg = f"workspace snapshot differs from its original observation: {path}"
        raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
    if "next_action" in snapshot and canonical_json(snapshot["next_action"]) not in {
        canonical_json(asdict(ReconcileValidationAction())),
        canonical_json(EvaluationRejection(RejectionKind.STALE_CAPTURE).as_dict()["recovery"]),
    }:
        msg = f"invalid workspace recovery action: {path}"
        raise EvaluationBoundaryError(RejectionKind.MALFORMED_INPUT, msg)
    return snapshot


def _validation_after_records(snapshot: dict[str, Any], path: Path, dispatch: dict[str, Any]) -> list[dict[str, Any]]:
    """A late staging signal can become obsolete if the operator restores the original index."""
    state = _state(dispatch, "source_state")
    after = _state(dispatch, "after_state")
    if (
        snapshot.get("next_action") == asdict(ReconcileValidationAction())
        and "validation_log_archives" in snapshot
        and dispatch["source_capture"].get("capture_mode") != "staged"
        and _state(dispatch, "before_state") == after == _current_metadata_state(dispatch)
    ):
        # The compiler rechecks both the live index and full source under the journal lock.
        return _bound_workspace_records(snapshot, path, dispatch["node_id"], state, after)
    return _ordinary_workspace_records(snapshot, path, dispatch["node_id"], state, after if dispatch["external_metadata_transitions"] else None)


def _ordinary_workspace_records(
    snapshot: dict[str, Any], path: Path, node_id: str, source_state: tuple[str, str, str], observed_state: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    """Only a matching, current observation is eligible for ordinary acceptance."""
    if "next_action" in snapshot:
        if snapshot["next_action"] == EvaluationRejection(RejectionKind.STALE_CAPTURE).as_dict()["recovery"]:
            raise _stale_staged_validation()
        msg = "workspace requires resume-after-external-metadata before ordinary validation acceptance"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
    return _bound_workspace_records(snapshot, path, node_id, source_state, observed_state)


def _bound_workspace_records(
    snapshot: dict[str, Any], path: Path, node_id: str, source_state: tuple[str, str, str], observed_state: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    """Check the exact snapshot bytes retained with the execution."""
    if observed_state is not None and tuple(snapshot.get("observed_source_state", ())) != observed_state:
        msg = "workspace snapshot predates the current external metadata state"
        raise ValueError(msg)
    if snapshot.get("node_id") != node_id or _state(snapshot, "source_state") != source_state:
        msg = f"workspace snapshot belongs to a different node or source state: {path}"
        raise ValueError(msg)
    return list(_records(snapshot, "records"))


def _preflight_compile_destination(path: Path, content: bytes) -> None:
    """Reject an immutable destination conflict before any compile output is published."""
    if path.is_symlink():
        msg = f"compile-node destination must not be a symlink: {path}"
        raise ValueError(msg)
    if path.exists() and _read_regular_file_no_follow(path) != content:
        msg = f"refusing to overwrite non-identical artifact: {path}"
        raise ValueError(msg)


def _rollback_journal_append(path: Path, stream: BinaryIO, existing_size: int, *, remove_after_truncate: bool, error: BaseException) -> None:
    """Undo the append on its original descriptor, never through a replacement name."""
    stream.flush()
    identity = os.fstat(stream.fileno())
    if identity.st_size != stream.tell() or identity.st_size < existing_size:
        msg = f"execution journal size changed during rollback: {path}"
        raise OSError(msg)
    stream.truncate(existing_size)
    os.fsync(stream.fileno())
    if not path.exists(follow_symlinks=False) or not os.path.samestat(identity, path.lstat()):
        error.add_note(f"Preserved replacement journal during rollback: {path}")
    elif remove_after_truncate:
        path.unlink()
        _fsync_directory(path.parent)


def _compile_destination(path: Path) -> Path:
    """Normalize parent aliases without following any link at the assigned name."""
    return path.parent.resolve() / path.name


def _read_source_observation(dispatch: dict[str, Any], phase: str, path: Path) -> dict[str, Any]:
    """Verify one complete capture against its dispatch and its durable receipt when supplied."""
    mode = dispatch.get("mode", "audit")
    observation = dispatch[f"{mode}_observations" if mode in {"fix", "validation"} else "audit_observations"][phase]
    if str(path.absolute()) != observation["capture_path"]:
        msg = f"{mode} {phase} capture must use its dispatched artifact path"
        raise ValueError(msg)
    content = _read_regular_file_no_follow(path)
    capture = parse_json_object(content)
    snapshot = source_snapshot(capture)
    if snapshot.repository_root != dispatch["repository_root"]:
        msg = f"{mode} {phase} capture repository differs from its dispatch"
        raise ValueError(msg)
    expected = {
        "schema_version": 1,
        "capture_path": str(path.absolute()),
        "capture_digest": digest_bytes(content),
        "scope_fingerprint": snapshot.scope_fingerprint,
        "captured_worktree_fingerprint": snapshot.captured_worktree_fingerprint,
        "repository_state_fingerprint": snapshot.repository_state_fingerprint,
    }
    receipt = parse_json_object(_read_regular_file_no_follow(Path(observation["receipt_path"])))
    if type(receipt.get("schema_version")) is not int or receipt != expected:
        msg = f"{mode} {phase} capture receipt does not match its durable observation"
        raise ValueError(msg)
    return capture


def _verify_audit_captures(dispatch: dict[str, Any], before: Path, after: Path) -> tuple[tuple[str, str, str], tuple[str, str, str]]:
    """Read the fingerprint triples from the same bytes used to verify bound receipts."""

    def observed_state(phase: str, path: Path) -> tuple[str, str, str]:
        if phase in dispatch.get("audit_observations", {}):
            return _capture_fingerprints(_read_source_observation(dispatch, phase, path))
        return _capture_source_state(path)

    return observed_state("before", before), observed_state("after", after)


def _verified_fix_observation(dispatch: dict[str, Any], paths: tuple[Path, Path] | None = None) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Verify the original capture and return the authorized post-edit source and delta."""
    observations = dispatch["fix_observations"]
    before_path, after_path = paths or (Path(observations["before"]["capture_path"]), Path(observations["after"]["capture_path"]))
    before = _read_source_observation(dispatch, "before", before_path)
    after = _read_source_observation(dispatch, "after", after_path)
    changes = _observed_mutation_paths(dispatch, before, after)
    if unauthorized := sorted(set(changes) - set(_text_list(dispatch, "planned_paths"))):
        msg = "fix capture contains changed paths outside planner authorization: " + ", ".join(unauthorized)
        raise ValueError(msg)
    return after, changes


def _observed_fix_dispatch(dispatch: dict[str, Any], paths: tuple[Path, Path] | None = None) -> dict[str, Any]:
    """Bind a fix to the observed source delta within its authorized scope."""
    after, changes = _verified_fix_observation(dispatch, paths)
    after_state = list(_capture_fingerprints(after))
    return {
        **dispatch,
        "before_state": list(_current_metadata_state(dispatch)),
        "after_state": after_state,
        "expected_after_state": after_state,
        "source_mutated": bool(changes),
        "changed_paths": list(changes),
    }


def _check_validation_index(dispatch: dict[str, Any], captured: str | None) -> None:
    """Observe staging without taking ownership of the user's Git index."""
    if captured is not None and live_index_fingerprint(Path(dispatch["repository_root"])) != captured:
        if dispatch["source_capture"].get("capture_mode") == "staged":
            raise _stale_staged_validation()
        msg = "index changed after the validation capture. Preserve the execution and use resume-after-external-metadata"
        raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


def _compile_node_from_files(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:  # noqa: C901, PLR0912, PLR0915
    """Compile a worker payload against its dispatch, seal the evidence, and journal the outcome.

    If publication fails, remove files created by this attempt and roll back any partial journal append.
    """
    journal = args.journal.resolve()
    plan, entry, current_artifacts = _lifecycle_dispatch(document, args.dispatches, args.node_id)
    source_state = _state(document, "source_state")
    states = metadata_states(source_state, tuple(metadata_transition(item) for item in _records(document, "external_metadata_transitions")))
    raw_dispatch = entry.get("dispatch")
    if not isinstance(raw_dispatch, dict):
        msg = f"materialized node has no dispatch object: {args.node_id}"
        raise TypeError(msg)
    dispatch: dict[str, Any] = {**raw_dispatch, "external_metadata_transitions": document.get("external_metadata_transitions", [])}
    captured_index = None
    validation_captures = None
    if raw_dispatch.get("mode") == "fix":
        dispatch = _observed_fix_dispatch(dispatch, (args.before_capture, args.after_capture))
    else:
        if raw_dispatch.get("mode") == "validation":
            before = _read_source_observation(raw_dispatch, "before", args.before_capture)
            before_state = _capture_fingerprints(before)
            after = _read_source_observation(raw_dispatch, "after", args.after_capture)
            validation_captures = before, after
            dispatch["source_capture"] = after
            after_state = _capture_fingerprints(after)
            captured_index = _required_text(after, "index_fingerprint")
        else:
            before_state, after_state = _verify_audit_captures(raw_dispatch, args.before_capture, args.after_capture)
        if raw_dispatch.get("mode") == "validation" and dispatch["source_capture"].get("capture_mode") == "staged" and after_state != before_state:
            raise _stale_staged_validation()
        if (
            before_state not in states
            or after_state not in states
            or states.index(before_state) > max(ordinal for ordinal, state in enumerate(states) if state == after_state)
            or (raw_dispatch.get("mode") != "audit" and after_state != states[-1])
        ):
            msg = "compile-node capture differs from the plan-bound source state"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        dispatch.update({"after_state": list(after_state), "before_state": list(before_state)})
    contract = _required_text(entry, "result_contract")
    payload_path = Path(_required_text(entry, "worker_payload_path")).resolve()
    if _required_text(raw_dispatch, "worker_payload_path") != str(payload_path):
        msg = f"materialized worker payload path differs between entry and dispatch: {args.node_id}"
        raise ValueError(msg)
    if args.payload is not None and args.payload.resolve() != payload_path:
        msg = "compile-node accepts only the materialized worker payload path"
        raise ValueError(msg)
    if not payload_path.is_file():
        msg = f"worker result was not persisted before compilation: {payload_path}"
        raise ValueError(msg)
    payload_bytes = payload_path.read_bytes()
    payload = parse_json_object(payload_bytes)
    if args.status is not None or args.limitation is not None:
        if contract == "compact-validation":
            msg = "validation compile-node does not support --status or --limitation"
            raise ValueError(msg)
        if (args.status is not None and args.status != payload.get("status")) or (
            args.limitation is not None and args.limitation != payload.get("limitations")
        ):
            msg = "review status and limitations must match the canonical structured payload"
            raise ValueError(msg)
    archived_workspace = None
    workspace_digests = None
    if contract == "compact-validation":
        if validation_captures is None:
            msg = "validation compilation requires the dispatched validation observations"
            raise ValueError(msg)
        before, after = validation_captures
        if args.workspace_before is None or args.workspace_after is None:
            msg = "validation compile-node requires --workspace-before and --workspace-after"
            raise ValueError(msg)
        for phase, path in (("before", args.workspace_before), ("after", args.workspace_after)):
            if str(path.absolute()) != raw_dispatch["validation_observations"][phase]["workspace_path"]:
                msg = f"validation {phase} workspace must use its dispatched artifact path"
                raise ValueError(msg)
        before_bytes = _read_regular_file_no_follow(args.workspace_before)
        after_bytes = _read_regular_file_no_follow(args.workspace_after)
        before_workspace = _parse_workspace_observation(args.workspace_before, before_bytes, require_seal=True)
        after_workspace = _parse_workspace_observation(args.workspace_after, after_bytes, require_seal=True)
        _verify_workspace_capture(before_workspace, before, "before")
        _verify_workspace_capture(after_workspace, after, "after")
        workspace_digests = {"before": digest_bytes(before_bytes), "after": digest_bytes(after_bytes)}
        dispatch["workspace_before"] = _ordinary_workspace_records(
            before_workspace, args.workspace_before, args.node_id, source_state, _state(dispatch, "before_state") if len(states) > 1 else None
        )
        dispatch["workspace_after"] = _validation_after_records(after_workspace, args.workspace_after, dispatch)
        if "validation_log_archives" in after_workspace:
            _validation_boundary_logs(dispatch, after_workspace)
            archived_workspace = after_workspace
    elif args.workspace_before is not None or args.workspace_after is not None:
        msg = "workspace snapshots apply only to validation compile-node operations"
        raise ValueError(msg)

    if contract in {"compact-review", "compact-validation"}:
        require_schema(payload, _review_payload_schema(dispatch) if contract == "compact-review" else VALIDATION_PAYLOAD_SCHEMA)
        if dispatch.get("mode") == "synthesis":
            events, _lifecycle, _head = _journal_snapshot(journal, plan, source_state)
            entries = _dispatches_by_node(read_json_object(args.dispatches), plan=plan, source_state=source_state)
            sources = _accepted_journal_sources(plan, source_state, events, entries).sources
            dispatch["synthesis_bundle"] = build_synthesis_bundle({**document, "sources": list(sources.values())})
        compiler_input = {"dispatch": dispatch, "payload": payload}
        content, metadata = (
            compile_review(compiler_input)
            if contract == "compact-review"
            else compile_validation(compiler_input, archived_workspace=archived_workspace, workspace_digests=workspace_digests)
        )
    elif contract == "compact-independent-review":
        require_schema(payload, _INDEPENDENT_PAYLOAD_SCHEMA)
        content, metadata = compile_independent_payload({"dispatch": dispatch, "payload": payload})
    else:
        msg = f"compile-node does not support result contract {contract}"
        raise ValueError(msg)

    # The compiler enforces the original isolation contract. Also reject reads
    # of relocated peer artifacts before publishing any evidence or acceptance.
    isolation_dispatch = {**raw_dispatch, "fresh_context_forbidden_artifacts": current_artifacts}
    if violations := isolation_violations(isolation_dispatch, payload):
        raise IsolationViolationError("fresh-context review read another node's worker/report/evidence artifact: " + "; ".join(violations))
    if raw_dispatch["mode"] in {"audit", "independent-review"}:
        bind_publication_inputs(raw_dispatch, payload, payload_bytes)

    artifact_path = _compile_destination(Path(_required_text(entry, "artifact_path")))
    metadata_path = _compile_destination(Path(_required_text(entry, "metadata_path")))
    sealed_payload_path, metadata = _sealed_worker_metadata(metadata, payload_path, payload_bytes)
    metadata_bytes = _json_bytes(metadata)
    evidence = metadata.get("evidence")
    if not isinstance(evidence, dict):
        msg = "compiler metadata lacks evidence"
        raise TypeError(msg)
    evidence_status = _required_text(evidence, "status")
    journal_status = "blocked" if evidence_status in {"blocked", "not-applicable"} else "accepted"
    source = {"artifact_path": str(artifact_path), "metadata_path": str(metadata_path)}
    operation_output_path = _compile_destination(args.output)
    destinations = {
        "compiled artifact": artifact_path,
        "compiled metadata": metadata_path,
        "operation result": operation_output_path,
        "sealed worker payload": sealed_payload_path,
    }
    _reserve_control_paths(plan.review_lifecycle, (*destinations.values(), journal, journal_lock_path(journal)))
    if len(set(destinations.values())) != len(destinations):
        aliases = ", ".join(f"{label}={path}" for label, path in destinations.items())
        msg = f"compile-node destinations must be distinct; --output is the operation-result path: {aliases}"
        raise ValueError(msg)
    if operation_output_path.exists() or operation_output_path.is_symlink():
        msg = f"compile-node operation-result --output already exists: {operation_output_path}"
        raise ValueError(msg)
    _preflight_compile_destination(sealed_payload_path, payload_bytes)
    _preflight_compile_destination(artifact_path, content)
    _preflight_compile_destination(metadata_path, metadata_bytes)
    for parent in {artifact_path.parent, metadata_path.parent, payload_path.parent, journal.parent, operation_output_path.parent}:
        parent.mkdir(parents=True, exist_ok=True)

    request = JournalEventRequest(args.node_id, journal_status, source=source)
    with exclusive_regular_lock(journal_lock_path(journal)):
        _check_validation_index(dispatch, captured_index)
        try:
            journal_content = journal.read_bytes()
            journal_existed = True
        except FileNotFoundError:
            journal_content = b""
            journal_existed = False
        _events, lifecycle_state, _head = _read_execution_journal_content(journal_content, path=journal, plan=plan, source_state=source_state)
        _apply_journal_transition(plan, lifecycle_state, node_id=request.node_id, status=request.status)
        normalized = metadata.get("normalized_record")
        journal_limitations = _review_limitation_reasons(normalized) if isinstance(normalized, dict) else ()
        _new_journal_reason(request, journal_limitations)
        created_paths: Publications = []
        with _journal_append(journal, existed=journal_existed, created_paths=created_paths) as append:
            for path, output_bytes in ((sealed_payload_path, payload_bytes), (artifact_path, content), (metadata_path, metadata_bytes)):
                _write_bytes_atomically_once(path, output_bytes, mode=0o444, tracked=created_paths)
            event, existing_size = _prepare_journal_event(
                journal, plan=plan, source_state=source_state, request=request, content=journal_content, admission=document
            )
            result = {
                "artifact_path": str(artifact_path),
                "journal_event": event,
                "metadata_path": str(metadata_path),
                "node_id": args.node_id,
                "schema_version": 1,
                "worker_payload_path": str(sealed_payload_path),
                **({"reuse_eligibility": compact_eligibility(metadata["reuse_eligibility"])} if "reuse_eligibility" in metadata else {}),
            }
            result_bytes = _json_bytes(result)
            _write_bytes_atomically_once(operation_output_path, result_bytes, mode=0o444, tracked=created_paths)
            _check_validation_index(dispatch, captured_index)
            verify_source = contract == "compact-validation" and (
                "repository_state_format" in dispatch["source_capture"] or (archived_workspace is not None and "next_action" in archived_workspace)
            )
            if verify_source:
                verify_live_source(dispatch["source_capture"])
            append(event, existing_size)
            _check_validation_index(dispatch, captured_index)
            if verify_source:
                verify_live_source(dispatch["source_capture"])
            return result


def _json_operation_output(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:  # noqa: C901, PLR0911, PLR0912
    """Dispatch a JSON-backed runtime operation and assemble any file-bound inputs it requires."""
    if args.operation == "review-control":
        return review_control(document, args)
    if args.operation == "preflight-validation":
        return preflight_validation(document)
    if args.operation == "compile-node":
        return _compile_node_from_files(document, args)
    if args.operation == "snapshot-workspace":
        return _snapshot_workspace_from_files(document, args)
    if args.operation == "synthesis-bundle":
        return build_synthesis_bundle(document)
    if args.operation == "routing-projection":
        return build_routing_projection_document(document, catalog_path=args.catalog, skill_roots=tuple(args.skill_root or (DEFAULT_SKILL_ROOT,)))
    if args.operation == "advance-after-mutation":
        return advance_after_mutation(document, operation_output_path=args.output)
    if args.operation == "resume-after-external-metadata":
        return resume_after_external_metadata(document, operation_output_path=args.output)
    if args.operation == "verify-post-handoff":
        return verify_post_handoff(document, operation_output_path=args.output)
    if args.operation == "resume-after-external-source":
        return resume_after_external_source(document, operation_output_path=args.output)
    if args.operation == "resume-after-authorized-commit":
        return resume_after_authorized_commit(document, operation_output_path=args.output)
    if args.operation == "reconcile-handoffs":
        return reconcile_handoffs(document)
    if args.operation in {
        "reconcile-validation-requirements",
        "fallback-to-coordinator",
        "recover-validation-launch",
        "recover-validation-execution",
        "replace-invalidated-audit",
        "continue-partial-audit",
    }:
        operation = {
            "reconcile-validation-requirements": reconcile_validation_requirements,
            "fallback-to-coordinator": fallback_to_coordinator,
            "recover-validation-launch": recover_validation_launch,
            "recover-validation-execution": recover_validation_execution,
            "replace-invalidated-audit": replace_invalidated_audit,
            "continue-partial-audit": continue_partial_audit,
        }[args.operation]
        return operation(document, args)
    if args.operation == "next-ready":
        return _next_ready_from_files(document, args)
    if args.operation == "recheck-doi-transport":
        return _recheck_doi_transport(document, args)
    if args.operation == "report-delivery":
        delivery = _finalize_document_from_files(document, args, for_delivery=True)
        if args.scholarly_doi_resolutions is not None:
            if "sources" in document:
                msg = "scholarly DOI reconciliation requires journal discovery without explicit sources"
                raise ValueError(msg)
            delivery["scholarly_doi_resolutions"] = read_json_object(args.scholarly_doi_resolutions)
        return report_delivery(delivery)
    return finalize_proof(_finalize_document_from_files(document, args))


def _require_isolation_budget(document: dict[str, Any]) -> None:
    """Stop replacement publication after two retained isolation rejections for the same node."""
    if len(isolation_attempts(document)) >= 2:
        msg = "audit isolation replacement exhausted; retain rejected attempts and leave only this node blocked"
        raise ValueError(msg)


def _retain_isolation_rejection(document: dict[str, Any], payload_bytes: bytes, error: ValueError) -> dict[str, Any]:
    """Serialize rejection recording under the node lock and report whether one replacement remains."""
    target = Path(document["worker_payload_path"])
    with _submission_lock(Path(document["compiler_preflight"]["worker_input_path"])):
        if _doi_approval_path(target).exists(follow_symlinks=False):
            msg = "a retained DOI approval allows only the original submission"
            raise ValueError(msg) from error
        identity = digest_bytes(payload_bytes).removeprefix("sha256:")
        rejected = target.with_name(f"{document['node_id']}.isolation-rejected.{identity}.json")
        _write_bytes_atomically_once(rejected, payload_bytes, mode=0o400)
        receipt = {
            "schema_version": 1,
            "status": "rejected",
            "error": "fresh-audit-isolation",
            "message": str(error),
            "node_id": document["node_id"],
            "rejected_payload": {"path": str(rejected), "digest": digest_bytes(payload_bytes)},
            "maximum_replacement_workers": 1,
            "recovery": (
                "Retain this attempt. Replace only this node with a clean fresh worker using the same dispatch; do not replay accepted nodes or restart review."
            ),
        }
        _write_bytes_atomically_once(rejected.with_suffix(".receipt.json"), (canonical_json(receipt) + "\n").encode(), mode=0o400)
        attempts = isolation_attempts(document)
        return {**receipt, "rejected_attempts": attempts, "replacement_allowed": len(attempts) == 1}


def _validation_owner_warnings(contract: dict[str, Any], payload_bytes: bytes) -> list[str]:
    """Flag exact alternate specialist names without policing shared owner labels."""
    dispatch = _publication_dispatch(contract)
    if dispatch.get("mode") != "audit":
        return []
    skill_root = Path(dispatch["skill_path"]).parent.parent
    return [
        f"Validation owner {owner} differs from dispatch skill {dispatch['skill_id']}; verify the applied checklist. Shared validator owners are allowed."
        for requirement in parse_json_object(payload_bytes).get("validation_requirements", [])
        if (owner := requirement["owner"]) not in {dispatch["skill_id"], "review-validator"}
        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", owner)
        and (skill_root / owner / "SKILL.md").is_file()
    ]


def _rejected_snapshots(dispatch: dict[str, Any], payload: dict[str, Any], error: ValueError) -> list[dict[str, Any]] | None:
    """Capture each source before schema repair, even when the container or ID is missing."""
    if isinstance(error, _ReviewCorrectionError) and error.doi_plans is not None:
        return _doi_snapshots(error.doi_plans)
    snapshots = []
    for item in rejected_entries(payload.get("validation_requirements")):
        if isinstance(item, dict) and "doi_check" in item:
            try:
                root = Path(dispatch["repository_root"])
                inputs = DoiInputs.parse(item["doi_check"], _review_doi_directory(item, root), repository_root=root)
                snapshots.append(ParsedBibliography.read(inputs).snapshot.to_document())
            except OSError, TypeError, ValueError:
                return None
    return snapshots


def _text_field_allows_retry(value: object, field: dict[str, Any]) -> bool:
    """A correction may unwrap one scalar or fill a schema-invalid placeholder."""
    if isinstance(value, list):
        values = rejected_entries(value)
        if len(values) != 1:
            return False
        value = values[0]
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    if schema_diagnostics(value, field):
        # Only blank text can be replaced under the evidence preservation rule.
        return not value.strip()
    # Schema-valid strings are bound, even if the audit renderer rejects them.
    return _single_line(value)


def _path_slots_allow_retry(values: object, schema: dict[str, Any], field: dict[str, Any]) -> bool:
    """Allow shortening only when history accepts the remaining ordered path evidence."""
    paths = _bound_strings(values)
    if paths and preserves_field(schema, field, values, paths):
        return True
    item = field["items"]
    return all(isinstance(value, str) or preserves_field(schema, item, value, None) for value in rejected_entries(values))


def _record_allows_retry(record: object, schema: dict[str, Any], collection: str) -> bool:
    """Retain immutable text and check placeholders against the actual record shape."""
    item = schema["properties"][collection]["items"]
    if not isinstance(record, dict):
        return preserves_field(schema, item, record, {})
    fields = item["properties"]
    for key in fields.keys() & record.keys():
        field = fields[key]
        if "$ref" in field:
            field = resolve_schema_ref(schema, field["$ref"])
        if "items" in field:
            # A schema-valid handoff scope is immutable and must name at least one path.
            values = record[key]
            if not _path_slots_allow_retry(values, schema, field):
                return False
            if not schema_diagnostics(values, {**field, "$defs": schema.get("$defs", {})}) and (not values or not all(s.strip() for s in values)):
                return False
        elif not _text_field_allows_retry(record[key], field):
            return False
    return True


def _independent_text_allows_retry(status: list[Any], payload: dict[str, Any], schema: dict[str, Any]) -> bool:
    """A final review needs an empty list. A blocked review needs concrete text."""
    text = schema["$defs"]["text"]
    if not all(_text_field_allows_retry(item, text) for item in rejected_entries(payload.get("no_finding_evidence"))):
        return False
    limitations = payload.get("limitations")
    field = schema["properties"]["limitations"]
    if status in (["completed"], ["no-findings"]):
        return preserves_field(schema, field, limitations, [])
    if status == ["blocked"] and limitations == []:
        return False
    return all(_text_field_allows_retry(item, text) for item in rejected_entries(limitations))


def _bound_strings(value: object) -> list[str]:
    """Collect nonblank text that must survive a correction, including wrapped scalars."""
    return [item for item in rejected_entries(value) if isinstance(item, str) and item.strip()]


def _checks_allow_retry(dispatch: dict[str, Any], checks: object, schema: dict[str, Any], *, accepted: bool) -> bool:
    """Only malformed arrays can gain checks. Schema-valid arrays are immutable as a whole."""
    field = schema["properties"]["adversarial_checks"]
    paths = set(dispatch["planned_paths"])
    if isinstance(checks, list) and not schema_diagnostics(checks, {**field, "$defs": schema["$defs"]}):
        return not check_blockers(checks, dispatch, accepted=accepted, paths=paths)

    fields = field["items"]["properties"]
    text = resolve_schema_ref(schema, fields["evidence"]["$ref"])
    entries = rejected_entries(checks)
    supplied = []
    for check in entries:
        if not isinstance(check, dict):
            if isinstance(check, str) and check.strip():
                return False
            continue
        identifier = check.get("check_id")
        if not _text_field_allows_retry(identifier, fields["check_id"]) or not _text_field_allows_retry(check.get("evidence"), text):
            return False
        supplied.extend(_bound_strings(identifier))
        inspected = check.get("inspected_paths")
        if not paths.issuperset(_bound_strings(inspected)) or not _path_slots_allow_retry(inspected, schema, fields["inspected_paths"]):
            return False
    return len(entries) <= len(CHECK_LABELS) and len(supplied) == len(set(supplied))


def _independent_allows_retry(dispatch: dict[str, Any], payload: dict[str, Any], schema: dict[str, Any], status: list[Any]) -> bool:
    """Missing fields can be supplied, but a valid array is bound as a whole."""
    if status == ["completed"] and payload.get("findings") == []:
        return False
    fields = schema["properties"]
    state = list(_current_metadata_state(dispatch))
    if any(not preserves_field(schema, fields[key], payload.get(key), state) for key in ("before_state", "after_state")):
        return False
    for key in ("branches", "boundary_cases", "tests"):
        if not _text_field_allows_retry(payload.get(key), resolve_schema_ref(schema, fields[key]["$ref"])):
            return False
    if not _checks_allow_retry(dispatch, payload.get("adversarial_checks"), schema, accepted=status in (["completed"], ["no-findings"])):
        return False
    return _independent_text_allows_retry(status, payload, schema)


def _request_field_allows_retry(key: str, field: dict[str, Any], value: Any) -> bool:
    """Apply the same semantic constraints to an immutable field as to a completed request."""
    if field.get("type") == "string" or "enum" in field:
        if not _text_field_allows_retry(value, field):
            return False
        return key not in {"reason", "expected_evidence"} or all(map(_validation_line, _bound_strings(value)))
    if "items" in field and not schema_diagnostics(value, field):
        return all(item.strip() for item in value)
    return True


def _planned_execution_allows_retry(request: dict[str, Any], fields: dict[str, Any], unit: _PlannedValidation) -> bool:
    """Can the submitted execution fields be completed to the exact dispatched operation?"""
    if not unit.required or len(set(unit.directories)) != 1:
        return False
    expected: dict[str, Any] = {"working_directory": unit.directories[0], "environment": unit.environment, "dependency_policy": unit.dependency_policy}
    # DOI paths are resolved and sealed by the separate snapshot check.
    if not isinstance(unit.operation, tuple):
        return all(
            preserves_field({}, fields[key], request.get(key), expected.get(key)) for key in ("commands", "output_paths", "environment", "dependency_policy")
        )
    expected["commands"] = list(unit.operation)
    expected["doi_check"] = None
    outputs = _bound_strings(request.get("output_paths"))
    return unit.artifacts.issuperset(map(Path, outputs)) and all(preserves_field({}, fields[key], request.get(key), value) for key, value in expected.items())


def _request_allows_retry(request: object, item: dict[str, Any], planned: Mapping[str, _PlannedValidation] | None) -> bool:
    """Missing fields cannot make a supplied identity or destination replaceable."""
    if not isinstance(request, dict):
        return preserves_field(item, item, request, {})
    variants = [shape["properties"] for shape in item["oneOf"]]
    fields = {key: field for variant in variants for key, field in variant.items()}
    bound = {key for key in fields.keys() & request.keys() if not preserves_field(item, fields[key], request[key], None)}
    if not any(bound <= variant.keys() for variant in variants) or not all(_request_field_allows_retry(key, fields[key], request[key]) for key in bound):
        return False
    _check_output_paths(_bound_strings(request.get("output_paths")))
    identifiers = _bound_strings(request.get("requirement_id"))
    if planned is None or not identifiers:
        return True
    unit = planned.get(identifiers[0])
    if digests := _bound_strings(request.get("planned_validation_digest")):
        return unit is not None and unit.digest == digests[0]
    return unit is None or bound <= _PLANNED_VALIDATION_REFERENCE_KEYS or _planned_execution_allows_retry(request, fields, unit)


def _validation_ids_available(entries: list[Any], planned: Mapping[str, _PlannedValidation] | None) -> bool:
    """Reserve explicit IDs before assigning any digest-only slots, independent of submission order."""
    identifiers: set[str] = set()
    needed: Counter[str] = Counter()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if keys := _bound_strings(entry.get("requirement_id")):
            if len(keys) != 1 or keys[0] in identifiers:
                return False
            identifiers.add(keys[0])
        else:
            needed.update(_bound_strings(entry.get("planned_validation_digest")))
    return planned is None or needed <= Counter(unit.digest for key, unit in planned.items() if key not in identifiers)


def _audit_evidence_allows_retry(dispatch: dict[str, Any], payload: dict[str, Any], schema: dict[str, Any]) -> bool:
    """Share the compiler's obligations for arrays that cannot change during correction."""
    fields = schema["properties"]
    if not preserves_field(schema, fields["changes"], payload.get("changes"), []):
        return False
    if context := dispatch.get("coverage_reuse"):
        for collection, key in (("validation_requirements", "requirement_id"), ("handoffs", "catalog_id")):
            if not schema_diagnostics(payload.get(collection), fields[collection]) and not _covers_original(context, payload, collection, key):
                return False
    for collection in ("validation_limits", "unresolved_uncertainties"):
        reason = fields[collection]["items"]["properties"]["reason"]
        for entry in rejected_entries(payload.get(collection)):
            if isinstance(entry, dict) and not _text_field_allows_retry(entry.get("reason"), reason):
                return False
    limits = rejected_entries(payload.get("validation_limits"))
    if not limits or schema_diagnostics(payload.get("validation_requirements"), fields["validation_requirements"]):
        return True
    ids = {entry["requirement_id"] for entry in payload["validation_requirements"]}
    return all(ids.issuperset(_bound_strings(limit.get("requirement_id"))) for limit in limits if isinstance(limit, dict))


def _doi_identities_match(dispatch: dict[str, Any], entries: list[Any], snapshots: list[dict[str, Any]], planned: Mapping[str, _PlannedValidation]) -> bool:
    """Compare the sealed inputs and the exact reservation without reopening a bibliography."""
    requests = (entry for entry in entries if isinstance(entry, dict) and "doi_check" in entry)
    for entry, snapshot in zip(requests, snapshots, strict=True):
        for key in _bound_strings(entry.get("requirement_id")):
            unit = planned.get(key)
            if unit is None:
                continue
            if not isinstance(unit.operation, DoiPlan) or unit.operation.snapshot.to_document() != snapshot:
                return False
            store = Path(dispatch["worker_payload_path"]).parent
            request = DoiRequest.reserve(unit.operation.request.inputs, store=store, node_id=dispatch["node_id"], requirement_id=key)
            directory = _review_doi_directory(entry, Path(dispatch["repository_root"]))
            if request != unit.operation.request or unit.directories != (str(directory),):
                return False
    return True


def _retry_validation_request(entry: Any, dispatch: dict[str, Any]) -> Any:
    """Resolve directories for identity checks without changing the sealed submission."""
    if not isinstance(entry, dict) or "doi_check" in entry:
        return entry
    directory = entry.get("working_directory")
    if not isinstance(directory, str) or not directory.strip():
        return entry
    return {**entry, "working_directory": validation_directory(directory, Path(dispatch["repository_root"]))}


def _audit_validations_allow_retry(dispatch: dict[str, Any], payload: dict[str, Any], schema: dict[str, Any], snapshots: list[dict[str, Any]]) -> bool:
    """Apply publication checks to complete requests and retain constraints on incomplete ones."""
    field = schema["properties"]["validation_requirements"]
    if not _audit_evidence_allows_retry(dispatch, payload, schema):
        return False
    entries = rejected_entries(payload.get("validation_requirements"))
    if not entries:
        return True
    try:
        planned = _dispatched_planned_validations(dispatch)
    except OSError, TypeError, ValueError:
        planned = None  # The original plan can be restored without editing the submission.
    if not _validation_ids_available(entries, planned):
        return False
    item = field["items"]
    bound = []
    try:
        for raw in entries:
            entry = _retry_validation_request(raw, dispatch)
            # Raw DOI inputs are sealed by _rejected_snapshots. Check their execution
            # fields here even when no plan has been constructed for this submission.
            if not schema_diagnostics(entry, item) and "doi_check" not in entry:
                bound.append(entry)
            elif not _request_allows_retry(entry, item, planned):
                return False
        ordinary = _validation_records({"validation_requirements": bound})
    except OSError, ValueError:
        return False
    return planned is None or (not _validation_identity_blockers(ordinary, planned) and _doi_identities_match(dispatch, entries, snapshots, planned))


def _retry_reused_paths(dispatch: dict[str, Any], payload: dict[str, Any]) -> tuple[str, ...] | None:
    """A pending reassessment can still require a full reinspection."""
    context = dispatch.get("coverage_reuse")
    if context and (context.get("validation_reassessment") or payload.get("instruction_reconciliations")):
        try:
            context = _reconciled_coverage(dispatch, payload)
        except ValueError:
            return None
    return reused_paths(context)


def _scope_allows_retry(dispatch: dict[str, Any], payload: dict[str, Any], schema: dict[str, Any]) -> bool:
    """A correction may add missing reads, but cannot remove a recorded read or change its role."""
    reads = rejected_read_ledgers(payload)
    if _prohibited_commands(dispatch.get("command_policy") or {}, reads["commands_executed"]):
        return False
    inspected = set(reads["files_inspected"])
    if dispatch["mode"] == "independent-review":
        owned = set(dispatch["planned_paths"])
        return inspected <= owned and owned.isdisjoint(reads["nearby_contract_owners"])
    reused = _retry_reused_paths(dispatch, payload)
    owned = set(dispatch["owned_paths"]) - set(reused or ())
    limitations = rejected_entries(payload.get("scope_limitations"))
    status = rejected_entries(payload.get("status"))
    if not inspected <= owned or len(limitations) > len(owned - inspected) or (limitations and status == ["no-findings"]):
        return False
    if status == ["completed"] and reused == () and len(limitations) == len(owned):
        return False
    paths = [path for record in limitations if isinstance(record, dict) for path in _bound_strings(record.get("path"))]
    if len(set(paths)) != len(paths) or not set(paths) <= owned - inspected:
        return False
    return all(_record_allows_retry(record, schema, "scope_limitations") for record in limitations)


def _handoffs_allow_retry(dispatch: dict[str, Any], payload: dict[str, Any], schema: dict[str, Any]) -> bool:
    """Missing handoff fields can be supplied, but known destinations must already be routable."""
    handoffs = rejected_entries(payload.get("handoffs"))
    if not handoffs:
        return True
    destinations = _handoff_catalog_ids(dispatch)
    for record in handoffs:
        if not _record_allows_retry(record, schema, "handoffs"):
            return False
        if not isinstance(record, dict):
            continue
        ids = _bound_strings(record.get("catalog_id"))
        if dispatch["mode"] == "independent-review":
            ids = list(map(_native_catalog_id, ids))
            scope = record.get("scope")
            if isinstance(scope, list) and not schema_diagnostics(scope, {**schema["$defs"]["strings"], "$defs": schema["$defs"]}):
                paths, errors = _native_repository_path_list(", ".join(scope).strip(), label="independent handoff scope")
                if errors or not paths:
                    return False
        if not destinations.issuperset(ids):
            return False
    return True


def _judgments_allow_retry(dispatch: dict[str, Any], payload: dict[str, Any], snapshots: list[dict[str, Any]]) -> bool:
    """Reject contradictions that cannot be repaired while preserving supplied evidence."""
    independent = dispatch["mode"] == "independent-review"
    schema = load_schema(_INDEPENDENT_PAYLOAD_SCHEMA if independent else _REVIEW_PAYLOAD_SCHEMA)
    if not _scope_allows_retry(dispatch, payload, schema) or not _handoffs_allow_retry(dispatch, payload, schema):
        return False
    if not _text_field_allows_retry(payload.get("status"), schema["properties"]["status"]):
        return False
    status = rejected_entries(payload.get("status"))
    findings = rejected_entries(payload.get("findings"))
    if status == ["no-findings"] and findings:
        return False
    if independent and not _independent_allows_retry(dispatch, payload, schema, status):
        return False
    if not independent and not _audit_validations_allow_retry(dispatch, payload, schema, snapshots):
        return False
    return all(_record_allows_retry(finding, schema, "findings") for finding in findings)


def _retain_rejection(document: dict[str, Any], content: bytes, error: ValueError, history: frozenset[Path]) -> tuple[int, bool] | None:
    """Seal the exact original bytes and facts before considering a correction."""
    if document.get("mode") not in {"audit", "independent-review"} or isinstance(error, IsolationPublicationError):
        return None
    try:
        require_schema_definition(document, _RUNTIME_OPERATION_INPUT_SCHEMA, "stdinWorkerPayloadContract")
        dispatch = _publication_dispatch(document)
        if digest_json(document) != digest_json(read_json_object(Path(dispatch["worker_payload_persistence"]["input_path"]))):
            return None
        payload = rejected_payload(content)
        violations = payload is not None and isolation_violations(
            dispatch, {**rejected_read_ledgers(payload), "publication_inputs": rejected_entries(payload.get("publication_inputs"))}
        )
    except KeyError, TypeError, ValueError, OSError:
        return None  # No verifiable submission. Preserve the original input diagnostic.
    if violations:
        isolation = IsolationViolationError("fresh-context review read another node's worker/report/evidence artifact: " + "; ".join(violations))
        raise IsolationPublicationError(_retain_isolation_rejection(document, content, isolation)) from error
    target = Path(dispatch["worker_payload_path"])
    owner = correction_owner(dispatch)
    path = None
    repairable = False
    snapshots = _rejected_snapshots(dispatch, payload, error) if payload is not None else None
    if payload is not None and permits_attestation_repair(dispatch, payload):
        try:
            files = publication_files(payload)
            path = files[-1].path if files else None
            if not stdin_rejections(dispatch):
                bind_publication_inputs(dispatch, payload, content)
            repairable = snapshots is not None and _judgments_allow_retry(dispatch, payload, snapshots)
        except (ValueError, OSError) as invalid:
            error.add_note(str(invalid))
    receipt = {
        "node_id": dispatch["node_id"],
        "owner": owner,
        "doi_snapshots": snapshots,
        "invalid_locations": error.locations if isinstance(error, _ReviewCorrectionError) else [],
        "retry_allowed": repairable and (not isinstance(error, _ReviewCorrectionError) or error.retry_allowed),
        **({"requires_dispatch_restore": True} if repairable and isinstance(error, _UnavailableValidationIdentityError) else {}),
        "contract_digest": digest_json(document),
        "input_path": path,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "payload_digest": digest_bytes(content),
        "payload": payload,
        "error": str(error),
    }
    with _submission_lock(Path(document["compiler_preflight"]["worker_input_path"])):
        if _submission_history(document) != history:
            error.add_note("Submission history changed during review. Inspect the active correction ledger.")
            return None
        return _seal_rejection(dispatch, target, receipt)


def _seal_rejection(dispatch: dict[str, Any], target: Path, receipt: dict[str, Any]) -> tuple[int, bool] | None:
    """DOI approval commits the submission even if the payload write needs a retry."""
    if target.exists(follow_symlinks=False) or _doi_approval_path(target).exists(follow_symlinks=False):
        return None
    owner = receipt["owner"]
    attempts = stdin_rejections(dispatch)
    if len(attempts) >= 2:
        return len(attempts), False
    if attempts:
        first, _ = read_stdin_rejection(attempts[0], owner)
        if first["payload_digest"] == receipt["payload_digest"]:
            return 1, first.get("retry_allowed") is True and receipt["retry_allowed"] is True
        receipt["retry_allowed"] = False
    data = (canonical_json(receipt) + "\n").encode()
    name = f"{owner}.stdin-rejected.{digest_bytes(data).removeprefix('sha256:')}.json"
    _write_bytes_atomically_once(target.with_name(name), data, mode=0o400)
    return len(attempts) + 1, receipt["retry_allowed"] is True


def _worker_payload_cli_output(receipt: dict[str, Any], *, full_output: bool) -> dict[str, Any]:
    """Leave path inventories on disk unless the caller requests full output."""
    fields = (
        "schema_version",
        "status",
        "error",
        "message",
        "node_id",
        "result_contract",
        "worker_payload_path",
        "worker_payload_digest",
        "worker_payload_byte_count",
        "approval_identity",
        "artifact_write_review_reference",
        "warnings",
        "reuse_eligibility",
    )
    return receipt if full_output else {key: receipt[key] for key in fields if key in receipt}


def _run_worker_payload_operation(document: dict[str, Any], args: argparse.Namespace) -> int:
    """Run the requested payload review or publication operation and print the selected receipt."""
    if args.operation == "publish-worker-payload":
        payload_bytes = sys.stdin.buffer.read()
        receipt = publish_worker_payload_bytes(document, payload_bytes, approval_identity=args.approval_identity)
        print(canonical_json(_worker_payload_cli_output(receipt, full_output=args.full_output)))
        return 0
    if args.operation == "review-worker-payload-write":
        payload_bytes = sys.stdin.buffer.read()
        print(canonical_json(review_worker_payload_write(document, payload_bytes)))
        return 0
    if args.approval_identity is None:
        msg = "persist-worker-payload --payload-stdin requires the artifact-write review approval identity"
        raise ValueError(msg)
    receipt = persist_worker_payload_bytes(document, sys.stdin.buffer.read(), approval_identity=args.approval_identity)
    print(canonical_json(_worker_payload_cli_output(receipt, full_output=args.full_output)))
    return 0


def _launch_outputs(args: argparse.Namespace | None, path: Path, result: dict[str, Any], pending: dict[Path, tuple[bytes, int]]) -> dict[Path, bytes]:
    """Prepare the launch handoff before publishing any part of the result."""
    outputs = {path: _json_bytes(result)}
    if args is not None and getattr(args, "operation", None) in {"materialize-dispatches", "schedule-ready"}:
        manifest = launch_manifest(result, pending)
        receipt = {"launch_manifest": manifest, "next_operation_inputs": manifest.get("next_operation_inputs", {})}
        _complete_launch(args, path, result, receipt)
        outputs[path.with_suffix(".launch.json")] = (canonical_json(manifest) + "\n").encode()
    return outputs


def _complete_launch(args: argparse.Namespace, output_path: Path, output: dict[str, Any], receipt: dict[str, Any]) -> None:
    """Use the same launch commands for staged manifests and printed receipts."""
    if args.operation in {"schedule-ready", "next-ready"}:
        summaries = receipt["launch_manifest"]["nodes"] if args.operation == "schedule-ready" else receipt["ready_dispatches"]
        for summary, entry in zip(summaries, output["ready_dispatches"], strict=True):
            if observations := entry.get("dispatch", entry).get("validation_observations"):
                summary["compile_command"] = runtime_command(
                    Path(__file__),
                    "compile-node",
                    "--input",
                    output.get("lifecycle_input_path", str(args.input.resolve())),
                    "--dispatches",
                    output.get("dispatches_path", str(args.dispatches.resolve())),
                    "--node-id",
                    entry["node_id"],
                    "--before-capture",
                    observations["before"]["capture_path"],
                    "--after-capture",
                    observations["after"]["capture_path"],
                    "--workspace-before",
                    observations["before"]["workspace_path"],
                    "--workspace-after",
                    observations["after"]["workspace_path"],
                    "--journal",
                    str(args.journal.resolve()),
                    "--output",
                    str(Path(entry["worker_input_path"]).with_suffix(".compiled.json")),
                )
    if args.operation == "materialize-dispatches":
        receipt["next_operation_inputs"] = {"dispatches": str(output_path.resolve())}
        bundle = read_json_object(args.input)
        if "lifecycle_input" in bundle and "capture_path" in bundle and bundle["plan"]["execution_profile"] in {"grouped", "mixed"}:
            capacity_path = args.input.resolve().with_suffix(".capacity.json")
            receipt["next_command"] = runtime_command(
                Path(__file__),
                "schedule-ready",
                "--input",
                str(args.input.resolve()),
                "--dispatches",
                str(output_path.resolve()),
                "--journal",
                str(args.input.resolve().with_suffix(".journal.jsonl")),
                "--current-capture",
                bundle["capture_path"],
                "--worker-capacity",
                str(capacity_path),
                "--output",
                str(args.input.resolve().with_suffix(".schedule.json")),
            )
            receipt["scheduler_prerequisite"] = {
                "path": str(capacity_path),
                "required_fields": ["source", "concurrent_worker_limit", "active_workers"],
                "instruction": "Write a fresh authoritative aggregate capacity observation before executing next_command. Recapture if source changed.",
            }
    if (manifest := receipt.get("launch_manifest")) is not None:
        manifest["next_operation_inputs"] = receipt.get("next_operation_inputs", {})
        if receipt.get("next_command"):
            manifest["next_command"] = receipt["next_command"]


def _print_operation_result(args: argparse.Namespace, output_path: Path, output: dict[str, Any]) -> None:
    """Emit the compact stage receipt by default or the full result when requested."""
    receipt = stage_receipt(args.operation, output_path, output)
    _complete_launch(args, output_path, output, receipt)
    if "launch_manifest" in receipt and args.operation != "next-ready":
        manifest_path = output_path.with_suffix(".launch.json")
        if args.operation in {"materialize-dispatches", "schedule-ready"}:
            del receipt["launch_manifest"]
        else:
            _write_bytes_atomically_once(manifest_path, (canonical_json(receipt["launch_manifest"]) + "\n").encode(), mode=0o444)
        receipt["launch_manifest_reference"] = artifact_reference(manifest_path)
    print(canonical_json(output if args.full_output else receipt))


def _prepare_validation_timing(document: dict[str, Any], args: argparse.Namespace) -> int:
    """Bind the timing manifest to the validator dispatch and print the authorized launches."""
    dispatch = _publication_dispatch(document)
    manifest_path = Path(dispatch["timing_prerequisite"]["manifest_path"])
    with exclusive_regular_lock(manifest_path.with_suffix(".prepare.lock")):
        writes, manifest = timing_documents(dispatch, read_json_object(args.shell_policy) if args.shell_policy else None)
        for path, content in writes.items():
            _write_bytes_atomically_once(path, content, mode=0o444)
    print(canonical_json({"status": "prepared", "manifest_path": dispatch["timing_prerequisite"]["manifest_path"], "launches": manifest["launches"]}))
    return 0


def _write_json_operation_result(args: argparse.Namespace, output_path: Path, output: dict[str, Any]) -> None:
    """Write the result, retaining recovery paths after a completed handoff."""
    output_text = json.dumps(output, indent=2, sort_keys=True) + "\n"
    try:
        if args.operation == "snapshot-workspace":
            _publish_workspace_observation(output_path, output_text.encode())
        elif args.operation == "advance-after-mutation" and output.get("stop_path"):
            try:
                _write_bytes_atomically_once(output_path, output_text.encode(), mode=0o444)
            except (OSError, ValueError) as error:
                msg = f"Budget stop retained at {output['stop_path']}. Replay the same request with a fresh --output path."
                raise ValueError(msg) from error
        elif args.operation in {
            "recover-validation-launch",
            "recover-validation-execution",
            "reconcile-validation-requirements",
            "replace-invalidated-audit",
            "continue-partial-audit",
            "verify-post-handoff",
        }:
            _write_bytes_atomically_once(output_path, output_text.encode(), mode=0o644)
        else:
            _write_text_once(output_path, output_text)
    except (OSError, ValueError) as error:
        if args.operation in {"recover-validation-launch", "recover-validation-execution"} and output.get("continuation_path"):
            msg = f"result file could not be written: {error}. Resume using the published continuation at {output['continuation_path']}"
            raise ValueError(msg) from error
        if args.operation not in {"resume-after-external-metadata", "resume-after-external-source", "verify-post-handoff"} and not (
            args.operation == "advance-after-mutation" and output.get("transition_kind") == "interleaved-repair-and-staging"
        ):
            raise
        paths = {key: output[key] for key in ("lifecycle_input_path", "dispatches_path", "capture_path", "journal_path")}
        msg = f"result file could not be written: {error}; continuation was published; resume using these retained paths: {canonical_json(paths)}"
        raise ValueError(msg) from error


def _reserve_operation_paths(document: dict[str, Any], args: argparse.Namespace) -> None:
    """Protect control files before any CLI operation creates a result or journal."""
    if isinstance(plan := document.get("plan"), dict):
        paths = [path for name in ("output", "journal") if isinstance(path := getattr(args, name, None), Path)]
        if getattr(args, "operation", None) in {"materialize-dispatches", "schedule-ready"} and isinstance(args.output, Path):
            paths.append(args.output.with_suffix(".launch.json"))
            if args.operation == "schedule-ready":
                paths.extend((journal_lock_path(args.journal), _journal_stop_path(args.journal)))
                for index, path in enumerate(paths):
                    ReviewInputs(paths[:index]).require_distinct(path)
        _reserve_control_paths(lifecycle_from_document(plan.get("review_lifecycle")), paths)


def _next_ready_output(document: dict[str, Any], directory: Path, output: dict[str, Any]) -> Path:
    """Check the generated receipt before creating even its parent directory."""
    generation = _required_int(cast("dict[str, Any]", output["journal"]), "event_count")
    identity = digest_json(output).removeprefix("sha256:")[:16]
    output_path = directory.resolve() / f"next-ready.{generation:06d}.{identity}.json"
    _reserve_control_paths(lifecycle_from_document(document["plan"].get("review_lifecycle")), (output_path,))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output["output_generation"] = generation
    output["output_path"] = str(output_path)
    return output_path


def _run_operation(document: dict[str, Any], args: argparse.Namespace) -> int:  # noqa: C901, PLR0912, PLR0911
    """Execute the selected protocol operation and return the CLI status, including incomplete certification."""
    _reserve_operation_paths(document, args)
    if args.operation == "prepare-validation-timing":
        return _prepare_validation_timing(document, args)
    if args.operation in {"persist-worker-payload", "review-worker-payload-write", "publish-worker-payload"}:
        return _run_worker_payload_operation(document, args)
    if args.operation in {"compile-independent-review", "compile-review", "compile-validation"}:
        if args.operation in {"compile-review", "compile-validation"}:
            payload = document.get("payload")
            schema_path = _review_payload_schema(document["dispatch"]) if args.operation == "compile-review" else VALIDATION_PAYLOAD_SCHEMA
            require_schema(payload, schema_path)
        if args.operation == "compile-review":
            content, metadata = compile_review(document)
        elif args.operation == "compile-validation":
            content, metadata = compile_validation(document)
        else:
            content, metadata = compile_independent_payload(document)
        if args.artifact.resolve() == args.metadata.resolve():
            msg = "compiled artifact and metadata require distinct output paths"
            raise ValueError(msg)
        with publish_files_once({args.artifact: content, args.metadata: _json_bytes(metadata)}, mode=0o600, description="immutable artifact"):
            pass
        _print_operation_result(
            args,
            args.metadata,
            {**metadata, "artifact_path": str(args.artifact), "metadata_path": str(args.metadata), "status": metadata["evidence"]["status"]},
        )
        return 0
    if args.operation == "journal-append":
        event = append_journal_event(args.journal, document, _journal_request_from_args(args))
        print(canonical_json(event))
        return 0
    if args.operation == "compile-node":
        output = _compile_node_from_files(document, args)
        _print_operation_result(args, args.output, output)
        return 0
    if args.operation in {"materialize-dispatches", "schedule-ready", "review-control"}:
        if args.operation == "materialize-dispatches":
            output = materialize_dispatches(document, operation_output_path=args.output, cli=args)
        elif args.operation == "review-control":
            output = review_control(document, args, operation_output_path=args.output)
        else:
            output = schedule_ready(document, args)
        _print_operation_result(args, args.output, output)
        return 0
    output = _json_operation_output(document, args)
    output_path = args.output
    if args.operation == "next-ready" and args.output_dir is not None:
        output_path = _next_ready_output(document, args.output_dir, output)
    _write_json_operation_result(args, output_path, output)
    _print_operation_result(args, output_path, output)
    return 2 if args.operation == "finalize-proof" and output["status"] != "complete" else 0


def _operation_input(document: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Extract and validate the operation-specific input, including scheduling arguments from the CLI."""
    operation_document = _operation_document(document, args.operation)
    if args.operation == "schedule-ready":
        if "lifecycle_input" in document and args.worker_capacity is None:
            msg = "bootstrap scheduling requires --worker-capacity <fresh-capacity.json>; signed plan identities stay in the retained bundle"
            raise ValueError(msg)
        if args.worker_capacity is not None:
            operation_document["worker_capacity"] = read_json_object(args.worker_capacity)
        if args.worker_requirements is not None:
            operation_document["worker_requirements"] = parse_json_value(args.worker_requirements.read_bytes())
        if args.artifact_store is not None:
            operation_document["artifact_store"] = str(args.artifact_store.resolve())
    require_schema_definition(operation_document, _RUNTIME_OPERATION_INPUT_SCHEMA, args.operation)
    return operation_document


def _usage_repository_root(document: dict[str, Any]) -> Path | None:
    """Use the plan's bound checkout, or the repository named by a standalone operation."""
    plan = document.get("plan")
    if isinstance(plan, dict):
        binding = lifecycle_from_document(plan.get("review_lifecycle")).run_control
        if binding is not None:
            return run_control_repository(binding)
    try:
        dispatch = _publication_dispatch(document) if "compiler_preflight" in document else document.get("dispatch")
    except FileNotFoundError:
        # Let publication diagnose the missing input after checking the payload schema.
        # An unbound ledger must stay outside every Git worktree.
        return None
    for source in (dispatch, document, document.get("new_capture")):
        if isinstance(source, dict) and "repository_root" in source:
            return Path(_required_text(source, "repository_root"))
    root = os.environ.get("REVIEW_GRAPH_REPOSITORY_ROOT", "")
    return Path(root) if root else None


def _handoff_diagnostics(error: Exception, document: object) -> dict[str, Any]:
    """Use the attempt recorded under the publication lock for every retained rejection."""
    attempt = getattr(error, "attempt", None)
    if attempt is not None:
        allowed = getattr(error, "retry_allowed", False)
    else:
        if not isinstance(error, SchemaValidationError):
            return {}
        attempt = document.get("handoff_attempt", 1) if isinstance(document, dict) else 1
        allowed = isinstance(attempt, int) and not isinstance(attempt, bool) and attempt == 1 and getattr(error, "retry_allowed", True)
    diagnostics = {"handoff_attempt": attempt, "maximum_handoff_attempts": 2, "retry_allowed": allowed}
    if not allowed and isinstance(document, dict) and document.get("mode") in ("audit", "independent-review"):
        diagnostics["next_action"] = "Stop. Preserve the rejected bytes and receipt. Report the blocker to the coordinator without resubmitting."
    return diagnostics


def main(argv: Sequence[str] | None = None) -> int:
    """Run one deterministic review-graph compiler operation."""
    args = _argument_parser().parse_args(argv)
    document: object = None
    try:
        require_coordinator_host()
        verify_current_snapshot()
        if binding := frozen_user_instruction():
            verified_user_instruction(binding["path"])
        document = read_json_object(args.input)
        operation_document = _operation_input(document, args)
        usage_ledger = os.environ.get("REVIEW_GRAPH_USAGE_LEDGER", "")
        if usage_ledger:
            return measure_call(
                lambda: _run_operation(operation_document, args),
                Path(usage_ledger),
                repository_root=_usage_repository_root(operation_document),
                stage=f"runtime:{args.operation}",
                scope_digest=usage_digest(operation_document),
            )
        return _run_operation(operation_document, args)
    except (ExecutableNotFoundError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, subprocess.SubprocessError) as error:
        notes = getattr(error, "__notes__", [])
        if isinstance(error, IsolationPublicationError):
            print(canonical_json(error.receipt), file=sys.stderr)
        elif isinstance(error, WorkerPayloadWriteError):
            review = error.artifact_write_review
            output = {
                "schema_version": 1,
                "status": "blocked",
                "error": "artifact-write-blocked",
                "message": str(error),
                "node_id": review["node_id"],
                "worker_payload_path": review["worker_payload_path"],
                "worker_payload_digest": review["payload_digest"],
                "worker_payload_byte_count": review["payload_byte_count"],
                "approval_identity": review["approval_identity"],
                "artifact_write_review_reference": error.review_reference,
                "artifact_write_review": review,
            }
            print(canonical_json(_worker_payload_cli_output(output, full_output=args.full_output)), file=sys.stderr)
        else:
            detail = (
                error.as_dict()
                if isinstance(error, SchemaValidationError)
                else {"status": "rejected", "message": f"review_graph_runtime: {format_exception_diagnostics(error)}"}
            )
            output = {
                **detail,
                **_handoff_diagnostics(error, document),
                **({"notes": notes} if notes else {}),
                "rejection": EvaluationRejection.from_exception(error).as_dict(),
            }
            print(canonical_json(output), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
