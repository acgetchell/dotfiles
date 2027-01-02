"""Deterministic planning checks for review-graph orchestration."""

__lazy_modules__ = ("review_graph_citations",)

import argparse
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from functools import lru_cache
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from capture_scope import MARKDOWN_SUFFIXES, _scope_data, captured_head_changes
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, run_command_bytes
from review_graph_citations import DoiInputs, DoiPlan, DoiRequest, ParsedBibliography
from review_graph_control import issue_run_control
from review_graph_coverage import coverage_reference, reused_dependency_paths, reused_paths
from review_graph_doi import require_captured_doi_inputs
from review_graph_executor import executor_permissions
from review_graph_frontmatter import frontmatter_text, parse_frontmatter
from review_graph_git import covers_captured_worktree, matches_branch_sides, require_complete_change_surface
from review_graph_handoffs import capture_request
from review_graph_integrity import MAX_NATIVE_IDENTIFIER_COUNT, MAX_NATIVE_IDENTIFIER_LENGTH, SHA256_DIGEST_RE, canonical_json, digest_bytes, digest_json
from review_graph_lifecycle import ControlReference, ReviewLifecycle, SourceRestart, lifecycle_from_document
from review_graph_path_inventory import captured_path_inventory, normalize_repository_path
from review_graph_provenance import (
    CONTEXT_READS_REFERENCE,
    INSPECTED_PATHS_POINTER,
    audit_input_reference,
    independent_context_line,
    metadata_transition_reference,
    review_scope_body,
    worker_payload_reference,
)
from review_graph_results import EvaluationRejection, object_records, parse_json_value, read_json_object
from review_graph_reuse import (
    AuditInputIdentity,
    AuditReuseTransition,
    MetadataTransition,
    ReviewSourceSnapshot,
    ScopedSourceChange,
    audit_inputs_document,
    metadata_states,
    source_snapshot,
    verify_reuse_inputs,
)
from review_graph_schema import load_schema, require_schema, valid_elapsed_duration
from review_graph_scope import CPP_SOURCE_SUFFIXES, excluded_paths, scope_exclusions
from review_graph_user_instruction import frozen_user_instruction, verified_user_instruction
from review_graph_validation_contracts import texts

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from review_graph_doi_gate import SoftwareDoiRecheck
    from review_graph_selection import CaptureSelection

_REQUIRED_CAPACITY_FIELDS = frozenset({"active_workers", "concurrent_worker_limit", "source"})
_OPTIONAL_CAPACITY_FIELDS = frozenset({"fresh_worker_creations_remaining", "lifecycle_semantics"})
_CAPACITY_FIELDS = _REQUIRED_CAPACITY_FIELDS | _OPTIONAL_CAPACITY_FIELDS
_CONTEXT_KEYS = frozenset(
    {
        "analysis",
        "content",
        "final_answer",
        "final_report",
        "finding",
        "findings",
        "message",
        "messages",
        "native_report",
        "output",
        "payload",
        "report",
        "reports",
        "result",
        "results",
    }
)

DEFAULT_TOTAL_FRESH_WORKER_BUDGET = 24
DEFAULT_RECOVERY_FINALIZATION_RESERVE = 1
EVIDENCE_SCHEMA_VERSION = 3
REPOSITORY_ROUTER_ID = "review-graph"
FINAL_SYNTHESIS_IDENTITY = ("repository-synthesis", "repository-production-review", "synthesis")
NATIVE_EVIDENCE_BLOCK_OPEN = f"<!-- review-graph-evidence-v{EVIDENCE_SCHEMA_VERSION}\n"
NATIVE_EVIDENCE_BLOCK_CLOSE = "\n-->"
MAX_NATIVE_RESULT_BYTES = 1_048_576
MAX_NATIVE_EVIDENCE_BLOCK_BYTES = 65_536
MAX_NATIVE_SECTION_BYTES = 65_536
VALIDATION_ARTIFACT_DIGEST_MODES = frozenset(
    {"bounded-directory-metadata-v3", "content-sha256-v1", "recursive-content-sha256-v2", "special-metadata-v1", "symlink-target-v1"}
)
_REVIEW_RESULT_SECTIONS = (
    "## Skill Loading",
    "## State Verification",
    "## Scope Inspected",
    "## Findings",
    "## Validation",
    "## Validation Requirements",
    "## Predecessor Coverage",
    "## Changes",
    "## Handoffs",
    "## Limitations",
    "## Machine Evidence",
)
_INDEPENDENT_RESULT_SECTIONS = (
    "## Scope Inspected",
    "## Findings",
    "## No-Finding Evidence",
    "## Routing Handoffs",
    "## Fingerprint Proof",
    "## Git State",
    "## Review Graph Envelope",
    "## Machine Evidence",
)
_VALIDATION_RESULT_SECTIONS = (
    "## Outcome Summary",
    "## Skill Loading",
    "## Validation Plan",
    "## State Verification",
    "## Requirements",
    "## Executions",
    "## Reused Evidence",
    "## Artifacts",
    "## Source And Git State",
    "## Validation Ledger Export",
    "## Limitations",
    "## Machine Evidence",
)
_COMMON_NATIVE_EVIDENCE_KEYS = frozenset(
    {
        "after_repository_state_fingerprint",
        "after_scope_fingerprint",
        "after_worktree_fingerprint",
        "artifact_id",
        "before_repository_state_fingerprint",
        "before_scope_fingerprint",
        "before_worktree_fingerprint",
        "evidence_id",
        "git_mutated",
        "mode",
        "node_id",
        "repository_state_fingerprint",
        "requirement_ids",
        "result_type",
        "schema_version",
        "scope_fingerprint",
        "skill_id",
        "source_mutated",
        "status",
        "worktree_fingerprint",
    }
)
_REVIEW_NATIVE_EVIDENCE_KEYS = _COMMON_NATIVE_EVIDENCE_KEYS | frozenset({"finding_ids", "predecessor_evidence_ids", "validation_requirement_ids"})
_INDEPENDENT_REVIEW_NATIVE_EVIDENCE_KEYS = _REVIEW_NATIVE_EVIDENCE_KEYS | frozenset({"change_target", "handoff_ids", "inspected_paths"})
_VALIDATION_NATIVE_EVIDENCE_KEYS = _COMMON_NATIVE_EVIDENCE_KEYS | frozenset({"command_identity_digest", "environment_digest", "validation_status"})
PRIORITY_ORDER = {"required-routing-synthesis": 0, "correctness-invariants": 1, "required-validation": 2, "supporting-quality": 3, "optional-hygiene": 4}
ROUTING_DISPOSITIONS = frozenset({"selected", "not-applicable", "exact-evidence-reused", "user-excluded", "budget-deferred", "capability-blocked", "failed"})
COMPLETION_BLOCKING_DISPOSITIONS = frozenset({"budget-deferred", "capability-blocked", "failed"})
ROUTING_TARGET_KINDS = frozenset({"router", "leaf", "synthesis", "independent"})
ROUTING_LAYERS = frozenset({"repository", "surface", "finalization"})
_CLASSIFIER_SURFACES = ("tooling", "cpp", "rust", "python", "documentation")
_SKILL_DOCUMENTATION_PATTERNS = ("**/skills/*/SKILL.md", "**/skills/*/references/**/*.md")
DEFAULT_SKILL_ROOT = Path(__file__).resolve().parents[2]
PLANNING_SCHEMA = Path(__file__).resolve().parents[1] / "references/schemas/planning-input.schema.json"
DEFAULT_ROUTING_CATALOG = Path(__file__).resolve().parents[1] / "references" / "routing-catalog.json"


@dataclass(frozen=True)
class Assessment:
    """One deterministic feasibility or reconciliation result."""

    feasible: bool
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class CapacityAssessment(Assessment):
    """Concurrent capacity and optional lifetime-capacity forecast."""

    fresh_worker_creations_remaining: int | None
    required_fresh_worker_creations: int
    free_concurrent_slots: int | None
    required_peak_workers: int
    full_plan_creation_capacity_guaranteed: bool | None


@dataclass(frozen=True)
class ExecutionProfileAssessment(Assessment):
    """Selected delivery profile before repository routing or graph planning."""

    profile: str
    reason: str
    isolated_requested: bool
    isolated_only: bool
    configured_worker_budget: int | None = None
    effective_worker_budget: int | None = None


@dataclass(frozen=True)
class PlanNode:
    """One bounded node in a sequential or dependency-driven schedule."""

    node_id: str
    elapsed_seconds: int
    predecessors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Require a whole nonnegative duration for either schedule mode."""
        if type(self.elapsed_seconds) is not int or self.elapsed_seconds < 0:
            msg = f"node {self.node_id} requires nonnegative integer elapsed seconds"
            raise ValueError(msg)


@dataclass(frozen=True)
class BudgetAssessment(Assessment):
    """Hard-deadline readiness without treating node caps as reservations."""

    critical_path_seconds: int
    coordinator_reserve_seconds: int
    validation_reserve_seconds: int
    fix_revalidation_reserve_seconds: int
    required_seconds: int
    overall_budget_seconds: int | None
    dispatch_window_seconds: int | None
    completion_guaranteed_with_caps: bool | None
    policy: str


@dataclass(frozen=True)
class TimeBudget:
    """Graph-wide hard deadline and explicit non-worker reserves."""

    overall_seconds: int | None
    coordinator_reserve_seconds: int
    validation_reserve_seconds: int
    fix_revalidation_reserve_seconds: int = 0
    sequential: bool = True

    def __post_init__(self) -> None:
        """Establish the deadline and reserves shared by planning and dispatch."""
        reserves = (self.coordinator_reserve_seconds, self.validation_reserve_seconds, self.fix_revalidation_reserve_seconds)
        amounts = reserves if self.overall_seconds is None else (*reserves, self.overall_seconds)
        if any(type(value) is not int or value < 0 for value in amounts):
            msg = "time budgets and reserves must be nonnegative integer seconds"
            raise ValueError(msg)
        if not isinstance(self.sequential, bool):
            msg = "sequential scheduling must be a boolean"
            raise TypeError(msg)


@dataclass(frozen=True)
class RoutingGuard:
    """Result of the narrow packaged-Python routing guard."""

    selected_skills: tuple[str, ...]
    packaging_signals: tuple[str, ...]
    added_python_build_portability: bool


@dataclass(frozen=True)
class RoutingCatalogEntry:
    """One canonical candidate owned by one routing authority."""

    catalog_id: str
    router_id: str
    rule_id: str
    layer: str
    surface: str
    skill_id: str
    skill_path: str
    target_kind: str
    default_priority: str
    synthesis_dependency: str | None
    required_static_references: tuple[str, ...] = ()
    path_patterns: tuple[str, ...] = ()
    classifier_guarded_path_patterns: tuple[tuple[str, tuple[str, ...]], ...] = ()
    semantic_triggers: tuple[str, ...] = ()
    excluded_path_patterns: tuple[str, ...] = ()
    requires_whole_repository_coverage: bool = False

    @property
    def direct_specialist(self) -> bool:
        """A surface reviewed by repository-level leaves without a separate router."""
        return self.router_id == REPOSITORY_ROUTER_ID and self.layer == "surface" and self.target_kind == "leaf"


@dataclass(frozen=True)
class RoutingDecision:
    """One exhaustive router disposition for one catalog candidate."""

    catalog_id: str
    requirement_id: str
    router_id: str
    rule_id: str
    skill_id: str
    skill_path: str
    disposition: str
    reason: str
    applicability_evidence: tuple[str, ...]
    review_surface: tuple[str, ...] = ()
    instruction_paths: tuple[str, ...] = ()
    static_references: tuple[str, ...] = ()
    validation_requirement_ids: tuple[str, ...] = ()
    synthesis_dependency: str | None = None
    priority: str | None = None
    owners: tuple[str, ...] = ()
    evidence_id: str | None = None


@dataclass(frozen=True)
class RoutingDiscovery:
    """One late applicability handoff emitted by an accepted worker."""

    handoff_id: str
    source_node_id: str
    catalog_id: str
    evidence: str


@dataclass(frozen=True)
class ReusedReviewEvidencePlan:
    """Planner-owned identity for one routed non-executable evidence record."""

    requirement_id: str
    evidence_id: str
    skill_id: str
    skill_path: str
    mode: str
    static_references: tuple[str, ...]
    skill_digest: str = ""
    reference_digests: tuple[tuple[str, str], ...] = ()
    change_target: str | None = None
    planned_paths: tuple[str, ...] = ()
    planned_path_line_bounds: tuple[tuple[str, int], ...] = ()

    def matches_review(self, review: ReviewEvidenceExpectation | ReviewEvidence) -> bool:
        """Match the routed skill and exact instruction digests against either side of the evidence."""
        return (self.mode, self.skill_id, self.skill_path, self.skill_digest, self.reference_digests) == (
            review.mode,
            review.skill_id,
            review.skill_path,
            review.skill_digest,
            review.reference_digests,
        )

    def matches_target(self, expectation: ReviewEvidenceExpectation) -> bool:
        """Independent reuse also binds the target and the planned line bounds."""
        return self.mode != "independent-review" or (self.change_target, self.planned_paths, self.planned_path_line_bounds) == (
            expectation.change_target,
            expectation.planned_paths,
            expectation.planned_path_line_bounds,
        )


@dataclass(frozen=True)
class RoutingLedgerAssessment(Assessment):
    """Syntactic and semantic closure proof for all consulted routers."""

    selected_requirement_ids: tuple[str, ...]
    exact_reused_review_evidence: tuple[tuple[str, str], ...]
    reused_review_identities: tuple[ReusedReviewEvidencePlan, ...]
    user_excluded_catalog_ids: tuple[str, ...]
    completion_blocking_catalog_ids: tuple[str, ...]
    consulted_routers: tuple[str, ...]
    catalog_closed: bool


@dataclass(frozen=True)
class ExecutionEpoch:
    """One per-root bounded slice of a complete required graph."""

    ordinal: int
    node_ids: tuple[str, ...]
    worker_budget: int
    recovery_finalization_reserve: int
    requires_fresh_root: bool


@dataclass(frozen=True)
class ExecutionLedger:
    """Lifecycle sets used by final graph reconciliation."""

    selected_nodes: tuple[str, ...]
    accepted_nodes: tuple[str, ...]
    blocked_after_execution: tuple[str, ...]
    blocked_before_execution: tuple[str, ...]
    invalidated_nodes: tuple[str, ...]
    worker_attempts: tuple[str, ...]
    workers_created: tuple[str, ...]
    worker_creation_failures: tuple[str, ...]
    skills_executed: tuple[str, ...]
    planned_validators: tuple[str, ...]
    executed_validators: tuple[str, ...]
    validators_not_run: tuple[str, ...]
    coordinator_executions: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewRequirement:
    """One declarative router selection before worker-node coalescing."""

    requirement_id: str
    skill_id: str
    skill_path: str
    router_id: str
    rule_id: str
    review_surface: tuple[str, ...]
    reason: str
    priority: str
    synthesis_dependency: str | None
    required: bool = False
    static_references: tuple[str, ...] = ()
    instruction_paths: tuple[str, ...] = ()
    validation_requirement_ids: tuple[str, ...] = ()
    owners: tuple[str, ...] = ()
    skill_digest: str = ""
    reference_digests: tuple[tuple[str, str], ...] = ()


type ArtifactStatusSource = tuple[Literal["isolated-output-directory"], None] | tuple[Literal["repository-rule"], str]


@dataclass(frozen=True)
class ValidationArtifact:
    """One path approved for validator output and its optional expected identity."""

    path: str
    kind: str
    repository_status: str
    status_source: str
    artifact_id: str | None = None
    artifact_digest: str | None = None
    artifact_digest_mode: str | None = None
    status_rule: str | None = None

    def __post_init__(self) -> None:
        """Bind ignored outputs to a positive Git rule and isolated outputs to their directory."""
        match self.repository_status, self.status_source, self.status_rule:
            case "outside-repository", "isolated-output-directory", None:
                return
            case "ignored", "repository-rule", str(rule) if re.fullmatch(r"(?:[^\0]*/)?\.gitignore:[1-9][0-9]*:[^!\0][^\0]*", rule):
                return
            case _:
                msg = f"artifact {self.path} has inconsistent repository-status provenance"
                raise ValueError(msg)


def _validate_coverage_product_pins(artifacts: object) -> None:
    """A declared coverage product can pin only the raw digest of its regular file."""
    if not isinstance(artifacts, tuple):
        msg = "allowed artifacts must be an immutable tuple"
        raise TypeError(msg)
    for artifact in artifacts:
        if not isinstance(artifact, ValidationArtifact):
            msg = "allowed artifacts require validation artifact declarations"
            raise TypeError(msg)
        if artifact.kind == "coverage-product" and artifact.artifact_digest_mode not in {None, "content-sha256-v1"}:
            msg = f"coverage-product {artifact.path} requires content-sha256-v1 for a pinned digest"
            raise ValueError(msg)


@dataclass(frozen=True)
class ValidationRequirement:
    """One declared validation need before compatible needs are coalesced."""

    requirement_id: str
    source_state: tuple[str, str, str]
    commands: tuple[str, ...]
    working_directories: tuple[str, ...]
    environment: str
    toolchain: str
    features: tuple[str, ...]
    platform: str
    artifact_owner: str
    mutation_lock: str
    request: str = "validate graph-dispatched requirements"
    requested_scope: str = "branch"
    capture_command: str = "capture_scope.py --mode branch"
    captured_paths: tuple[str, ...] = ()
    authority: str = "graph dispatch"
    selection_reason: str = "graph-dispatched validation requirement"
    mutation_classification: str = "non-mutating under validation-only"
    expected_evidence: str = "exact dispatched commands complete with recorded outcomes"
    elapsed_time_budget: str = "300s"
    dependency_policy: str = "stop-on-failure"
    meaningful_skips: tuple[str, ...] = ()
    execution_strategy: str = "sequential"
    independence_basis: str = "none"
    planning_blocker: str | None = None
    allowed_artifacts: tuple[ValidationArtifact, ...] = ()
    canonical_recipe: str | None = None
    evidence_id: str | None = None
    required: bool = True
    baseline: bool = False
    expected_workspace_effects: tuple[str, ...] = ()
    requires_isolation: bool = False
    isolation_root: str | None = None
    doi_plan: DoiPlan | None = None

    @property
    def execution_ids(self) -> tuple[str, ...]:
        """Receipt identities. A DOI job has no executable command."""
        return (self.doi_plan.operation_id,) if self.doi_plan else self.commands

    def __post_init__(self) -> None:
        """Check command bindings, provenance and artifacts on construction and replacement."""
        _check_requirement(self)


def _valid_requirement_plan(plan: object) -> bool:
    """Check a restored requirement's six planning fields and optional evidence ID."""
    return isinstance(plan, tuple) and len(plan) == 7 and all(isinstance(value, str) for value in plan[:6]) and (plan[6] is None or isinstance(plan[6], str))


@dataclass(frozen=True)
class ValidationUnit:
    """One fresh validator worker satisfying compatible requirements."""

    node_id: str
    requirement_ids: tuple[str, ...]
    source_state: tuple[str, str, str]
    commands: tuple[str, ...]
    working_directories: tuple[str, ...]
    environment: str
    toolchain: str
    features: tuple[str, ...]
    platform: str
    artifact_owner: str
    mutation_lock: str
    request: str
    requested_scope: str
    capture_command: str
    captured_paths: tuple[str, ...]
    requirement_plans: tuple[tuple[str, str, str, str, str, str, str | None], ...]
    dependency_policy: str
    meaningful_skips: tuple[str, ...]
    execution_strategy: str
    independence_basis: str
    planning_blocker: str | None
    allowed_artifacts: tuple[ValidationArtifact, ...]
    canonical_recipe: str | None
    evidence_ids: tuple[str, ...]
    required: bool
    baseline: bool
    requirement_requests: tuple[tuple[str, str], ...] = ()
    expected_workspace_effects: tuple[str, ...] = ()
    requires_isolation: bool = False
    isolation_root: str | None = None
    doi_plan: DoiPlan | None = None

    @property
    def execution_ids(self) -> tuple[str, ...]:
        """Receipt identities. A DOI job has no executable command."""
        return (self.doi_plan.operation_id,) if self.doi_plan else self.commands

    def __post_init__(self) -> None:
        """Check the execution flags, immutable requirement records, and coverage pins."""
        if any(type(flag) is not bool for flag in (self.required, self.baseline, self.requires_isolation)):
            msg = "validation unit required, baseline, and requires_isolation flags must be booleans"
            raise ValueError(msg)
        if self.dependency_policy not in ("stop-on-failure", "continue-independent") or self.execution_strategy not in ("sequential", "parallel-independent"):
            msg = "invalid validation dependency policy or execution strategy"
            raise ValueError(msg)
        if not isinstance(self.requirement_plans, tuple) or not all(map(_valid_requirement_plan, self.requirement_plans)):
            msg = "validation unit requirement_plans must contain six strings and an optional evidence ID"
            raise ValueError(msg)
        _validate_coverage_product_pins(self.allowed_artifacts)
        validation_operation(self.commands, self.working_directories, self.doi_plan, self.canonical_recipe)

    @property
    def needs_workspace_snapshots(self) -> bool:
        """Return whether verifying this unit requires before and after workspace snapshots."""
        return bool(self.allowed_artifacts or self.expected_workspace_effects or self.requires_isolation or self.isolation_root)


@dataclass(frozen=True)
class ValidationEvidenceMapping:
    """Map one declared requirement to its verifier and reusable evidence."""

    requirement_id: str
    validation_unit_id: str
    evidence_id: str | None


@dataclass(frozen=True)
class ValidationRequirementBinding:
    """Bind an immutable audit obligation to one unique planned requirement."""

    originating_evidence_id: str
    requirement_id: str
    requirement_digest: str
    planned_requirement_id: str


class ExecutionProfile(StrEnum):
    """Supported worker scheduling and isolation profiles."""

    GROUPED = "grouped"
    ISOLATED = "isolated"
    ISOLATED_ONLY = "isolated-only"
    MIXED = "mixed"

    @classmethod
    def parse(cls, value: object) -> ExecutionProfile:
        """Require a supported wire value when constructing or restoring a plan."""
        try:
            return cls(value)
        except ValueError as error:
            msg = "execution_profile must be exactly grouped, isolated, isolated-only, or mixed"
            raise ValueError(msg) from error


@dataclass(frozen=True)
class WorkerNode:
    """One actual fresh-worker node after routing and validator coalescing."""

    node_id: str
    skill_id: str
    skill_path: str
    mode: str
    priority: str
    required: bool
    requirement_ids: tuple[str, ...] = ()
    coverage: tuple[str, ...] = ()
    predecessors: tuple[str, ...] = ()
    synthesis_dependency: str | None = None
    router_ids: tuple[str, ...] = ()
    rule_ids: tuple[str, ...] = ()
    selection_reasons: tuple[str, ...] = ()
    owners: tuple[str, ...] = ()
    instruction_paths: tuple[str, ...] = ()
    static_references: tuple[str, ...] = ()
    change_target: str | None = None
    skill_digest: str = ""
    reference_digests: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class WorkerBudget:
    """Configured total fresh creations and protected reserve."""

    total: int = DEFAULT_TOTAL_FRESH_WORKER_BUDGET
    recovery_finalization_reserve: int = DEFAULT_RECOVERY_FINALIZATION_RESERVE

    def require_planning_capacity(self) -> None:
        """Reject invalid counts and reserves that leave no worker available."""
        if type(self.total) is not int or type(self.recovery_finalization_reserve) is not int:
            msg = "worker_budget and recovery_finalization_reserve must be integers"
            raise ValueError(msg)
        if self.total < 1 or self.recovery_finalization_reserve < 0:
            msg = "worker budget must be positive and recovery/finalization reserve nonnegative"
            raise ValueError(msg)
        if self.recovery_finalization_reserve >= self.total:
            msg = "recovery/finalization reserve must leave capacity for at least one worker"
            raise ValueError(msg)


@dataclass(frozen=True)
class ValidationExclusion:
    """Explicit user scope decision bound to an exact discovered requirement."""

    originating_evidence_id: str
    requirement_id: str
    requirement_digest: str
    reason: str


class _ValidationRecovery(TypedDict):
    """Persisted fields shared by admitted launch and execution recoveries."""

    node_id: str
    source_state: list[str]
    attempt_id: str
    failure_kind: str
    reason: str
    remedy: str
    environment: str
    permission_change: str
    previous_environment: str
    previous_plan_digest: str
    previous_journal_head: str
    preserved_files: list[dict[str, str]]
    executor_permissions: NotRequired[str]
    previous_features: NotRequired[list[str]]


class LaunchRecovery(_ValidationRecovery):
    """Retry a validator that never started its checks."""

    checks_started: Literal[False]
    prelaunch_denial: NotRequired[dict[str, str | bool]]
    build_directory_change: NotRequired[dict[str, Any]]
    build_directory_rule: NotRequired[str]
    retained_audits: NotRequired[dict[str, str]]


class ExecutionRecovery(_ValidationRecovery):
    """Retry a failed execution with the earlier evidence and observations retained."""

    checks_started: Literal[True]
    previous_evidence_id: str
    failure_evidence: dict[str, str]
    retry_authorized: NotRequired[Literal[True]]


type ValidationRecovery = LaunchRecovery | ExecutionRecovery


@dataclass(frozen=True)
class GraphPlan:
    """Complete required graph, partitioned only for isolated scheduling."""

    execution_profile: ExecutionProfile
    worker_budget: int
    recovery_finalization_reserve: int
    selected_review_requirements: tuple[str, ...]
    complete_node_count: int
    actual_worker_nodes: tuple[WorkerNode, ...]
    execution_epochs: tuple[ExecutionEpoch, ...]
    current_epoch_node_ids: tuple[str, ...]
    requires_continuation: bool
    coalesced_validation_units: tuple[ValidationUnit, ...]
    selected_validation_units: tuple[str, ...]
    synthesis_nodes: tuple[str, ...]
    requirement_to_node: tuple[tuple[str, str], ...]
    validation_evidence_mapping: tuple[ValidationEvidenceMapping, ...]
    captured_path_line_bounds: tuple[tuple[str, int], ...]
    routing_catalog_closed: bool
    consulted_routers: tuple[str, ...]
    routing_decisions: tuple[RoutingDecision, ...]
    exact_reused_review_evidence: tuple[tuple[str, str], ...]
    reused_review_identities: tuple[ReusedReviewEvidencePlan, ...]
    user_excluded_catalog_ids: tuple[str, ...]
    routing_completion_blockers: tuple[str, ...]
    dispatch_allowed: bool
    blockers: tuple[str, ...]
    capture_request: dict[str, Any] = field(default_factory=dict, kw_only=True)
    captured_path_inventory: dict[str, Any] = field(default_factory=dict, kw_only=True)
    captured_python_example_paths: tuple[str, ...] | None = field(default=None, kw_only=True)
    audit_reuse_transitions: tuple[AuditReuseTransition, ...] = ()
    reuse_source_snapshots: tuple[ReviewSourceSnapshot, ...] = ()
    validation_exclusions: tuple[ValidationExclusion, ...] = ()
    validation_requirement_bindings: tuple[ValidationRequirementBinding, ...] = field(default=(), kw_only=True)
    audit_delta_reviews: tuple[dict[str, Any], ...] = ()
    delivery_history: tuple[ControlReference, ...] = field(default=(), kw_only=True)
    validation_recoveries: tuple[ValidationRecovery, ...] = ()
    audit_replacements: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)
    audit_continuations: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)
    review_scope_exclusions: tuple[dict[str, str], ...] = field(default=(), kw_only=True)
    pre_review_validation_nodes: tuple[str, ...] = ()
    software_doi_rechecks: tuple[SoftwareDoiRecheck, ...] = field(default=(), kw_only=True)
    retained_review_paths: tuple[str, ...] = field(default=(), kw_only=True)
    commit_handoffs: tuple[MetadataTransition, ...] = ()
    review_lifecycle: ReviewLifecycle = field(default_factory=ReviewLifecycle)
    delivery_profile: str | None = None
    independent_review_after_audits: bool = False

    def __post_init__(self) -> None:
        """Unprofiled library plans retain their explicit scheduling policy."""
        if self.delivery_profile not in (None, "routine", "certification"):
            msg = "unknown review delivery profile"
            raise ValueError(msg)


@dataclass(frozen=True)
class FingerprintEvidence:
    """Expected and observed source identities for one worker report."""

    expected: tuple[str, str, str]
    before: tuple[str, str, str]
    after: tuple[str, str, str]
    metadata_transitions: tuple[MetadataTransition, ...] = ()

    def matches(self, observed: tuple[str, str, str]) -> bool:
        """Match an observed capture through an explicit content-equivalence proof."""
        states = metadata_states(self.expected, self.metadata_transitions)
        # Source edits end the old equivalence class. Historical accepted bytes
        # retain their original proof; new execution must observe current content.
        boundary = max((index + 1 for index, transition in enumerate(self.metadata_transitions) if isinstance(transition, ScopedSourceChange)), default=0)
        return observed in states[boundary:]


@dataclass(frozen=True)
class ReviewEvidenceExpectation:
    """Dispatch identity that one persisted review result must prove."""

    node_id: str
    requirement_ids: tuple[str, ...]
    skill_id: str
    mode: str
    skill_path: str
    skill_digest: str
    reference_digests: tuple[tuple[str, str], ...]
    source_state: tuple[str, str, str]
    execution_profile: str
    selection_reason: str
    authorization: str
    expected_after_state: tuple[str, str, str] | None = None
    source_mutation_allowed: bool = False
    predecessor_evidence_ids: tuple[str, ...] = ()
    change_target: str | None = None
    planned_paths: tuple[str, ...] = ()
    planned_path_line_bounds: tuple[tuple[str, int], ...] = ()
    audit_input_identity: AuditInputIdentity | None = None
    coverage_reuse: dict[str, Any] | None = None
    canonical_worker_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class ReviewEvidence:
    """Versioned proof envelope for one review skill execution."""

    schema_version: int
    evidence_id: str
    node_id: str
    requirement_ids: tuple[str, ...]
    skill_id: str
    mode: str
    skill_path: str
    skill_digest: str
    reference_digests: tuple[tuple[str, str], ...]
    fingerprints: FingerprintEvidence
    execution_profile: str
    execution_location: str
    worker_created: bool
    fresh_context: bool
    status: str
    finding_ids: tuple[str, ...]
    validation_requirement_ids: tuple[str, ...]
    handoff_ids: tuple[str, ...]
    raw_result_artifact_id: str
    raw_result_digest: str
    source_mutated: bool = False
    git_mutated: bool = False
    predecessor_evidence_ids: tuple[str, ...] = ()
    routing_discoveries: tuple[RoutingDiscovery, ...] = ()


@dataclass(frozen=True)
class PlannedEvidenceNode:
    """Exact executable node identity derived from an accepted graph plan."""

    node_id: str
    skill_id: str
    skill_path: str
    skill_digest: str
    reference_digests: tuple[tuple[str, str], ...]
    mode: str
    predecessors: tuple[str, ...]
    validation_unit_digest: str | None = None
    change_target: str | None = None
    planned_paths: tuple[str, ...] = ()
    planned_path_line_bounds: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class ValidationEvidenceExpectation:
    """Dispatch identity that one persisted validator result must prove."""

    node_id: str
    requirement_ids: tuple[str, ...]
    skill_path: str
    skill_digest: str
    reference_digests: tuple[tuple[str, str], ...]
    source_state: tuple[str, str, str]
    execution_profile: str
    execution_location: str
    validation_unit: ValidationUnit
    command_identity_digest: str = field(init=False)
    environment_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """Derive trusted identities from the exact validator dispatch."""
        object.__setattr__(self, "command_identity_digest", validation_command_identity_digest(self.validation_unit))
        object.__setattr__(self, "environment_digest", validation_environment_digest(self.validation_unit))


@dataclass(frozen=True)
class ValidationEvidence:
    """Versioned proof envelope for one review-validator result."""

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
    command_identity_digest: str
    environment_digest: str
    raw_result_artifact_id: str
    raw_result_digest: str
    source_mutated: bool = False
    git_mutated: bool = False


@dataclass(frozen=True)
class EvidenceAssessment(Assessment):
    """Structural acceptance plus whether evidence completes its requirements."""

    satisfies_requirements: bool


@dataclass(frozen=True)
class RepositoryReviewProof:
    """Deterministic final mapping from applicable requirements to evidence."""

    schema_version: int
    proof_id: str
    plan_digest: str
    source_state: tuple[str, str, str]
    planned_node_evidence: tuple[tuple[str, str], ...]
    required_review_requirement_ids: tuple[str, ...]
    review_requirement_evidence: tuple[tuple[str, str], ...]
    exact_reused_review_evidence: tuple[tuple[str, str], ...]
    accepted_review_evidence_ids: tuple[str, ...]
    required_validation_requirement_ids: tuple[str, ...]
    validation_requirement_evidence: tuple[tuple[str, str], ...]
    accepted_validation_evidence_ids: tuple[str, ...]
    stale_evidence_ids: tuple[str, ...]
    unresolved_handoff_ids: tuple[str, ...]
    final_synthesis_evidence_id: str
    artifact_manifest_id: str
    artifact_manifest_digest: str
    verifier_id: str
    resolved_handoff_ids: tuple[str, ...] = ()
    routing_discoveries: tuple[RoutingDiscovery, ...] = ()


@dataclass(frozen=True)
class RepositoryReviewProofExpectation:
    """Trusted proof identity derived from one accepted graph plan."""

    plan: GraphPlan
    source_state: tuple[str, str, str]
    plan_digest: str = field(init=False)
    required_review_requirement_ids: tuple[str, ...] = field(init=False)
    review_requirement_nodes: tuple[tuple[str, str], ...] = field(init=False)
    exact_reused_review_evidence: tuple[tuple[str, str], ...] = field(init=False)
    reused_review_identities: tuple[ReusedReviewEvidencePlan, ...] = field(init=False)
    required_validation_requirement_ids: tuple[str, ...] = field(init=False)
    validation_requirement_nodes: tuple[tuple[str, str], ...] = field(init=False)
    planned_evidence_nodes: tuple[PlannedEvidenceNode, ...] = field(init=False)
    final_synthesis_identity: tuple[str, str, str] = field(init=False)

    def __post_init__(self) -> None:  # noqa: C901, PLR0912, PLR0915
        """Derive every trusted field from the exact accepted graph plan."""
        if not isinstance(self.plan, GraphPlan) or not self.plan.dispatch_allowed:
            msg = "repository review proof expectation requires an accepted graph plan"
            raise ValueError(msg)
        if len(self.source_state) != 3 or any(not _nonempty_text(value) for value in self.source_state):
            msg = "repository review proof expectation requires three source fingerprints"
            raise ValueError(msg)
        if self.plan.complete_node_count != len(self.plan.actual_worker_nodes):
            msg = "repository review proof expectation requires the complete executable graph"
            raise ValueError(msg)
        _validate_unique_ids((node.node_id for node in self.plan.actual_worker_nodes), label="planned evidence node")
        allowed_modes = {"audit", "independent-review", "synthesis", "validation"}
        invalid_modes = sorted({node.mode for node in self.plan.actual_worker_nodes} - allowed_modes)
        if invalid_modes:
            msg = "repository review proof expectation contains transition-only or unsupported executable node modes: " + ", ".join(invalid_modes)
            raise ValueError(msg)
        invalid_validators = tuple(
            node.node_id for node in self.plan.actual_worker_nodes if (node.mode == "validation") != (node.skill_id == "review-validator")
        )
        if invalid_validators:
            msg = "repository review proof expectation has invalid validation node identities: " + ", ".join(invalid_validators)
            raise ValueError(msg)
        invalid_provenance = tuple(
            node.node_id
            for node in self.plan.actual_worker_nodes
            if not _nonempty_text(node.skill_digest)
            or tuple(path for path, _ in node.reference_digests) != node.static_references
            or any(not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in node.reference_digests)
        )
        if invalid_provenance:
            msg = "repository review proof expectation lacks planner-owned skill/reference provenance: " + ", ".join(invalid_provenance)
            raise ValueError(msg)
        validation_units = {unit.node_id: unit for unit in self.plan.coalesced_validation_units}
        planned_validator_ids = {node.node_id for node in self.plan.actual_worker_nodes if node.mode == "validation"}
        if set(validation_units) != planned_validator_ids:
            msg = "repository review proof expectation validation nodes do not match exact coalesced units"
            raise ValueError(msg)
        final_synthesis_nodes = tuple(
            node
            for node in self.plan.actual_worker_nodes
            if node.skill_id == FINAL_SYNTHESIS_IDENTITY[1] and node.mode == FINAL_SYNTHESIS_IDENTITY[2] and node.node_id in self.plan.synthesis_nodes
        )
        if len(final_synthesis_nodes) != 1:
            msg = "repository review proof expectation requires exactly one planner-derived repository synthesis node"
            raise ValueError(msg)
        final_synthesis_identity = (final_synthesis_nodes[0].node_id, final_synthesis_nodes[0].skill_id, final_synthesis_nodes[0].mode)
        reused_mapping = self.plan.exact_reused_review_evidence
        reused_identities = self.plan.reused_review_identities
        if any(not _nonempty_text(requirement_id) or not _nonempty_text(evidence_id) for requirement_id, evidence_id in reused_mapping):
            msg = "repository review proof expectation has invalid exact-reuse mappings"
            raise ValueError(msg)
        if _duplicate_values(tuple(requirement_id for requirement_id, _ in reused_mapping)):
            msg = "repository review proof expectation maps an exactly reused requirement more than once"
            raise ValueError(msg)
        identity_mapping = tuple((item.requirement_id, item.evidence_id) for item in reused_identities)
        if identity_mapping != reused_mapping:
            msg = "repository review proof expectation exact-reuse identities do not match the routed evidence mapping"
            raise ValueError(msg)
        transitions = self.plan.audit_reuse_transitions
        if len({item.evidence_id for item in transitions}) != len(transitions) or any(
            item.evidence_id not in {evidence_id for _, evidence_id in reused_mapping} or item.target_state != self.source_state for item in transitions
        ):
            msg = "audit reuse transitions must uniquely match current non-executable reuse identities"
            raise ValueError(msg)
        if any(
            not _nonempty_text(item.skill_id)
            or not _nonempty_text(item.skill_path)
            or not _nonempty_text(item.skill_digest)
            or tuple(path for path, _ in item.reference_digests) != item.static_references
            or any(not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in item.reference_digests)
            for item in reused_identities
        ):
            msg = "repository review proof expectation has invalid exact-reuse skill identities"
            raise ValueError(msg)
        invalid_reuse_modes = tuple(item.requirement_id for item in reused_identities if item.mode not in {"audit", "independent-review"})
        if invalid_reuse_modes:
            msg = "repository review proof expectation has invalid exact-reuse modes: " + ", ".join(invalid_reuse_modes)
            raise ValueError(msg)
        line_bounds = dict(self.plan.captured_path_line_bounds)
        invalid_independent_bounds = tuple(
            node.node_id
            for node in self.plan.actual_worker_nodes
            if node.mode == "independent-review" and any(path not in line_bounds for path in node.coverage)
        )
        if invalid_independent_bounds:
            msg = "repository review proof expectation lacks trusted line bounds for independent nodes: " + ", ".join(invalid_independent_bounds)
            raise ValueError(msg)
        invalid_reuse_bounds = tuple(
            item.requirement_id
            for item in reused_identities
            if item.mode == "independent-review"
            and (
                any(path not in line_bounds for path in item.planned_paths)
                or item.planned_path_line_bounds != tuple((path, line_bounds[path]) for path in item.planned_paths)
            )
        )
        if invalid_reuse_bounds:
            msg = "repository review proof expectation has invalid independent exact-reuse line bounds: " + ", ".join(invalid_reuse_bounds)
            raise ValueError(msg)
        planned_requirement_ids = {requirement_id for requirement_id, _ in self.plan.requirement_to_node}
        executable_reuse = sorted(planned_requirement_ids & {requirement_id for requirement_id, _ in reused_mapping})
        if executable_reuse:
            msg = "exactly reused review requirements cannot have executable nodes: " + ", ".join(executable_reuse)
            raise ValueError(msg)
        required_review_ids = tuple(
            sorted({*self.plan.selected_review_requirements, *(requirement_id for requirement_id, _ in self.plan.exact_reused_review_evidence)})
        )
        required_validation_ids = tuple(
            sorted(requirement_id for unit in self.plan.coalesced_validation_units if unit.required or unit.baseline for requirement_id in unit.requirement_ids)
        )
        object.__setattr__(self, "plan_digest", graph_plan_digest(self.plan))
        object.__setattr__(self, "required_review_requirement_ids", required_review_ids)
        object.__setattr__(
            self,
            "review_requirement_nodes",
            tuple(sorted((requirement_id, node_id) for requirement_id, node_id in self.plan.requirement_to_node if requirement_id in required_review_ids)),
        )
        object.__setattr__(self, "exact_reused_review_evidence", self.plan.exact_reused_review_evidence)
        object.__setattr__(self, "reused_review_identities", self.plan.reused_review_identities)
        object.__setattr__(self, "required_validation_requirement_ids", required_validation_ids)
        object.__setattr__(
            self,
            "validation_requirement_nodes",
            tuple(
                sorted(
                    (mapping.requirement_id, mapping.validation_unit_id)
                    for mapping in self.plan.validation_evidence_mapping
                    if mapping.requirement_id in required_validation_ids
                )
            ),
        )
        object.__setattr__(
            self,
            "planned_evidence_nodes",
            tuple(
                PlannedEvidenceNode(
                    node_id=node.node_id,
                    skill_id=node.skill_id,
                    skill_path=node.skill_path,
                    skill_digest=node.skill_digest,
                    reference_digests=node.reference_digests,
                    mode=node.mode,
                    predecessors=node.predecessors,
                    validation_unit_digest=(digest_json(asdict(validation_units[node.node_id])) if node.mode == "validation" else None),
                    change_target=node.change_target,
                    planned_paths=node.coverage if node.mode in {"fix", "independent-review"} else (),
                    planned_path_line_bounds=(tuple((path, line_bounds[path]) for path in node.coverage) if node.mode == "independent-review" else ()),
                )
                for node in self.plan.actual_worker_nodes
            ),
        )
        object.__setattr__(self, "final_synthesis_identity", final_synthesis_identity)


@dataclass(frozen=True)
class EvidenceBundleAssessment(Assessment):
    """Typed result of verifying one complete repository evidence bundle."""

    proof_id: str
    plan_digest: str
    source_state: tuple[str, str, str]


@dataclass(frozen=True)
class ArtifactManifestEntry:
    """One accepted evidence artifact and its canonical entry digest."""

    evidence_id: str
    artifact_id: str
    artifact_digest: str
    entry_digest: str


@dataclass(frozen=True)
class ArtifactManifest:
    """Typed, independently digestible inventory of accepted result artifacts."""

    schema_version: int
    manifest_id: str
    verifier_id: str
    entries: tuple[ArtifactManifestEntry, ...]
    manifest_digest: str


@dataclass(frozen=True)
class ArtifactPayload:
    """Raw accepted result bytes supplied to the trusted verifier boundary."""

    artifact_id: str
    content: bytes


@dataclass(frozen=True)
class TrustedArtifactVerifier:
    """Verifier identity supplied by the trusted orchestration boundary."""

    verifier_id: str
    digest_algorithm: str
    artifacts: tuple[ArtifactPayload, ...]


@dataclass(frozen=True)
class ResumeNode:
    """One detailed worker commitment preserved for resumption."""

    node_id: str
    skill_id: str
    skill_path: str
    mode: str
    requirement_ids: tuple[str, ...]
    priority: str
    predecessors: tuple[str, ...]
    coverage: tuple[str, ...]
    router_ids: tuple[str, ...]
    rule_ids: tuple[str, ...]
    selection_reasons: tuple[str, ...]
    owners: tuple[str, ...]
    instruction_paths: tuple[str, ...]
    static_references: tuple[str, ...]


@dataclass(frozen=True)
class ResumeManifest:
    """Exact remaining work after dispatch halts."""

    reason: str
    source_state: tuple[str, str, str]
    undispatched_nodes: tuple[ResumeNode, ...]
    unaccepted_nodes: tuple[ResumeNode, ...]
    outstanding_validation_mappings: tuple[ValidationEvidenceMapping, ...]
    accepted_nonexecution_catalog_ids: tuple[str, ...]
    journal_location: str | None
    dispatch_halted: bool
    fresh_root_task_may_be_required: bool
    complete_node_count: int
    execution_epochs: tuple[ExecutionEpoch, ...]
    current_epoch_ordinal: int | None
    routing_catalog_closed: bool
    unresolved_handoff_ids: tuple[str, ...]
    routing_revalidation_required: bool


@dataclass(frozen=True)
class CompletionEvidence:
    """Evidence required for a complete repository review graph."""

    required_requirement_ids: tuple[str, ...]
    completed_requirement_ids: tuple[str, ...]
    required_documentation_ids: tuple[str, ...]
    completed_documentation_ids: tuple[str, ...]
    required_validation_node_ids: tuple[str, ...]
    accepted_validation_node_ids: tuple[str, ...]
    required_synthesis_node_ids: tuple[str, ...]
    accepted_synthesis_node_ids: tuple[str, ...]
    unaccepted_node_ids: tuple[str, ...]
    undispatched_node_ids: tuple[str, ...]
    fingerprints_matched: bool
    execution_profile: str
    isolation_failures: tuple[str, ...]
    final_report_synthesized: bool
    findings_deduplicated: bool
    repository_review_expectation: RepositoryReviewProofExpectation
    repository_review_proof: RepositoryReviewProof
    review_records: tuple[tuple[ReviewEvidenceExpectation, ReviewEvidence], ...]
    validation_records: tuple[tuple[ValidationEvidenceExpectation, ValidationEvidence], ...]
    artifact_manifest: ArtifactManifest
    trusted_artifact_verifier: TrustedArtifactVerifier
    exact_reused_requirement_ids: tuple[str, ...] = ()
    completion_blocking_omission_ids: tuple[str, ...] = ()
    routing_catalog_closed: bool = True
    unresolved_handoff_ids: tuple[str, ...] = ()
    routing_revalidated_after_changes: bool = True
    independent_review_required: bool = False
    independent_review_accepted: bool = False


@dataclass(frozen=True)
class MigrationTrial:
    """One chronological forward trial for isolated-profile promotion."""

    trial_id: str
    mode: str
    expected_applicable_skill_ids: tuple[str, ...]
    observed_applicable_skill_ids: tuple[str, ...]
    unexpected_skill_ids: tuple[str, ...]
    expected_canonical_finding_ids: tuple[str, ...]
    observed_canonical_finding_ids: tuple[str, ...]
    nodes_reconciled: bool
    validation_complete: bool
    synthesis_complete: bool
    fingerprints_matched: bool
    report_complete: bool
    accepted: bool
    recovery_completed: bool = False
    multi_epoch_completed: bool = False
    runtime_artifact_id: str | None = None
    runtime_artifact_verified: bool = False
    runtime_artifact_verifier: str | None = None
    workers_created: int = 0
    grouped_fallback_completed: bool = False
    worker_creation_failure_forced: bool = False
    worker_skill_load_or_execution_failure_forced: bool = False


@dataclass(frozen=True)
class CreationFailure:
    """Inputs needed to stop dispatch and produce a detailed resume manifest."""

    planned_nodes: tuple[WorkerNode, ...]
    accepted_node_ids: tuple[str, ...]
    failed_node_id: str
    unaccepted_node_ids: tuple[str, ...]
    source_state: tuple[str, str, str]
    validation_mappings: tuple[ValidationEvidenceMapping, ...] = ()
    accepted_nonexecution_catalog_ids: tuple[str, ...] = ()
    journal_location: str | None = None
    execution_epochs: tuple[ExecutionEpoch, ...] = ()
    current_epoch_ordinal: int | None = None
    routing_catalog_closed: bool = False
    unresolved_handoff_ids: tuple[str, ...] = ()
    routing_revalidation_required: bool = False


def _priority_rank(priority: str) -> int:
    """Return a stable priority rank and reject undeclared classes."""
    try:
        return PRIORITY_ORDER[priority]
    except KeyError as error:
        msg = f"unknown graph priority: {priority}"
        raise ValueError(msg) from error


def _validate_unique_ids(items: Iterable[str], *, label: str) -> None:
    """Consume the iterable once and reject empty or repeated IDs within the labeled group."""
    values = tuple(items)
    if len(values) != len(set(values)):
        msg = f"{label} IDs must be unique"
        raise ValueError(msg)
    if any(not value for value in values):
        msg = f"{label} IDs must be nonempty"
        raise ValueError(msg)


def _path_is_within(path: Path, roots: Sequence[Path]) -> bool:
    """Check whether the supplied path equals or descends from any supplied root."""
    return any(path == root or root in path.parents for root in roots)


def _resolve_skill_root_path(raw_path: str, skill_roots: Sequence[Path]) -> Path:
    """Resolve a skill file within the approved roots and reject ambiguous relative references."""
    roots = tuple(root.resolve() for root in skill_roots)
    if not roots:
        msg = "at least one approved skill root is required"
        raise ValueError(msg)
    if raw_path.startswith("$SKILLS_ROOT/"):
        suffix = raw_path.removeprefix("$SKILLS_ROOT/")
        candidates = tuple((root / suffix).resolve() for root in roots if (root / suffix).exists())
        if len(candidates) != 1:
            msg = f"skill-root token must resolve to exactly one existing path: {raw_path}"
            raise ValueError(msg)
        resolved = candidates[0]
    else:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            candidates = tuple((root / candidate).resolve() for root in roots if (root / candidate).exists())
            if len(candidates) != 1:
                msg = f"relative skill path must resolve to exactly one existing path: {raw_path}"
                raise ValueError(msg)
            resolved = candidates[0]
    if not resolved.is_file() or not _path_is_within(resolved, roots):
        msg = f"skill path is missing or outside approved roots: {raw_path}"
        raise ValueError(msg)
    return resolved


@lru_cache(maxsize=256)
def _frontmatter_skill_name(header: str) -> str:
    """Cache the immutable name by exact YAML text so file edits take effect immediately."""
    frontmatter, diagnostic = parse_frontmatter(header)
    if frontmatter is None:
        raise ValueError(diagnostic)
    return _text_field(frontmatter, "name")


def _resolve_checked_skill_path(raw_path: str, skill_id: str, skill_roots: Sequence[Path]) -> Path:
    """Require the resolved file's top-level YAML name to match the catalog skill ID."""
    resolved = _resolve_skill_root_path(raw_path, skill_roots)
    header, diagnostic = frontmatter_text(resolved.read_text(encoding="utf-8"))
    if header is None:
        raise ValueError(f"{resolved}: {diagnostic}")
    actual_name = _frontmatter_skill_name(header)
    if actual_name != skill_id:
        msg = f"skill/path mismatch: {skill_id} != {actual_name} at {resolved}"
        raise ValueError(msg)
    return resolved


def _catalog_path_patterns(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """Preserve pattern order and return an empty tuple when the optional catalog field is absent."""
    patterns = raw.get(key, [])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) or not pattern for pattern in patterns):
        msg = f"{key} must be an array of non-empty path patterns"
        raise ValueError(msg)
    return tuple(str(pattern) for pattern in patterns)


def _catalog_patterns(raw: Mapping[str, Any], groups: Mapping[str, Any], *, excluded: bool = False) -> tuple[str, ...]:
    """Expand shared globs before applying the existing per-scope routing rules."""
    prefix = "excluded_" if excluded else ""
    patterns: list[str] = []
    for group in _catalog_path_patterns(raw, f"{prefix}path_groups"):
        if not (shared := _catalog_path_patterns(groups, group)):
            msg = f"unknown or empty routing path group: {group}"
            raise ValueError(msg)
        patterns.extend(shared)
    return tuple(dict.fromkeys((*patterns, *_catalog_path_patterns(raw, f"{prefix}path_patterns"))))


def _text_field(raw: Mapping[str, Any], key: str) -> str:
    """Read a required nonblank string without altering its whitespace."""
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        msg = f"{key} must be a nonblank string"
        raise ValueError(msg)
    return value


def required_routing_texts(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """Read one or more nonblank routing statements from a document or saved plan."""
    values = texts(raw.get(key), key)
    if not values:
        msg = f"{key} must contain at least one nonblank string"
        raise ValueError(msg)
    return values


def is_whole_repository(document: Mapping[str, Any]) -> bool:
    """Identify an unrestricted baseline or release-readiness capture."""
    return document.get("capture_mode", document.get("scope_mode")) in {"baseline", "release-readiness"} and not document.get("requested_paths")


def _guarded_patterns(raw: Mapping[str, Any]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validate patterns conditional on an existing repository classifier."""
    guards = raw.get("classifier_guarded_path_patterns", [])
    if not isinstance(guards, list) or any(not isinstance(item, Mapping) for item in guards):
        msg = "classifier_guarded_path_patterns must be an array of classifier-surface/path-pattern objects"
        raise TypeError(msg)
    result: list[tuple[str, tuple[str, ...]]] = []
    for item in guards:
        surface = item.get("classifier_surface")
        patterns = _catalog_path_patterns(item, "path_patterns")
        if not isinstance(surface, str) or surface not in _CLASSIFIER_SURFACES or not patterns:
            msg = "classifier-guarded catalog patterns require a known classifier_surface and non-empty path_patterns"
            raise ValueError(msg)
        result.append((surface, patterns))
    return tuple(result)


def load_routing_catalog(path: Path, *, skill_roots: Sequence[Path] = (DEFAULT_SKILL_ROOT,), whole_repository: bool = False) -> tuple[RoutingCatalogEntry, ...]:
    """Load and validate the portable machine-readable routing catalog."""
    document = parse_json_value(path.read_bytes())
    if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] != 1 or not isinstance(document.get("entries"), list):
        msg = "routing catalog must be an object with version 1 and an entries list"
        raise ValueError(msg)
    groups = document.get("path_groups", {})
    if not isinstance(groups, dict):
        msg = "routing path_groups must be an object"
        raise TypeError(msg)
    entries: list[RoutingCatalogEntry] = []
    for raw in document["entries"]:
        if not isinstance(raw, Mapping):
            msg = "routing catalog entries must be objects"
            raise TypeError(msg)
        skill_id = _text_field(raw, "skill_id")
        skill_path = _resolve_checked_skill_path(_text_field(raw, "skill_path"), skill_id, skill_roots)
        patterns = _catalog_patterns(raw, groups)
        whole_repo_patterns = _catalog_path_patterns(raw, "whole_repository_path_patterns")
        entry = RoutingCatalogEntry(
            catalog_id=_text_field(raw, "catalog_id"),
            router_id=_text_field(raw, "router_id"),
            rule_id=_text_field(raw, "rule_id"),
            layer=_text_field(raw, "layer"),
            surface=_text_field(raw, "surface"),
            skill_id=skill_id,
            skill_path=str(skill_path),
            target_kind=_text_field(raw, "target_kind"),
            default_priority=_text_field(raw, "default_priority"),
            synthesis_dependency=(_text_field(raw, "synthesis_dependency") if raw.get("synthesis_dependency") is not None else None),
            required_static_references=tuple(str(_resolve_skill_root_path(item, skill_roots)) for item in _tuple_field(raw, "required_static_references")),
            path_patterns=whole_repo_patterns if whole_repository and whole_repo_patterns else patterns,
            classifier_guarded_path_patterns=_guarded_patterns(raw),
            semantic_triggers=required_routing_texts(raw, "semantic_triggers"),
            excluded_path_patterns=_catalog_patterns(raw, groups, excluded=True),
            requires_whole_repository_coverage=_boolean_field(raw, "requires_whole_repository_coverage", default=False),
        )
        if entry.layer not in ROUTING_LAYERS:
            msg = f"unknown routing layer for {entry.catalog_id}: {entry.layer}"
            raise ValueError(msg)
        if entry.target_kind not in ROUTING_TARGET_KINDS:
            msg = f"unknown routing target kind for {entry.catalog_id}: {entry.target_kind}"
            raise ValueError(msg)
        if entry.requires_whole_repository_coverage and (entry.target_kind != "leaf" or not (whole_repo_patterns or patterns)):
            msg = f"{entry.catalog_id} requires_whole_repository_coverage needs a leaf with path patterns"
            raise ValueError(msg)
        _priority_rank(entry.default_priority)
        entries.append(entry)
    _validate_unique_ids((entry.catalog_id for entry in entries), label="routing catalog")
    return tuple(entries)


def _decision_matches_entry(decision: RoutingDecision, entry: RoutingCatalogEntry) -> tuple[str, ...]:  # noqa: C901, PLR0912
    """Collect conflicts between a routing decision, its catalog identity, and the evidence its disposition requires."""
    blockers: list[str] = []
    for actual, expected, label in (
        (decision.router_id, entry.router_id, "router"),
        (decision.rule_id, entry.rule_id, "rule"),
        (decision.skill_id, entry.skill_id, "skill"),
        (decision.skill_path, entry.skill_path, "skill path"),
    ):
        if actual != expected:
            blockers.append(f"{decision.catalog_id} {label} mismatch: expected {expected}, got {actual}")
    if decision.disposition not in ROUTING_DISPOSITIONS:
        blockers.append(f"{decision.catalog_id} has unknown disposition {decision.disposition}")
    if not decision.reason or not decision.applicability_evidence:
        blockers.append(f"{decision.catalog_id} needs a reason and applicability evidence")
    if decision.disposition == "selected" and not decision.review_surface and entry.target_kind in {"leaf", "independent"}:
        blockers.append(f"{decision.catalog_id} selected a worker without an exact review surface")
    if decision.disposition == "selected" and entry.target_kind in {"leaf", "independent"} and not decision.owners:
        blockers.append(f"{decision.catalog_id} selected a worker without an owner")
    if decision.disposition == "exact-evidence-reused" and (not isinstance(decision.evidence_id, str) or not decision.evidence_id.strip()):
        blockers.append(f"{decision.catalog_id} claims exact evidence reuse without an evidence ID")
    if decision.disposition == "exact-evidence-reused" and entry.target_kind in {"leaf", "independent"} and not decision.review_surface:
        blockers.append(f"{decision.catalog_id} claims exact evidence reuse without an exact review surface")
    if entry.target_kind in {"router", "synthesis"} and decision.disposition == "exact-evidence-reused":
        blockers.append(f"{decision.catalog_id} cannot reuse evidence for a router or synthesis decision")
    missing_references = sorted(set(entry.required_static_references) - set(decision.static_references))
    if decision.disposition in {"selected", "exact-evidence-reused"} and missing_references:
        blockers.append(f"{decision.catalog_id} omitted required static references: {', '.join(missing_references)}")
    expected_synthesis = entry.synthesis_dependency
    if decision.disposition in {"selected", "exact-evidence-reused"} and expected_synthesis is not None and decision.synthesis_dependency != expected_synthesis:
        blockers.append(f"{decision.catalog_id} must depend on synthesis {expected_synthesis}")
    if decision.priority is not None:
        _priority_rank(decision.priority)
    invalid_paths = [path for path in (*decision.instruction_paths, *decision.static_references) if not Path(path).is_absolute() or not Path(path).is_file()]
    if decision.disposition == "selected" and invalid_paths:
        blockers.append(f"{decision.catalog_id} has missing or non-absolute instruction/reference paths: {', '.join(invalid_paths)}")
    return tuple(blockers)


def validate_routing_ledger(  # noqa: C901
    catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision], *, consulted_routers: Sequence[str]
) -> RoutingLedgerAssessment:
    """Require a total disposition ledger for every consulted routing catalog."""
    consulted = tuple(dict.fromkeys(consulted_routers))
    active_entries = {entry.catalog_id: entry for entry in catalog if entry.router_id in consulted}
    decision_ids = tuple(item.catalog_id for item in decisions)
    blockers: list[str] = []
    if REPOSITORY_ROUTER_ID not in consulted:
        blockers.append(f"routing ledger must consult {REPOSITORY_ROUTER_ID} before catalog closure")
    if len(decision_ids) != len(set(decision_ids)):
        blockers.append("routing decisions must contain each catalog ID exactly once")
    unknown = sorted(set(decision_ids) - set(active_entries))
    missing = sorted(set(active_entries) - set(decision_ids))
    if unknown:
        blockers.append("routing decisions reference unconsulted or unknown catalog IDs: " + ", ".join(unknown))
    if missing:
        blockers.append("routing ledger omitted catalog IDs: " + ", ".join(missing))
    decisions_by_id = {item.catalog_id: item for item in decisions}
    for catalog_id in sorted(set(active_entries) & set(decisions_by_id)):
        blockers.extend(_decision_matches_entry(decisions_by_id[catalog_id], active_entries[catalog_id]))

    selected_router_ids = {
        entry.skill_id
        for catalog_id, entry in active_entries.items()
        if entry.target_kind == "router" and decisions_by_id.get(catalog_id) is not None and decisions_by_id[catalog_id].disposition == "selected"
    }
    missing_router_handoffs = sorted(selected_router_ids - set(consulted))
    if missing_router_handoffs:
        blockers.append("selected surface routers were not consulted: " + ", ".join(missing_router_handoffs))
    orphan_surface_routers = sorted(set(consulted) - {REPOSITORY_ROUTER_ID} - selected_router_ids)
    if orphan_surface_routers:
        blockers.append("surface routers lack a selected repository route: " + ", ".join(orphan_surface_routers))
    missing_synthesis_routes = sorted(
        entry.catalog_id
        for entry in active_entries.values()
        if entry.target_kind == "synthesis" and (decisions_by_id.get(entry.catalog_id) is None or decisions_by_id[entry.catalog_id].disposition != "selected")
    )
    if missing_synthesis_routes:
        blockers.append("required synthesis routing entries were not selected: " + ", ".join(missing_synthesis_routes))

    blocking_catalog_ids = tuple(sorted(item.catalog_id for item in decisions if item.disposition in COMPLETION_BLOCKING_DISPOSITIONS))
    if blocking_catalog_ids:
        blockers.append("completion-blocking routing dispositions remain: " + ", ".join(blocking_catalog_ids))
    selected_requirement_ids = tuple(
        sorted(
            item.requirement_id
            for item in decisions
            if item.disposition == "selected"
            and active_entries.get(item.catalog_id) is not None
            and active_entries[item.catalog_id].target_kind in {"leaf", "independent"}
        )
    )
    reused_decisions = tuple(
        sorted(
            (
                item
                for item in decisions
                if item.disposition == "exact-evidence-reused"
                and active_entries.get(item.catalog_id) is not None
                and active_entries[item.catalog_id].target_kind in {"leaf", "independent"}
            ),
            key=lambda item: item.requirement_id,
        )
    )
    exact_reused_review_evidence = tuple((item.requirement_id, item.evidence_id or "") for item in reused_decisions)
    reused_review_identities = []
    for item in reused_decisions:
        independent = active_entries[item.catalog_id].target_kind == "independent"
        reused_review_identities.append(
            ReusedReviewEvidencePlan(
                requirement_id=item.requirement_id,
                evidence_id=item.evidence_id or "",
                skill_id=item.skill_id,
                skill_path=item.skill_path,
                mode="independent-review" if independent else "audit",
                static_references=item.static_references if independent else tuple(sorted(item.static_references)),
                planned_paths=item.review_surface if independent else tuple(sorted(item.review_surface)),
            )
        )
    all_review_requirement_ids = (*selected_requirement_ids, *(item.requirement_id for item in reused_decisions))
    if len(all_review_requirement_ids) != len(set(all_review_requirement_ids)):
        blockers.append("selected and exactly reused review requirements must have unique IDs")
    user_excluded = tuple(sorted(item.catalog_id for item in decisions if item.disposition == "user-excluded"))
    catalog_closed = not blockers
    return RoutingLedgerAssessment(
        feasible=not blockers,
        blockers=tuple(blockers),
        selected_requirement_ids=selected_requirement_ids,
        exact_reused_review_evidence=exact_reused_review_evidence,
        reused_review_identities=tuple(reused_review_identities),
        user_excluded_catalog_ids=user_excluded,
        completion_blocking_catalog_ids=blocking_catalog_ids,
        consulted_routers=consulted,
        catalog_closed=catalog_closed,
    )


def review_requirements_from_routing(catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision]) -> tuple[ReviewRequirement, ...]:
    """Convert only selected leaves into executable review requirements."""
    entries = {entry.catalog_id: entry for entry in catalog}
    requirements: list[ReviewRequirement] = []
    for decision in decisions:
        entry = entries.get(decision.catalog_id)
        if decision.disposition != "selected" or entry is None or entry.target_kind != "leaf":
            continue
        requirements.append(
            ReviewRequirement(
                requirement_id=decision.requirement_id,
                skill_id=decision.skill_id,
                skill_path=decision.skill_path,
                router_id=decision.router_id,
                rule_id=decision.rule_id,
                review_surface=decision.review_surface,
                reason=decision.reason,
                priority=decision.priority or entry.default_priority,
                synthesis_dependency=decision.synthesis_dependency,
                required=True,
                static_references=decision.static_references,
                instruction_paths=decision.instruction_paths,
                validation_requirement_ids=decision.validation_requirement_ids,
                owners=decision.owners or (entry.surface,),
            )
        )
    return tuple(requirements)


def independent_nodes_from_routing(
    catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision], *, change_target: str, reserved_node_ids: Sequence[str] = ()
) -> tuple[WorkerNode, ...]:
    """Create executable selected independent-review nodes without treating them as audits."""
    entries = {entry.catalog_id: entry for entry in catalog}
    selected = sorted(
        (
            decision
            for decision in decisions
            if decision.disposition == "selected" and entries.get(decision.catalog_id) is not None and entries[decision.catalog_id].target_kind == "independent"
        ),
        key=lambda item: item.catalog_id,
    )
    if selected and (not _nonempty_text(change_target) or len(change_target) > MAX_NATIVE_IDENTIFIER_LENGTH):
        msg = "selected independent review requires one bounded non-empty change target"
        raise ValueError(msg)
    nodes: list[WorkerNode] = []
    allocated = set(reserved_node_ids)
    for ordinal, decision in enumerate(selected, start=1):
        node_id = _allocate_node_id("independent", ordinal, allocated)
        allocated.add(node_id)
        nodes.append(
            WorkerNode(
                node_id=node_id,
                skill_id=decision.skill_id,
                skill_path=decision.skill_path,
                mode="independent-review",
                priority=decision.priority or entries[decision.catalog_id].default_priority,
                required=True,
                requirement_ids=(decision.requirement_id,),
                coverage=decision.review_surface,
                synthesis_dependency=decision.synthesis_dependency,
                router_ids=(decision.router_id,),
                rule_ids=(decision.rule_id,),
                selection_reasons=(decision.reason,),
                owners=decision.owners,
                instruction_paths=decision.instruction_paths,
                static_references=decision.static_references,
                change_target=change_target,
            )
        )
    return tuple(nodes)


def assess_routing_discoveries(decisions: Sequence[RoutingDecision], discoveries: Sequence[RoutingDiscovery]) -> Assessment:
    """Block synthesis until every late handoff resolves to selected or reused work."""
    _validate_unique_ids((item.handoff_id for item in discoveries), label="routing handoff")
    dispositions = {item.catalog_id: item.disposition for item in decisions}
    unresolved = [item.handoff_id for item in discoveries if dispositions.get(item.catalog_id) not in {"selected", "exact-evidence-reused", "user-excluded"}]
    unknown = [item.handoff_id for item in discoveries if item.catalog_id not in dispositions]
    blockers: list[str] = []
    if unknown:
        blockers.append("late handoffs reference unknown routing candidates: " + ", ".join(sorted(unknown)))
    if unresolved:
        blockers.append("late applicability handoffs remain unresolved: " + ", ".join(sorted(unresolved)))
    return Assessment(not blockers, tuple(blockers))


def _python_example_signals(paths: Sequence[str], examples: Sequence[str]) -> set[tuple[str, str]]:
    """Bind each reported Python fence to a Markdown file in the selected scope."""
    if examples and (set(examples) - set(paths) or any(PurePosixPath(path).suffix.lower() not in MARKDOWN_SUFFIXES for path in examples)):
        msg = "captured Python example paths must be Markdown files in the captured scope"
        raise ValueError(msg)
    return {(path, "captured Markdown contains a fenced Python example") for path in examples}


def _file_signals(path: str, *, rust_input: bool) -> Iterator[tuple[str, str]]:
    """Yield language, tooling and documentation signals local to one path."""
    basename = PurePosixPath(path).name
    if path.endswith(CPP_SOURCE_SUFFIXES):
        yield "cpp", "C++ source or contract"
    if rust_input or basename in {"rust-toolchain", "rust-toolchain.toml", "clippy.toml", ".clippy.toml", "rustfmt.toml"}:
        yield "rust", "Rust source, package, or toolchain surface"
    if path.endswith((".py", ".pyi", ".ipynb")) or basename in {"pyproject.toml", "uv.lock"}:
        yield "python", "Python source, notebook, package, or lock surface"
    if basename in {"CMakeLists.txt", "CMakePresets.json", "vcpkg.json", "vcpkg-configuration.json"} or path.startswith("cmake/"):
        yield "cpp", "C++ build semantics"
        yield "tooling", "shared build configuration"
    if (
        basename
        in {
            "Cargo.toml",
            "Cargo.lock",
            "pyproject.toml",
            "uv.lock",
            "clippy.toml",
            ".clippy.toml",
            "semgrep.yml",
            "semgrep.yaml",
            ".semgrep.yml",
            ".semgrep.yaml",
            ".semgrepignore",
            ".python-version",
            ".gitignore",
            "dprint.json",
            "dprint.jsonc",
            "ty.toml",
            "typos.toml",
            "review-validation-contracts.json",
        }
        or (path.startswith("tooling/") and path.endswith(".toml"))
        or path.startswith((".github/actions/", ".github/settings/"))
        or path in {".github/dependabot.yml", ".github/dependabot.yaml", ".config/nextest.toml"}
        or path.endswith(".just")
        or any(part in {"semgrep", ".semgrep"} for part in PurePosixPath(path).parts[:-1])
    ):
        yield "tooling", "shared dependency, command, or static-analysis configuration and fixtures"
    if path.endswith(".bib"):
        yield "documentation", "bibliography source"
    if (
        basename
        in {
            "README.md",
            "AGENTS.md",
            "CONTRIBUTING.md",
            "SECURITY.md",
            "CODE_OF_CONDUCT.md",
            "CITATION.cff",
            "REFERENCES.md",
            "BIBLIOGRAPHY.md",
            "CITATIONS.md",
        }
        or path.startswith("docs/")
        or any(_catalog_path_matches(path, pattern) for pattern in _SKILL_DOCUMENTATION_PATTERNS)
    ):
        yield "documentation", "active repository documentation"
        yield "tooling", "documentation may describe commands or maintainer workflow"


def _repository_signals(
    paths: Sequence[str], *, catalog: Sequence[RoutingCatalogEntry], release_readiness: bool, python_example_paths: Sequence[str]
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Return conservative repository-surface signals, including shared owners."""
    normalized = tuple(str(PurePosixPath(path)) for path in paths)
    signals: dict[str, set[tuple[str, str]]] = {surface: set() for surface in _CLASSIFIER_SURFACES}
    signals["python"] = _python_example_signals(normalized, python_example_paths)
    for entry in catalog:
        if entry.direct_specialist:
            matches = _catalog_matched_paths(entry, normalized, {})
            signals.setdefault(entry.surface, set()).update((path, "direct specialist candidate") for path in matches)

    has_cpp = any(path.endswith(CPP_SOURCE_SUFFIXES) for path in normalized)
    rust_inputs = {
        path
        for path in normalized
        if path.endswith(".rs")
        or PurePosixPath(path).name in {"Cargo.toml", "Cargo.lock"}
        or (PurePosixPath(path).parent.name == ".cargo" and PurePosixPath(path).name in {"config", "config.toml"})
    }
    has_python = any(path.endswith((".py", ".pyi", ".ipynb")) or PurePosixPath(path).name in {"pyproject.toml", "uv.lock"} for path in normalized)
    for path in normalized:
        for surface, reason in _file_signals(path, rust_input=path in rust_inputs):
            signals[surface].add((path, reason))
        if PurePosixPath(path).name in {"justfile", "Makefile", "Brewfile"} or path.startswith(".github/workflows/"):
            signals["tooling"].add((path, "repository command or CI surface"))
            if has_cpp:
                signals["cpp"].add((path, "shared workflow/recipe may alter C++ validation"))
            if rust_inputs:
                signals["rust"].add((path, "shared workflow/recipe may alter Rust validation"))
            if has_python:
                signals["python"].add((path, "shared workflow/recipe may alter Python validation"))
    if release_readiness:
        signals["documentation"].add(("<active-doc-inventory>", "release readiness requires the full active documentation suite"))
    return {surface: tuple(sorted(values)) for surface, values in signals.items() if values}


def _signal_evidence(signals: Mapping[str, Sequence[tuple[str, str]]]) -> dict[str, tuple[str, ...]]:
    """Render stable display strings while retaining literal path identities for routing."""
    return {surface: tuple(sorted(f"{path}: {reason}" for path, reason in values)) for surface, values in signals.items()}


def classify_repository_paths(
    paths: Sequence[str], *, release_readiness: bool = False, python_example_paths: Sequence[str] = (), catalog: Sequence[RoutingCatalogEntry] | None = None
) -> dict[str, tuple[str, ...]]:
    """Report repository-surface evidence for the routing projection."""
    if catalog is None:
        catalog = load_routing_catalog(DEFAULT_ROUTING_CATALOG)
    return _signal_evidence(_repository_signals(paths, catalog=catalog, release_readiness=release_readiness, python_example_paths=python_example_paths))


_COMPACT_ROUTING_OVERRIDE_FIELDS = frozenset(
    {
        "applicability_evidence",
        "catalog_id",
        "disposition",
        "evidence_id",
        "instruction_paths",
        "owners",
        "reason",
        "review_surface",
        "static_references",
        "validation_requirement_ids",
    }
)


def expand_compact_routing(  # noqa: C901, PLR0912, PLR0913, PLR0915
    catalog: Sequence[RoutingCatalogEntry],
    *,
    consulted_routers: Sequence[str],
    captured_paths: Sequence[str],
    python_example_paths: Sequence[str] = (),
    overrides: Sequence[Mapping[str, Any]],
    instruction_paths: Sequence[str] = (),
    change_target: str | None = None,
    release_readiness: bool = False,
) -> tuple[RoutingDecision, ...]:
    """Expand sparse semantic routing choices into the exhaustive trusted ledger.

    Catalog-owned identity fields are always derived here. Path-matched leaves
    require explicit semantic decisions, including justified non-applicability.
    Unmatched omissions become not-applicable; repository classifier signals,
    independent review, and required synthesis retain their mandatory defaults.
    """
    consulted = _routers_for_examples(consulted_routers, python_example_paths)
    if REPOSITORY_ROUTER_ID not in consulted:
        msg = f"compact routing must consult {REPOSITORY_ROUTER_ID}"
        raise ValueError(msg)
    normalized_paths = tuple(str(PurePosixPath(path)) for path in captured_paths)
    classified = _repository_signals(normalized_paths, catalog=catalog, release_readiness=release_readiness, python_example_paths=python_example_paths)
    signals = _signal_evidence(classified)
    override_ids = tuple(_text_field(item, "catalog_id") for item in overrides)
    _validate_unique_ids(override_ids, label="compact routing overrides")
    catalog_by_id = {entry.catalog_id: entry for entry in catalog}
    active_entries = tuple(entry for entry in catalog if entry.router_id in consulted)
    active_ids = {entry.catalog_id for entry in active_entries}
    unknown = sorted(set(override_ids) - active_ids)
    if unknown:
        msg = "compact routing overrides reference unconsulted or unknown catalog IDs: " + ", ".join(unknown)
        raise ValueError(msg)
    overrides_by_id: dict[str, Mapping[str, Any]] = {}
    for catalog_id, item in zip(override_ids, overrides, strict=True):
        unexpected = sorted(set(item) - _COMPACT_ROUTING_OVERRIDE_FIELDS)
        if unexpected:
            msg = f"compact routing override {item.get('catalog_id', '<unknown>')} contains catalog-owned fields: {', '.join(unexpected)}"
            raise ValueError(msg)
        overrides_by_id[catalog_id] = item

    matches = {entry.catalog_id: _catalog_matched_paths(entry, normalized_paths, signals, python_example_paths) for entry in active_entries}
    examples_only = bool(python_example_paths) and set(matches.get("python.style", ())).issubset(python_example_paths)
    unresolved = [
        entry.catalog_id
        for entry in active_entries
        if entry.target_kind == "leaf"
        and entry.catalog_id not in overrides_by_id
        and matches[entry.catalog_id]
        and not (entry.catalog_id == "python.style" and examples_only)
        and not (entry.router_id == REPOSITORY_ROUTER_ID and entry.layer == "repository" and entry.surface in signals)
    ]
    if unresolved:
        msg = "semantic applicability decisions required for path-matched candidates: " + ", ".join(unresolved)
        raise ValueError(msg)

    captured = set(normalized_paths)
    signal_paths = {surface: tuple(dict.fromkeys(path for path, _reason in values if path in captured)) for surface, values in classified.items()}
    decisions: list[RoutingDecision] = []
    for entry in active_entries:
        override = overrides_by_id.get(entry.catalog_id)
        matched_paths = matches[entry.catalog_id]
        selected_by_classifier = entry.router_id == REPOSITORY_ROUTER_ID and entry.layer == "repository" and entry.surface in signals
        selected_by_projection = entry.target_kind == "leaf" and bool(matched_paths)
        selected_independent = entry.target_kind == "independent" and bool(change_target)
        selected_synthesis = entry.target_kind == "synthesis"
        default_selected = selected_by_classifier or selected_independent or selected_synthesis or (entry.catalog_id == "python.style" and examples_only)
        disposition = _text_field(override, "disposition") if override is not None else ("selected" if default_selected else "not-applicable")

        if override is not None:
            reason = _text_field(override, "reason")
            applicability_evidence = required_routing_texts(override, "applicability_evidence")
        elif selected_by_classifier:
            reason = f"deterministic repository classifier selected the {entry.surface} surface"
            applicability_evidence = signals[entry.surface]
        elif selected_by_projection:
            reason = f"routing projection matched the {entry.catalog_id} review surface"
            applicability_evidence = tuple(f"matched path: {path}" for path in matched_paths)
        elif selected_independent:
            reason = "captured scope has a concrete change target requiring independent review"
            applicability_evidence = (change_target or "concrete change target",)
        elif selected_synthesis:
            reason = f"{entry.router_id} synthesis is required for the consulted routing surface"
            applicability_evidence = (f"consulted router: {entry.router_id}",)
        else:
            reason = f"no {entry.rule_id} trigger was selected for the captured scope"
            applicability_evidence = (f"router {entry.router_id} considered {entry.catalog_id}",)

        default_surface: tuple[str, ...] = ()
        if selected_by_classifier and entry.target_kind == "leaf":
            default_surface = tuple(dict.fromkeys((*matched_paths, *signal_paths.get(entry.surface, ()))))
        elif selected_by_projection:
            default_surface = matched_paths
        elif selected_independent:
            default_surface = normalized_paths
        review_surface = texts(override.get("review_surface", default_surface), "review_surface") if override is not None else default_surface
        focused_instructions: tuple[str, ...] = ()
        if override is not None and disposition in {"selected", "exact-evidence-reused"}:
            focused_instructions = texts(override.get("instruction_paths", ()), "instruction_paths")
        entry_instruction_paths = tuple(dict.fromkeys((*instruction_paths, *focused_instructions)))
        extra_references = texts(override.get("static_references", ()), "static_references") if override is not None else ()
        static_references = tuple(dict.fromkeys((*entry.required_static_references, *extra_references)))
        default_owner = "repository" if entry.target_kind == "independent" else entry.surface
        owners = (default_owner,) if default_surface else ()
        if override is not None:
            owners = texts(override.get("owners", (default_owner,)), "owners")
        validation_requirement_ids = texts(override.get("validation_requirement_ids", ()), "validation_requirement_ids") if override is not None else ()
        evidence_id = _text_field(override, "evidence_id") if override is not None and override.get("evidence_id") is not None else None
        decisions.append(
            RoutingDecision(
                catalog_id=entry.catalog_id,
                requirement_id=entry.catalog_id,
                router_id=entry.router_id,
                rule_id=entry.rule_id,
                skill_id=entry.skill_id,
                skill_path=entry.skill_path,
                disposition=disposition,
                reason=reason,
                applicability_evidence=applicability_evidence,
                review_surface=review_surface,
                instruction_paths=entry_instruction_paths if disposition in {"selected", "exact-evidence-reused"} else (),
                static_references=static_references if disposition in {"selected", "exact-evidence-reused"} else (),
                validation_requirement_ids=validation_requirement_ids,
                synthesis_dependency=entry.synthesis_dependency if disposition in {"selected", "exact-evidence-reused"} else None,
                priority=entry.default_priority,
                owners=owners if disposition in {"selected", "exact-evidence-reused"} and entry.target_kind in {"leaf", "independent"} else (),
                evidence_id=evidence_id,
            )
        )
    absent_catalog_ids = sorted(set(override_ids) - set(catalog_by_id))
    if absent_catalog_ids:  # Defensive when a caller supplies an unfiltered catalog implementation.
        msg = "compact routing overrides reference missing catalog IDs: " + ", ".join(absent_catalog_ids)
        raise ValueError(msg)
    return tuple(decisions)


def _catalog_path_matches(path: str, pattern: str) -> bool:
    """Match catalog globs with Git-style `**/` zero-directory behavior."""
    return PurePosixPath(path).full_match(pattern)


def _routers_for_examples(routers: Sequence[str], python_example_paths: Sequence[str]) -> tuple[str, ...]:
    """Include the Python router when capture found a fenced example in Markdown."""
    return tuple(dict.fromkeys((*routers, "python-review-orchestrator") if python_example_paths else routers))


def _catalog_matched_paths(
    entry: RoutingCatalogEntry, normalized_paths: Sequence[str], classifier_signals: Mapping[str, Sequence[str]], python_example_paths: Sequence[str] = ()
) -> tuple[str, ...]:
    """Match default paths and guards, excluding file kinds owned elsewhere.

    Exclusions affect projection only; explicit semantic overrides remain valid.
    """
    active_patterns = [*entry.path_patterns]
    for classifier_surface, patterns in entry.classifier_guarded_path_patterns:
        if classifier_surface in classifier_signals:
            active_patterns.extend(patterns)
    examples = set(python_example_paths) if entry.catalog_id in {"repo.python", "python.style"} else set()
    return tuple(
        path
        for path in normalized_paths
        if (path in examples or any(_catalog_path_matches(path, pattern) for pattern in active_patterns))
        and not any(_catalog_path_matches(path, pattern) for pattern in entry.excluded_path_patterns)
    )


def build_routing_projection(
    catalog: Sequence[RoutingCatalogEntry], *, consulted_routers: Sequence[str], captured_paths: Sequence[str], python_example_paths: Sequence[str] = ()
) -> dict[str, Any]:
    """Project the complete consulted catalog into a compact semantic routing view."""
    consulted = _routers_for_examples(consulted_routers, python_example_paths)
    if REPOSITORY_ROUTER_ID not in consulted:
        msg = f"routing projection must consult {REPOSITORY_ROUTER_ID}"
        raise ValueError(msg)
    catalog_routers = {entry.router_id for entry in catalog}
    unknown = tuple(sorted(set(consulted) - catalog_routers))
    if unknown:
        msg = "routing projection references unknown routers: " + ", ".join(unknown)
        raise ValueError(msg)
    normalized_paths = _normalized_repository_paths(captured_paths, label="routing projection captured_paths")
    classifier_signals = classify_repository_paths(normalized_paths, catalog=catalog, python_example_paths=python_example_paths)
    entries: list[dict[str, Any]] = []
    for entry in catalog:
        if entry.router_id not in consulted:
            continue
        matched_paths = _catalog_matched_paths(entry, normalized_paths, classifier_signals, python_example_paths)
        entries.append(
            {
                "catalog_id": entry.catalog_id,
                "matched_paths": list(matched_paths),
                "semantic_triggers": list(entry.semantic_triggers),
                "target_kind": entry.target_kind,
            }
        )
    projection: dict[str, Any] = {
        "captured_paths": list(normalized_paths),
        "classifier_signals": {key: list(value) for key, value in classifier_signals.items()},
        "consulted_routers": list(consulted),
        "entries": entries,
        "unmatched_captured_paths": sorted(
            set(normalized_paths) - {path for entry in entries if entry["target_kind"] == "leaf" for path in entry["matched_paths"]}
        ),
        "schema_version": 1,
    }
    projection["projection_digest"] = digest_json(projection)
    return projection


def assess_repository_classifier_floor(
    catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision], signals: Mapping[str, Sequence[str]]
) -> Assessment:
    """Prevent repository routing from silently contradicting deterministic signals."""
    repository_entry_by_surface = {entry.surface: entry for entry in catalog if entry.router_id == REPOSITORY_ROUTER_ID and entry.layer == "repository"}
    decision_by_id = {item.catalog_id: item for item in decisions}
    blockers: list[str] = []
    for surface, evidence in signals.items():
        entry = repository_entry_by_surface.get(surface)
        if entry is None:
            # Direct specialists require semantic decisions, never automatic selection by extension.
            direct = {item.catalog_id for item in catalog if item.direct_specialist and item.surface == surface}
            if not direct:
                blockers.append(f"repository classifier signaled uncataloged surface {surface}")
            elif missing := direct.difference(decision_by_id):
                blockers.append(f"repository classifier signal lacks decisions for {', '.join(sorted(missing))}")
            continue
        decision = decision_by_id.get(entry.catalog_id)
        if decision is None:
            blockers.append(f"repository classifier signal lacks a decision for {entry.catalog_id}")
            continue
        if decision.disposition not in {"selected", "exact-evidence-reused", "user-excluded"}:
            blockers.append(f"repository classifier signaled {surface} but {entry.catalog_id} is {decision.disposition}: " + "; ".join(evidence))
    return Assessment(not blockers, tuple(blockers))


def _reserved_node_ids(evidence_ids: Iterable[str]) -> frozenset[str]:
    """Extract node IDs already claimed by retained review, validation, or artifact evidence."""
    reserved: set[str] = set()
    for evidence_id in evidence_ids:
        for prefix in ("review:", "validation:", "artifact://"):
            if evidence_id.startswith(prefix) and evidence_id != prefix:
                reserved.add(evidence_id.removeprefix(prefix))
    return frozenset(reserved)


def _allocate_node_id(prefix: str, ordinal: int, reserved: set[str] | frozenset[str]) -> str:
    """Choose the first available numbered ID at or above the requested ordinal, starting at one."""
    candidate = max(1, ordinal)
    while f"{prefix}-{candidate:03d}" in reserved:
        candidate += 1
    return f"{prefix}-{candidate:03d}"


def _expected_planned_evidence_id(node: WorkerNode) -> str:
    """Derive the evidence ID from the worker's node ID and whether it runs validation."""
    return f"{'validation' if node.mode == 'validation' else 'review'}:{node.node_id}"


def _synthesis_reused_evidence_ids(plan: GraphPlan, node_id: str) -> tuple[str, ...]:
    """Return planner-routed exact reuse required by one synthesis node."""
    node = next((candidate for candidate in plan.actual_worker_nodes if candidate.node_id == node_id), None)
    if node is None or node.mode != "synthesis":
        return ()
    mapping = dict(plan.exact_reused_review_evidence)
    if (node.skill_id, node.mode) == FINAL_SYNTHESIS_IDENTITY[1:]:
        return tuple(dict.fromkeys(evidence_id for _requirement_id, evidence_id in plan.exact_reused_review_evidence))
    routed_requirement_ids = {
        decision.requirement_id
        for decision in plan.routing_decisions
        if decision.disposition == "exact-evidence-reused" and decision.synthesis_dependency == node.node_id
    }
    return tuple(dict.fromkeys(mapping[requirement_id] for requirement_id in mapping if requirement_id in routed_requirement_ids))


def coalesce_review_requirements(
    requirements: Sequence[ReviewRequirement], *, reserved_node_ids: Sequence[str] = ()
) -> tuple[tuple[WorkerNode, ...], tuple[tuple[str, str], ...]]:
    """Coalesce identical semantic work while retaining every catalog owner."""
    _validate_unique_ids((item.requirement_id for item in requirements), label="review requirement")
    groups: dict[tuple[object, ...], list[ReviewRequirement]] = {}
    for item in requirements:
        _priority_rank(item.priority)
        if not all((item.skill_id, item.skill_path, item.router_id, item.rule_id, item.reason)) or not item.review_surface:
            msg = f"review requirement {item.requirement_id} lacks routing, skill-path, reason, or surface evidence"
            raise ValueError(msg)
        key = (
            item.skill_id,
            item.skill_path,
            item.skill_digest,
            item.reference_digests,
            tuple(sorted(item.review_surface)),
            tuple(sorted(item.instruction_paths)),
            tuple(sorted(item.static_references)),
        )
        groups.setdefault(key, []).append(item)

    nodes: list[WorkerNode] = []
    mappings: list[tuple[str, str]] = []
    allocated = set(reserved_node_ids)
    for ordinal, key in enumerate(sorted(groups, key=repr), start=1):
        members = sorted(groups[key], key=lambda item: item.requirement_id)
        node_id = _allocate_node_id("audit", ordinal, allocated)
        allocated.add(node_id)
        priority = min((item.priority for item in members), key=_priority_rank)
        requirement_ids = tuple(item.requirement_id for item in members)
        coverage = tuple(sorted({*item.review_surface for item in members}))
        synthesis_dependencies = {item.synthesis_dependency for item in members}
        nodes.append(
            WorkerNode(
                node_id=node_id,
                skill_id=members[0].skill_id,
                skill_path=members[0].skill_path,
                mode="audit",
                priority=priority,
                required=True,
                requirement_ids=requirement_ids,
                coverage=coverage,
                synthesis_dependency=members[0].synthesis_dependency if len(synthesis_dependencies) == 1 else None,
                router_ids=tuple(sorted({item.router_id for item in members})),
                rule_ids=tuple(sorted({item.rule_id for item in members})),
                selection_reasons=tuple(sorted({item.reason for item in members})),
                owners=tuple(sorted({*item.owners for item in members})),
                instruction_paths=tuple(sorted({*item.instruction_paths for item in members})),
                static_references=tuple(sorted({*item.static_references for item in members})),
                skill_digest=members[0].skill_digest,
                reference_digests=members[0].reference_digests,
            )
        )
        mappings.extend((item.requirement_id, node_id) for item in members)
    return tuple(nodes), tuple(sorted(mappings))


def validation_operation(commands: tuple[str, ...], directories: tuple[str, ...], plan: DoiPlan | None, recipe: str | None) -> tuple[str, ...] | DoiPlan:
    """Recover the one operation represented by a plan or its execution sidecar."""
    if any(SHA256_DIGEST_RE.fullmatch(command) for command in commands):
        msg = "digest-only execution IDs are reserved for structured operations"
        raise ValueError(msg)
    if plan is None:
        return commands
    if not isinstance(plan, DoiPlan) or commands or recipe is not None or len(directories) != 1 or not Path(directories[0]).is_absolute():
        msg = "a DOI plan requires one working directory and no commands or recipe"
        raise ValueError(msg)
    return plan


def _validation_group_key(item: ValidationRequirement) -> tuple[object, ...]:
    """Select the source, command, environment, and output constraints under which validations may share a worker."""
    command_identity: object = item.canonical_recipe or item.commands
    return (
        item.source_state,
        command_identity,
        item.doi_plan,
        item.commands,
        item.working_directories,
        item.environment,
        item.toolchain,
        tuple(sorted(item.features)),
        item.platform,
        item.artifact_owner,
        item.mutation_lock,
        item.requested_scope,
        item.capture_command,
        item.captured_paths,
        item.dependency_policy,
        item.execution_strategy,
        item.independence_basis,
        item.planning_blocker,
        item.allowed_artifacts,
        item.expected_workspace_effects,
        item.requires_isolation,
        item.isolation_root,
    )


def _validate_validation_isolation(item: ValidationRequirement) -> None:
    """Check that an isolated requirement declares a root and confines its working directories to that root."""
    if item.requires_isolation and item.isolation_root is None:
        msg = f"validation requirement {item.requirement_id} requires an isolation root"
        raise ValueError(msg)
    if item.isolation_root is not None and (not _nonempty_text(item.isolation_root) or not Path(item.isolation_root).is_absolute()):
        msg = f"validation requirement {item.requirement_id} isolation root must be an absolute path"
        raise ValueError(msg)
    if not item.requires_isolation:
        return
    resolved_isolation_root = Path(item.isolation_root or "").resolve(strict=False)
    invalid_working_directories = tuple(
        directory
        for directory in item.working_directories
        if not Path(directory).is_absolute() or not Path(directory).resolve(strict=False).is_relative_to(resolved_isolation_root)
    )
    if invalid_working_directories:
        msg = f"validation requirement {item.requirement_id} isolated working directories must be absolute and under its isolation root: " + ", ".join(
            invalid_working_directories
        )
        raise ValueError(msg)


def _check_requirement(item: ValidationRequirement) -> None:
    """Check the individual plan before it can be grouped or dispatched."""
    if any(type(flag) is not bool for flag in (item.required, item.baseline, item.requires_isolation)):
        msg = f"validation requirement {item.requirement_id} required, baseline, and requires_isolation flags must be booleans"
        raise ValueError(msg)
    for values in (
        item.commands,
        item.working_directories,
        item.source_state,
        item.features,
        item.captured_paths,
        item.meaningful_skips,
        item.expected_workspace_effects,
    ):
        if not isinstance(values, tuple) or any(not _nonempty_text(value) for value in values):
            msg = f"validation requirement {item.requirement_id} needs immutable nonempty text entries"
            raise ValueError(msg)
    _validate_coverage_product_pins(item.allowed_artifacts)
    executor_permissions(item.features)
    if len(item.source_state) != 3:
        msg = f"validation requirement {item.requirement_id} must name three source fingerprints"
        raise ValueError(msg)
    validation_operation(item.commands, item.working_directories, item.doi_plan, item.canonical_recipe)
    if len(item.execution_ids) != len(item.working_directories):
        msg = f"validation requirement {item.requirement_id} must map every command to a working directory"
        raise ValueError(msg)
    optional_plan_values = (item.planning_blocker, item.canonical_recipe, item.evidence_id, item.isolation_root)
    plan_text = (
        item.requirement_id,
        *item.source_state,
        item.environment,
        item.toolchain,
        item.platform,
        item.artifact_owner,
        item.mutation_lock,
        item.request,
        item.requested_scope,
        item.capture_command,
        item.authority,
        item.selection_reason,
        item.mutation_classification,
        item.expected_evidence,
        item.elapsed_time_budget,
        item.dependency_policy,
        item.execution_strategy,
        item.independence_basis,
        *(value for value in optional_plan_values if value is not None),
    )
    if (
        any(not _nonempty_text(value) or len(value) > MAX_NATIVE_IDENTIFIER_LENGTH for value in plan_text)
        or item.requested_scope not in {"branch", "staged", "worktree", "baseline", "release"}
        or item.dependency_policy not in {"stop-on-failure", "continue-independent"}
        or item.execution_strategy not in {"sequential", "parallel-independent"}
    ):
        msg = f"validation requirement {item.requirement_id} has invalid plan provenance"
        raise ValueError(msg)
    normalized_captured_paths = _normalized_repository_paths(item.captured_paths, label=f"validation requirement {item.requirement_id} captured_paths")
    if normalized_captured_paths != item.captured_paths:
        msg = f"validation requirement {item.requirement_id} captured_paths must be normalized"
        raise ValueError(msg)
    _validate_validation_isolation(item)
    artifact_paths = tuple(artifact.path for artifact in item.allowed_artifacts)
    artifact_ids = tuple(artifact.artifact_id for artifact in item.allowed_artifacts if artifact.artifact_id is not None)
    if (
        _duplicate_values(artifact_paths)
        or _duplicate_values(artifact_ids)
        or any(
            not _nonempty_text(artifact.path)
            or len(artifact.path) > MAX_NATIVE_IDENTIFIER_LENGTH
            or artifact.kind not in {"build", "cache", "coverage", "coverage-product", "log", "other", "report", "test-result"}
            or (artifact.artifact_id is not None and (not _nonempty_text(artifact.artifact_id) or len(artifact.artifact_id) > MAX_NATIVE_IDENTIFIER_LENGTH))
            or (artifact.artifact_digest is not None and SHA256_DIGEST_RE.fullmatch(artifact.artifact_digest) is None)
            or (artifact.artifact_digest_mode is not None and artifact.artifact_digest_mode not in VALIDATION_ARTIFACT_DIGEST_MODES)
            or ((artifact.artifact_digest is None) != (artifact.artifact_digest_mode is None))
            for artifact in item.allowed_artifacts
        )
    ):
        msg = f"validation requirement {item.requirement_id} has invalid allowed artifacts"
        raise ValueError(msg)


def coalesce_validation_requirements(
    requirements: Sequence[ValidationRequirement], *, reserved_node_ids: Sequence[str] = ()
) -> tuple[tuple[ValidationUnit, ...], tuple[ValidationEvidenceMapping, ...]]:
    """Group exactly compatible validator needs and retain complete reuse maps."""
    _validate_unique_ids((item.requirement_id for item in requirements), label="validation requirement")
    groups: dict[tuple[object, ...], list[ValidationRequirement]] = {}
    for item in requirements:
        groups.setdefault(_validation_group_key(item), []).append(item)

    units: list[ValidationUnit] = []
    mappings: list[ValidationEvidenceMapping] = []
    allocated = set(reserved_node_ids)
    for ordinal, key in enumerate(sorted(groups, key=repr), start=1):
        members = sorted(groups[key], key=lambda item: item.requirement_id)
        first = members[0]
        node_id = _allocate_node_id("validation", ordinal, allocated)
        allocated.add(node_id)
        unit = ValidationUnit(
            node_id=node_id,
            requirement_ids=tuple(item.requirement_id for item in members),
            source_state=first.source_state,
            commands=first.commands,
            doi_plan=first.doi_plan,
            working_directories=first.working_directories,
            environment=first.environment,
            toolchain=first.toolchain,
            features=tuple(sorted(first.features)),
            platform=first.platform,
            artifact_owner=first.artifact_owner,
            mutation_lock=first.mutation_lock,
            request=first.request,
            requested_scope=first.requested_scope,
            capture_command=first.capture_command,
            captured_paths=first.captured_paths,
            requirement_plans=tuple(
                (
                    item.requirement_id,
                    item.authority,
                    item.selection_reason,
                    item.mutation_classification,
                    item.expected_evidence,
                    item.elapsed_time_budget,
                    item.evidence_id,
                )
                for item in members
            ),
            dependency_policy=first.dependency_policy,
            meaningful_skips=tuple(sorted({skip for item in members for skip in item.meaningful_skips})),
            execution_strategy=first.execution_strategy,
            independence_basis=first.independence_basis,
            planning_blocker=first.planning_blocker,
            allowed_artifacts=first.allowed_artifacts,
            canonical_recipe=first.canonical_recipe,
            evidence_ids=tuple(sorted({item.evidence_id for item in members if item.evidence_id is not None})),
            required=any(item.required or item.baseline for item in members),
            baseline=any(item.baseline for item in members),
            requirement_requests=tuple((item.requirement_id, item.request) for item in members),
            expected_workspace_effects=first.expected_workspace_effects,
            requires_isolation=first.requires_isolation,
            isolation_root=first.isolation_root,
        )
        units.append(unit)
        mappings.extend(ValidationEvidenceMapping(item.requirement_id, node_id, item.evidence_id) for item in members)
    return tuple(units), tuple(sorted(mappings, key=lambda item: item.requirement_id))


def _schedule_nodes(nodes: Sequence[WorkerNode]) -> tuple[WorkerNode, ...]:
    """Topologically order selected nodes with deterministic priority tie-breaking."""
    by_id = {node.node_id: node for node in nodes}
    if len(by_id) != len(nodes):
        msg = "worker node IDs must be unique"
        raise ValueError(msg)
    selected = set(by_id)
    normalized = {node_id: replace(node, predecessors=tuple(item for item in node.predecessors if item in selected)) for node_id, node in by_id.items()}
    pending = set(normalized)
    complete: set[str] = set()
    result: list[WorkerNode] = []
    while pending:
        ready = [normalized[node_id] for node_id in pending if set(normalized[node_id].predecessors) <= complete]
        if not ready:
            msg = "selected worker graph contains a dependency cycle"
            raise ValueError(msg)
        next_node = min(ready, key=lambda node: (_priority_rank(node.priority), node.node_id))
        result.append(next_node)
        pending.remove(next_node.node_id)
        complete.add(next_node.node_id)
    return tuple(result)


def _validation_nodes(
    units: Sequence[ValidationUnit], *, skill_path: str, skill_digest: str, reference_digests: tuple[tuple[str, str], ...]
) -> tuple[WorkerNode, ...]:
    """Create one validation worker per unit with its requirement IDs and validator skill provenance."""
    return tuple(
        WorkerNode(
            node_id=unit.node_id,
            skill_id="review-validator",
            skill_path=skill_path,
            mode="validation",
            priority="required-validation" if unit.required else "supporting-quality",
            required=unit.required,
            requirement_ids=unit.requirement_ids,
            coverage=_normalized_repository_paths(unit.captured_paths, label=f"validation unit {unit.node_id} captured_paths"),
            static_references=tuple(path for path, _ in reference_digests),
            skill_digest=skill_digest,
            reference_digests=reference_digests,
        )
        for unit in units
    )


def _pre_review_validation_nodes(units: Sequence[ValidationUnit], requirement_ids: Sequence[str]) -> tuple[str, ...]:
    """Promote complete coalesced units, preserving the explicitly planned order."""
    _validate_unique_ids(requirement_ids, label="pre-review validation requirement")
    by_requirement = {requirement_id: unit for unit in units for requirement_id in unit.requirement_ids}
    selected: list[str] = []
    for requirement_id in requirement_ids:
        unit = by_requirement.get(requirement_id)
        if unit is None:
            msg = f"pre-review validation references an unknown requirement: {requirement_id}"
            raise ValueError(msg)
        if not unit.required or not unit.execution_ids or unit.dependency_policy != "stop-on-failure" or unit.execution_strategy != "sequential":
            msg = f"pre-review validation requires a required, executable, sequential stop-on-failure unit: {requirement_id}"
            raise ValueError(msg)
        if unit.node_id not in selected:
            selected.append(unit.node_id)
    return tuple(selected)


def _scheduling_nodes(nodes: Sequence[WorkerNode], early: tuple[str, ...], *, independent_review_after_audits: bool) -> tuple[WorkerNode, ...]:
    """Add temporary scheduling constraints for epoch planning and wave projections only."""
    audits = tuple(node.node_id for node in nodes if node.mode == "audit") if independent_review_after_audits else ()
    scheduling = []
    for node in nodes:
        validation = early[: early.index(node.node_id)] if node.node_id in early else early
        source = audits if node.mode == "independent-review" else ()
        scheduling.append(replace(node, predecessors=tuple(dict.fromkeys((*node.predecessors, *validation, *source)))))
    return tuple(scheduling)


def _schedule_with_barriers(nodes: Sequence[WorkerNode], early: tuple[str, ...], *, independent_review_after_audits: bool) -> tuple[WorkerNode, ...]:
    """Order epochs without exposing validation results or audit conclusions to reviewers."""
    ordered = _schedule_nodes(_scheduling_nodes(nodes, early, independent_review_after_audits=independent_review_after_audits))
    original = {node.node_id: node for node in nodes}
    return tuple(original[node.node_id] for node in ordered)


def _synthesis_nodes(
    declared_nodes: Sequence[WorkerNode],
    audit_nodes: Sequence[WorkerNode],
    review_requirements: Sequence[ReviewRequirement],
    validation_units: Sequence[ValidationUnit],
    additional_nodes: Sequence[WorkerNode],
) -> tuple[WorkerNode, ...]:
    """Connect declared synthesis workers to the audits, validations, and additional workers they must consume."""
    review_by_id = {item.requirement_id: item for item in review_requirements}
    validation_node_by_requirement = {requirement_id: unit.node_id for unit in validation_units for requirement_id in unit.requirement_ids}
    result: list[WorkerNode] = []
    for node in declared_nodes:
        if node.mode != "synthesis":
            msg = f"declared synthesis node {node.node_id} has mode {node.mode}"
            raise ValueError(msg)
        routed_audits = tuple(
            audit.node_id
            for audit in audit_nodes
            if any(review_by_id[requirement_id].synthesis_dependency == node.node_id for requirement_id in audit.requirement_ids)
        )
        routed_validators = tuple(
            dict.fromkeys(
                validation_node_by_requirement[validation_requirement_id]
                for audit in audit_nodes
                if any(review_by_id[requirement_id].synthesis_dependency == node.node_id for requirement_id in audit.requirement_ids)
                for review_requirement_id in audit.requirement_ids
                for validation_requirement_id in review_by_id[review_requirement_id].validation_requirement_ids
            )
        )
        routed_additional = tuple(item.node_id for item in additional_nodes if item.synthesis_dependency == node.node_id)
        routed_syntheses = (
            tuple(item.node_id for item in declared_nodes if item.node_id != node.node_id)
            if (node.node_id, node.skill_id, node.mode) == FINAL_SYNTHESIS_IDENTITY
            else ()
        )
        required_validators = tuple(unit.node_id for unit in validation_units if unit.required or unit.baseline)
        result.append(
            replace(
                node,
                required=True,
                priority="required-routing-synthesis",
                predecessors=tuple(
                    dict.fromkeys((*node.predecessors, *routed_audits, *routed_validators, *required_validators, *routed_additional, *routed_syntheses))
                ),
            )
        )
    return tuple(result)


def _additional_nodes(nodes: Sequence[WorkerNode]) -> tuple[WorkerNode, ...]:
    """Check which extra worker modes may declare a change target and retain their input order."""
    for node in nodes:
        if node.mode not in {"independent-review", "fix", "revalidation"}:
            msg = f"additional node {node.node_id} must use independent-review, fix, or revalidation mode"
            raise ValueError(msg)
        _priority_rank(node.priority)
        if node.mode == "independent-review" and (not _nonempty_text(node.change_target) or not node.coverage):
            msg = f"independent-review node {node.node_id} requires an exact change target and planned coverage"
            raise ValueError(msg)
        if node.mode != "independent-review" and node.change_target is not None:
            msg = f"non-independent additional node {node.node_id} cannot declare a change target"
            raise ValueError(msg)
    return tuple(nodes)


def validate_worker_dag(nodes: Sequence[WorkerNode]) -> None:
    """Require unique worker IDs and a closed, acyclic set of dependencies without reordering the plan."""
    _validate_unique_ids((node.node_id for node in nodes), label="worker node")
    node_ids = {node.node_id for node in nodes}
    if any(node_id in {".", ".."} or "/" in node_id or "\\" in node_id or ntpath.isreserved(node_id) for node_id in node_ids):
        msg = "worker node IDs must be portable single filename components"
        raise ValueError(msg)
    missing = sorted({predecessor for node in nodes for predecessor in node.predecessors if predecessor not in node_ids})
    if missing:
        msg = "worker nodes reference missing predecessors: " + ", ".join(missing)
        raise ValueError(msg)
    try:
        TopologicalSorter({node.node_id: node.predecessors for node in nodes}).prepare()
    except CycleError as error:
        msg = "selected worker graph contains a dependency cycle"
        raise ValueError(msg) from error


def _file_identity_digest(path: str) -> str:
    """Hash one planner-resolved skill or reference file."""
    if binding := verified_user_instruction(path):
        return binding["digest"]
    try:
        content = Path(path).read_bytes()
    except OSError as error:
        msg = f"could not hash planner-owned provenance file {path}: {error}"
        raise ValueError(msg) from error
    return digest_bytes(content)


def _resolved_provenance(
    *, skill_path: str, static_references: Sequence[str], skill_digest: str = "", reference_digests: Sequence[tuple[str, str]] = ()
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Derive provenance from resolved files, retaining typed fixture identities only when files are absent."""
    skill_file = Path(skill_path)
    resolved_skill_digest = _file_identity_digest(skill_path) if skill_file.is_file() else skill_digest
    reference_paths = tuple(static_references)
    if all(Path(path).is_file() for path in reference_paths):
        resolved_reference_digests = tuple((path, _file_identity_digest(path)) for path in reference_paths)
    else:
        resolved_reference_digests = tuple(reference_digests)
    if not _nonempty_text(resolved_skill_digest):
        msg = f"planned node skill provenance is unavailable: {skill_path}"
        raise ValueError(msg)
    if tuple(path for path, _ in resolved_reference_digests) != reference_paths or any(
        not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in resolved_reference_digests
    ):
        msg = f"planned node reference provenance does not match its static references: {skill_path}"
        raise ValueError(msg)
    return resolved_skill_digest, resolved_reference_digests


def _bind_worker_node_provenance(node: WorkerNode) -> WorkerNode:
    """Return a worker with digests bound to its skill and static references."""
    skill_digest, reference_digests = _resolved_provenance(
        skill_path=node.skill_path, static_references=node.static_references, skill_digest=node.skill_digest, reference_digests=node.reference_digests
    )
    return replace(node, skill_digest=skill_digest, reference_digests=reference_digests)


def _bind_reused_review_provenance(identity: ReusedReviewEvidencePlan) -> ReusedReviewEvidencePlan:
    """Bind the reused review identity to its skill bytes and static reference digests."""
    skill_digest, reference_digests = _resolved_provenance(
        skill_path=identity.skill_path,
        static_references=identity.static_references,
        skill_digest=identity.skill_digest,
        reference_digests=identity.reference_digests,
    )
    return replace(identity, skill_digest=skill_digest, reference_digests=reference_digests)


def _validator_static_references(skill_path: str) -> tuple[str, ...]:
    """Return the required graph-dispatched validator contract paths."""
    skill_dir = Path(skill_path).parent
    return (str(skill_dir / "references" / "graph-dispatch.md"),)


def _partition_execution_epochs(nodes: Sequence[WorkerNode], budget: WorkerBudget) -> tuple[ExecutionEpoch, ...]:
    """Partition a complete schedule without dropping any applicable node."""
    usable_capacity = budget.total - budget.recovery_finalization_reserve
    if usable_capacity < 1:
        msg = "worker budget and reserve must leave capacity for one graph node"
        raise ValueError(msg)
    return tuple(
        ExecutionEpoch(
            ordinal=ordinal,
            node_ids=tuple(node.node_id for node in nodes[offset : offset + usable_capacity]),
            worker_budget=budget.total,
            recovery_finalization_reserve=budget.recovery_finalization_reserve,
            requires_fresh_root=ordinal > 1,
        )
        for ordinal, offset in enumerate(range(0, len(nodes), usable_capacity), start=1)
    )


def plan_graph(  # noqa: PLR0913
    review_requirements: Sequence[ReviewRequirement],
    validation_requirements: Sequence[ValidationRequirement],
    synthesis_nodes: Sequence[WorkerNode],
    *,
    additional_nodes: Sequence[WorkerNode] = (),
    budget: WorkerBudget | None = None,
    routing_assessment: RoutingLedgerAssessment | None = None,
    validator_skill_path: str | None = None,
    validator_skill_digest: str = "",
    validator_reference_digests: tuple[tuple[str, str], ...] = (),
    execution_profile: str = "grouped",
    delivery_profile: str | None = None,
    independent_review_after_audits: bool = False,
    captured_path_line_bounds: tuple[tuple[str, int], ...] = (),
    captured_python_example_paths: tuple[str, ...] | None = None,
    routing_decisions: tuple[RoutingDecision, ...] = (),
    path_inventory: dict[str, Any] | None = None,
    capture: dict[str, Any] | None = None,
    pre_review_validation_requirement_ids: tuple[str, ...] = (),
    review_lifecycle: ReviewLifecycle | None = None,
    control_root: Path | None = None,
    repository_root: Path | None = None,
) -> GraphPlan:
    """Schedule the review, validation, and synthesis nodes for one execution profile.

    For a new lifecycle, an explicit repository_root creates run-control files
    under the external control_root or a temporary directory. Omitting the
    repository root leaves a new plan unbound. A supplied lifecycle retains its binding.
    """
    execution_profile = ExecutionProfile.parse(execution_profile)
    budget = budget or WorkerBudget()
    if type(independent_review_after_audits) is not bool:
        msg = "independent_review_after_audits must be a boolean"
        raise ValueError(msg)
    budget.require_planning_capacity()
    captured_path_line_bounds = _normalized_line_bounds(captured_path_line_bounds)

    reused_evidence_ids = tuple(evidence_id for _requirement_id, evidence_id in (routing_assessment.exact_reused_review_evidence if routing_assessment else ()))
    reserved_node_ids = _reserved_node_ids(reused_evidence_ids)
    audit_nodes, requirement_to_node = coalesce_review_requirements(review_requirements, reserved_node_ids=tuple(reserved_node_ids))
    validation_units, evidence_mapping = coalesce_validation_requirements(validation_requirements, reserved_node_ids=tuple(reserved_node_ids))
    if not any(unit.baseline for unit in validation_units):
        msg = (
            "bounded review graphs require at least one baseline validation unit: set validation_requirements[i].baseline=true "
            "on the repository check (for example just ci). This flag does not select baseline review scope; "
            "keep requested_scope=branch for a branch review"
        )
        raise ValueError(msg)
    declared_validation_ids = {item.requirement_id for item in validation_requirements}
    missing_validation_ids = sorted(
        {requirement_id for item in review_requirements for requirement_id in item.validation_requirement_ids if requirement_id not in declared_validation_ids}
    )
    if missing_validation_ids:
        msg = "review requirements reference undeclared validation requirements: " + ", ".join(missing_validation_ids)
        raise ValueError(msg)
    declared_synthesis_ids = {node.node_id for node in synthesis_nodes}
    missing_synthesis_ids = sorted(
        {
            item.synthesis_dependency
            for item in review_requirements
            if item.synthesis_dependency is not None and item.synthesis_dependency not in declared_synthesis_ids
        }
    )
    if missing_synthesis_ids:
        msg = "review requirements reference undeclared synthesis nodes: " + ", ".join(missing_synthesis_ids)
        raise ValueError(msg)
    routed_synthesis_ids = {item.synthesis_dependency for item in review_requirements if item.synthesis_dependency is not None}
    if len(routed_synthesis_ids) > 1 and not any(node.skill_id == "repository-production-review" for node in synthesis_nodes):
        msg = "multi-surface review graphs require a fresh repository-production-review synthesis node"
        raise ValueError(msg)
    normalized_additional_nodes = _additional_nodes(additional_nodes)
    resolved_validator_skill_path = validator_skill_path or str((DEFAULT_SKILL_ROOT / "review-validator" / "SKILL.md").resolve())
    validator_static_references = (
        tuple(path for path, _ in validator_reference_digests) if validator_reference_digests else _validator_static_references(resolved_validator_skill_path)
    )
    resolved_validator_skill_digest, resolved_validator_reference_digests = _resolved_provenance(
        skill_path=resolved_validator_skill_path,
        static_references=validator_static_references,
        skill_digest=validator_skill_digest,
        reference_digests=validator_reference_digests,
    )
    all_nodes = tuple(
        _bind_worker_node_provenance(node)
        for node in (
            *audit_nodes,
            *_validation_nodes(
                validation_units,
                skill_path=resolved_validator_skill_path,
                skill_digest=resolved_validator_skill_digest,
                reference_digests=resolved_validator_reference_digests,
            ),
            *normalized_additional_nodes,
            *_synthesis_nodes(synthesis_nodes, audit_nodes, review_requirements, validation_units, normalized_additional_nodes),
        )
    )
    early = _pre_review_validation_nodes(validation_units, pre_review_validation_requirement_ids)
    executable_evidence_ids = {_expected_planned_evidence_id(node) for node in all_nodes}
    evidence_overlap = tuple(sorted(executable_evidence_ids & set(reused_evidence_ids)))
    if evidence_overlap:
        msg = "exactly reused evidence identities overlap executable nodes: " + ", ".join(evidence_overlap)
        raise ValueError(msg)
    validate_worker_dag(all_nodes)
    scheduled = _schedule_with_barriers(all_nodes, early, independent_review_after_audits=independent_review_after_audits)
    epochs = _partition_execution_epochs(scheduled, budget) if execution_profile in {"isolated", "isolated-only", "mixed"} else ()
    current_epoch_ids = epochs[0].node_ids if epochs else ()
    selected_node_ids = {node.node_id for node in scheduled}
    selected_units = tuple(unit.node_id for unit in validation_units if unit.node_id in selected_node_ids)
    selected_synthesis = tuple(node.node_id for node in scheduled if node.mode == "synthesis")
    plan = GraphPlan(
        capture_request=deepcopy(capture) if capture is not None else {},
        execution_profile=execution_profile,
        worker_budget=budget.total,
        recovery_finalization_reserve=budget.recovery_finalization_reserve,
        selected_review_requirements=(
            routing_assessment.selected_requirement_ids
            if routing_assessment is not None
            else tuple(sorted(item.requirement_id for item in review_requirements))
        ),
        complete_node_count=len(all_nodes),
        actual_worker_nodes=scheduled,
        execution_epochs=epochs,
        current_epoch_node_ids=current_epoch_ids,
        requires_continuation=len(epochs) > 1,
        coalesced_validation_units=validation_units,
        selected_validation_units=selected_units,
        synthesis_nodes=selected_synthesis,
        requirement_to_node=tuple(
            sorted((*requirement_to_node, *((requirement_id, node.node_id) for node in normalized_additional_nodes for requirement_id in node.requirement_ids)))
        ),
        validation_evidence_mapping=evidence_mapping,
        captured_path_line_bounds=captured_path_line_bounds,
        captured_python_example_paths=captured_python_example_paths,
        routing_catalog_closed=routing_assessment.catalog_closed if routing_assessment is not None else False,
        consulted_routers=routing_assessment.consulted_routers if routing_assessment is not None else (),
        routing_decisions=routing_decisions,
        exact_reused_review_evidence=routing_assessment.exact_reused_review_evidence if routing_assessment is not None else (),
        reused_review_identities=routing_assessment.reused_review_identities if routing_assessment is not None else (),
        user_excluded_catalog_ids=routing_assessment.user_excluded_catalog_ids if routing_assessment is not None else (),
        routing_completion_blockers=routing_assessment.completion_blocking_catalog_ids if routing_assessment is not None else (),
        dispatch_allowed=routing_assessment.feasible if routing_assessment is not None else True,
        blockers=routing_assessment.blockers if routing_assessment is not None else (),
        captured_path_inventory=deepcopy(path_inventory) if path_inventory is not None else {},
        pre_review_validation_nodes=early,
        review_lifecycle=review_lifecycle or ReviewLifecycle(),
        delivery_profile=delivery_profile,
        independent_review_after_audits=independent_review_after_audits,
    )
    return _initialize_plan_control(plan, control_root=control_root, repository_root=repository_root) if review_lifecycle is None else plan


def _initialize_plan_control(plan: GraphPlan, *, control_root: Path | None, repository_root: Path | None) -> GraphPlan:
    """Issue shared authority for initialized plans while retaining unbound drafts as data."""
    repository = _validated_repository_root(repository_root)
    if repository is None:
        return plan
    binding = issue_run_control(asdict(plan), repository=repository, root=control_root)
    return replace(plan, review_lifecycle=replace(plan.review_lifecycle, run_control=binding))


def _nonempty_text(value: object) -> bool:
    """Check whether a value is a string containing at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def _runtime_isinstance(value: object, expected: type) -> bool:
    """Check evidence fields without trusting unenforced dataclass annotations."""
    return isinstance(value, expected)


def _current_evidence_schema(value: object) -> bool:
    """Recognize the current integer evidence version at each ingress."""
    return isinstance(value, int) and not isinstance(value, bool) and value == EVIDENCE_SCHEMA_VERSION


def _has_three_fingerprints(values: Sequence[object]) -> bool:
    """Check that all three source identity fields are present and nonblank."""
    return len(values) == 3 and all(_nonempty_text(value) for value in values)


def _duplicate_values(values: Sequence[str]) -> tuple[str, ...]:
    """Return each repeated value once, in sorted order for stable diagnostics."""
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return tuple(sorted(duplicates))


def _identifier_tuple_blockers(values: Sequence[str], *, label: str) -> tuple[str, ...]:
    """Report blank and duplicate identifiers within the labeled sequence."""
    blockers: list[str] = []
    if any(not _nonempty_text(value) for value in values):
        blockers.append(f"{label} must be non-empty strings")
    if _duplicate_values(values):
        blockers.append(f"{label} must be unique")
    return tuple(blockers)


def graph_plan_digest(plan: GraphPlan) -> str:
    """Bind journals and dispatches to the complete serialized plan."""
    return digest_json(asdict(plan))


def validate_isolation_root(isolation_root: str, repository_root: Path) -> None:
    """Reject isolation roots overlapping the captured repository before execution."""
    root = Path(isolation_root).resolve(strict=False)
    repository = repository_root.resolve()
    if root.is_relative_to(repository) or repository.is_relative_to(root):
        msg = f"isolated validation root overlaps the captured repository: {root}; use an external copied tree or worktree"
        raise ValueError(msg)


class NativeHeadings:
    """Line-indexed level-two headings from a single decoded native report."""

    def __init__(self, text: str) -> None:
        """Index every level-two heading, retaining duplicate positions for diagnostics."""
        self.lines = text.splitlines()
        self.positions: dict[str, list[int]] = {}
        for index, line in enumerate(self.lines):
            if line.startswith("## "):
                self.positions.setdefault(line, []).append(index)

    def heading_blockers(self, expected_heading: str, required_sections: Sequence[str]) -> tuple[str, ...]:
        """Require the exact top heading and one occurrence of each required section in order."""
        blockers: list[str] = []
        if not self.lines or self.lines[0] != expected_heading:
            blockers.append(f"native result top heading must be exactly {expected_heading}")
        if unexpected := self.positions.keys() - required_sections:
            blockers.append("native result contains unexpected level-two sections: " + ", ".join(sorted(unexpected)))
        prior_position = -1
        for heading in required_sections:
            positions = self.positions.get(heading, [])
            if len(positions) != 1:
                blockers.append(f"native result must contain exactly one {heading} section")
                continue
            if positions[0] <= prior_position:
                blockers.append(f"native result section is out of order: {heading}")
            prior_position = positions[0]
        return tuple(blockers)

    def section_bodies(self, required_sections: Sequence[str]) -> tuple[Mapping[str, str] | None, tuple[str, ...]]:
        """Extract bounded section bodies up to the final machine-evidence heading."""
        if any(len(self.positions.get(heading, ())) != 1 for heading in required_sections):
            return None, ()
        section_bodies: dict[str, str] = {}
        blockers: list[str] = []
        for heading, following in pairwise(required_sections):
            start = self.positions[heading][0] + 1
            body = "\n".join(self.lines[start : self.positions[following][0]]).strip()
            if len(body.encode("utf-8")) > MAX_NATIVE_SECTION_BYTES:
                blockers.append(f"native result {heading} section exceeds the maximum size")
            section_bodies[heading] = body
        return section_bodies, tuple(blockers)

    def preamble(self, first_section: str) -> tuple[str | None, tuple[str, ...]]:
        """Extract the bounded body between the exact H1 and first required H2."""
        positions = self.positions.get(first_section, ())
        if len(positions) != 1:
            return None, ()
        body = "\n".join(self.lines[1 : positions[0]]).strip()
        if len(body.encode("utf-8")) > MAX_NATIVE_SECTION_BYTES:
            return None, ("native result header exceeds the maximum size",)
        return body, ()


def _native_json_block(text: str) -> tuple[Mapping[str, Any] | None, tuple[str, ...]]:
    """Extract the canonical evidence object and return diagnostics for malformed or noncanonical blocks."""
    blockers: list[str] = []
    if text.count(NATIVE_EVIDENCE_BLOCK_OPEN) != 1:
        return None, (f"native result must contain exactly one canonical evidence block for schema {EVIDENCE_SCHEMA_VERSION}",)
    marker_start = text.find(NATIVE_EVIDENCE_BLOCK_OPEN)
    if marker_start < text.rfind("## Machine Evidence"):
        blockers.append("native result evidence block must appear under the Machine Evidence section")
    block_start = marker_start + len(NATIVE_EVIDENCE_BLOCK_OPEN)
    block_end = text.find(NATIVE_EVIDENCE_BLOCK_CLOSE, block_start)
    if block_end < 0:
        return None, (*blockers, "native result evidence block is truncated")
    if text[block_end + len(NATIVE_EVIDENCE_BLOCK_CLOSE) :].strip():
        blockers.append("native result evidence block must end the artifact")
    raw_block = text[block_start:block_end]
    if len(raw_block.encode("utf-8")) > MAX_NATIVE_EVIDENCE_BLOCK_BYTES:
        return None, (*blockers, "native result evidence block exceeds the maximum size")
    try:
        parsed = parse_json_value(raw_block)
    except ValueError:
        return None, (*blockers, "native result evidence block is not valid JSON")
    if not isinstance(parsed, Mapping):
        return None, (*blockers, "native result evidence block must be a JSON object")
    try:
        canonical = canonical_json(parsed)
    except RecursionError:
        canonical = None
        blockers.append("native result evidence block exceeds the nesting limit")
    if canonical is not None and raw_block != canonical:
        blockers.append("native result evidence block is not canonical JSON")
    return parsed, tuple(blockers)


@dataclass(frozen=True, slots=True)
class _NativeResult:
    """The envelope, preamble, and sections extracted from one worker artifact."""

    payload: Mapping[str, Any]
    preamble: str
    sections: Mapping[str, str]


def _parse_native_result(content: bytes, *, expected_heading: str, required_sections: Sequence[str]) -> tuple[_NativeResult | None, tuple[str, ...]]:
    """Parse one bounded canonical evidence block from a native Markdown result."""
    if len(content) > MAX_NATIVE_RESULT_BYTES:
        return None, ("native result exceeds the maximum artifact size",)
    try:
        text = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None, ("native result is not valid UTF-8",)
    headings = NativeHeadings(text)
    heading_blockers = headings.heading_blockers(expected_heading, required_sections)
    preamble, preamble_blockers = headings.preamble(required_sections[0])
    section_bodies, section_blockers = headings.section_bodies(required_sections)
    payload, block_blockers = _native_json_block(text)
    blockers = (*heading_blockers, *preamble_blockers, *section_blockers, *block_blockers)
    if payload is None or preamble is None or section_bodies is None:
        return None, blockers
    return _NativeResult(payload, preamble, section_bodies), blockers


def _native_identifier_list_blockers(value: object, *, field_name: str) -> tuple[str, ...]:
    """Check a native evidence array for bounded length and unique, nonblank identifiers."""
    if not isinstance(value, list):
        return (f"native result evidence {field_name} must be an array",)
    if len(value) > MAX_NATIVE_IDENTIFIER_COUNT:
        return (f"native result evidence {field_name} exceeds the item limit",)
    if any(not isinstance(item, str) or not item.strip() or len(item) > MAX_NATIVE_IDENTIFIER_LENGTH for item in value):
        return (f"native result evidence {field_name} must contain bounded non-empty strings",)
    if _duplicate_values(tuple(value)):
        return (f"native result evidence {field_name} must contain unique strings",)
    return ()


def _native_payload_shape_blockers(payload: Mapping[str, Any], *, expected_keys: frozenset[str]) -> tuple[str, ...]:
    """Compare the envelope with the expected keys and check its version and identity fields."""
    blockers: list[str] = []
    observed_keys = frozenset(payload)
    if observed_keys != expected_keys:
        missing = sorted(expected_keys - observed_keys)
        extra = sorted(observed_keys - expected_keys)
        detail: list[str] = []
        if missing:
            detail.append("missing " + ", ".join(missing))
        if extra:
            detail.append("unexpected " + ", ".join(extra))
        blockers.append("native result evidence fields do not match schema: " + "; ".join(detail))
    if not _current_evidence_schema(payload.get("schema_version")):
        blockers.append(f"native result evidence schema must be exactly {EVIDENCE_SCHEMA_VERSION}")
    bool_fields = ("source_mutated", "git_mutated")
    blockers.extend(f"native result evidence {field_name} must be a boolean" for field_name in bool_fields if not isinstance(payload.get(field_name), bool))
    list_fields = ("requirement_ids", "finding_ids", "validation_requirement_ids", "predecessor_evidence_ids", "handoff_ids", "inspected_paths")
    for field_name in list_fields:
        if field_name in expected_keys:
            blockers.extend(_native_identifier_list_blockers(payload.get(field_name), field_name=field_name))
    scalar_fields = expected_keys - {"schema_version", *bool_fields, *list_fields}
    for field_name in scalar_fields:
        value = payload.get(field_name)
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_NATIVE_IDENTIFIER_LENGTH:
            blockers.append(f"native result evidence {field_name} must be a bounded non-empty string")
    return tuple(blockers)


def _native_field_values(body: str, label: str, *, indent: str = "") -> tuple[str, ...]:
    """Collect values from matching labeled bullet lines at the specified indentation, in document order."""
    prefix = f"{indent}- {label}: "
    return tuple(line[len(prefix) :].strip() for line in body.splitlines() if line.startswith(prefix))


def _native_values_blockers(body: str, *, section: str, label: str, expected: Sequence[str], indent: str = "") -> tuple[str, ...]:
    """Compare the ordered values of a report field with the corresponding evidence envelope."""
    observed = _native_field_values(body, label, indent=indent)
    if observed != tuple(expected):
        return (f"native result {section} {label} values do not match its evidence envelope",)
    return ()


def _native_header_blockers(body: str, *, result_kind: str, expected_fields: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    """Require one exact ordered native result header without accepting prose aliases."""
    blockers: list[str] = []
    for label, expected in expected_fields:
        blockers.extend(_native_values_blockers(body, section=f"{result_kind} header", label=label, expected=(expected,)))
    expected_lines = tuple(f"- {label}: {expected}" for label, expected in expected_fields)
    if tuple(body.splitlines()) != expected_lines:
        blockers.append(f"native result {result_kind} header fields are incomplete, duplicated, unexpected, or out of order")
    return tuple(blockers)


def _native_record_fields(body: str, *, section: str, labels: Sequence[str], indent: str = "  ") -> tuple[Mapping[str, str], tuple[str, ...]]:
    """Parse one strict ordered bullet record with exactly one value per label."""
    blockers: list[str] = []
    fields: dict[str, str] = {}
    for label in labels:
        values = _native_field_values(body, label, indent=indent)
        if len(values) != 1 or not values[0]:
            blockers.append(f"native result {section} {label} is missing, duplicated, or empty")
        else:
            fields[label] = values[0]
    expected_prefixes = tuple(f"{indent}- {label}: " for label in labels)
    lines = tuple(body.splitlines())
    if len(lines) != len(expected_prefixes) or any(not line.startswith(prefix) for line, prefix in zip(lines, expected_prefixes, strict=False)):
        blockers.append(f"native result {section} fields are incomplete, duplicated, unexpected, or out of order")
    return fields, tuple(blockers)


def _native_nonempty_section_blockers(body: str, *, section: str) -> tuple[str, ...]:
    """Flag a required evidence section that is empty or contains only the absence marker."""
    if not body or body == "none":
        return (f"native result {section} section must contain concrete evidence",)
    return ()


def _native_records(body: str, label: str) -> tuple[tuple[str, str], ...]:
    """Split a report section into labeled records, preserving the text associated with each label."""
    lines = body.splitlines()
    prefix = f"- {label}:"
    positions = tuple(index for index, line in enumerate(lines) if line == prefix or line.startswith(prefix + " "))
    records: list[tuple[str, str]] = []
    for ordinal, position in enumerate(positions):
        end = positions[ordinal + 1] if ordinal + 1 < len(positions) else len(lines)
        records.append((lines[position][len(prefix) :].strip(), "\n".join(lines[position + 1 : end])))
    return tuple(records)


def _native_mutation_blockers(  # noqa: PLR0913
    body: str, *, section: str, source_label: str, git_label: str, source_mutated: bool, git_mutated: bool
) -> tuple[str, ...]:
    """Check that the source and Git mutation declarations agree with the evidence flags."""
    blockers: list[str] = []
    source_values = _native_field_values(body, source_label)
    source_matches = len(source_values) == 1 and bool(source_values[0]) and ((source_values[0] != "none") if source_mutated else (source_values[0] == "none"))
    if not source_matches:
        blockers.append(f"native result {section} source mutation does not match its evidence envelope")
    blockers.extend(_native_values_blockers(body, section=section, label=git_label, expected=("yes" if git_mutated else "no",)))
    return tuple(blockers)


def _native_routing_discovery_blockers(body: str, evidence: ReviewEvidence, *, section: str) -> tuple[str, ...]:
    """Compare handoff IDs and their discovery details with the worker's reported evidence."""
    records = _native_records(body, "Handoff ID")
    blockers: list[str] = []
    if tuple(handoff_id for handoff_id, _record in records) != evidence.handoff_ids:
        blockers.append(f"native review result {section} handoff IDs do not match its evidence envelope")
        return tuple(blockers)
    if tuple(discovery.handoff_id for discovery in evidence.routing_discoveries) != evidence.handoff_ids:
        blockers.append("review evidence routing discoveries do not map every handoff ID exactly")
        return tuple(blockers)
    for discovery, (_handoff_id, record) in zip(evidence.routing_discoveries, records, strict=True):
        blockers.extend(_native_values_blockers(record, section=section, label="Catalog ID", expected=(discovery.catalog_id,), indent="  "))
        blockers.extend(_native_values_blockers(record, section=section, label="Observed trigger", expected=(discovery.evidence,), indent="  "))
    return tuple(blockers)


def _native_fingerprint_proof_blockers(body: str, fingerprints: FingerprintEvidence) -> tuple[str, ...]:
    """Check the expected and observed fingerprint groups against the recorded source identities."""
    blockers: list[str] = []
    lines = body.splitlines()
    group_positions = tuple(tuple(index for index, line in enumerate(lines) if line == heading) for heading in ("- Expected:", "- Before:", "- After:"))
    if any(len(matches) != 1 for matches in group_positions) or tuple(matches[0] for matches in group_positions) != tuple(
        sorted(matches[0] for matches in group_positions)
    ):
        blockers.append("native independent result Fingerprint Proof groups are incomplete or out of order")
    for ordinal, label in enumerate(("Scope fingerprint", "Worktree fingerprint", "Repository state fingerprint")):
        blockers.extend(
            _native_values_blockers(
                body,
                section="Fingerprint Proof",
                label=label,
                expected=(fingerprints.expected[ordinal], fingerprints.before[ordinal], fingerprints.after[ordinal]),
                indent="  ",
            )
        )
    return tuple(blockers)


def _independent_finding_location_matches_dispatch(location: str, planned_paths: Sequence[str], planned_path_line_bounds: Sequence[tuple[str, int]]) -> bool:
    """Check that a reported file and its optional line range fall within the independent review assignment."""
    if len(location) >= 2 and location.startswith("`") and location.endswith("`"):
        location = location[1:-1]
    if len(location) > MAX_NATIVE_IDENTIFIER_LENGTH:
        return False
    line_bounds = dict(planned_path_line_bounds)
    if location in planned_paths:
        return location in line_bounds
    path, separator, line_range = location.rpartition(":")
    if separator != ":" or path not in planned_paths or path not in line_bounds:
        return False
    match = re.fullmatch(r"([1-9]\d*)(?:-([1-9]\d*))?", line_range)
    if match is None:
        return False
    start = int(match.group(1))
    end = match.group(2)
    final = int(end) if end is not None else start
    return start <= final <= line_bounds[path]


def _independent_finding_blockers(body: str, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> tuple[str, ...]:
    """Check finding IDs, locations, and required explanatory fields against the independent review dispatch."""
    records = _native_records(body, "ID")
    if tuple(finding_id for finding_id, _ in records) != evidence.finding_ids:
        return ("native independent result finding IDs do not match its evidence envelope",)
    blockers: list[str] = []
    labels = ("Severity", "Location", "Summary", "Evidence", "Impact", "Owner", "Remediation")
    for finding_id, record_body in records:
        fields, field_blockers = _native_record_fields(record_body, section=f"independent Finding {finding_id}", labels=labels)
        blockers.extend(field_blockers)
        severity = fields.get("Severity")
        if severity is not None and severity not in {"P0", "P1", "P2", "P3"}:
            blockers.append(f"native independent result Finding {finding_id} has an invalid severity")
        location = fields.get("Location")
        if location is not None and not _independent_finding_location_matches_dispatch(
            location, expectation.planned_paths, expectation.planned_path_line_bounds
        ):
            blockers.append(f"native independent result Finding {finding_id} location is outside its trusted dispatched path line bounds")
        for label in ("Summary", "Evidence", "Impact", "Owner", "Remediation"):
            value = fields.get(label)
            if value is not None and value == "none":
                blockers.append(f"native independent result Finding {finding_id} {label} must contain concrete evidence")
    return tuple(blockers)


def _ordinary_finding_blockers(body: str, evidence: ReviewEvidence) -> tuple[str, ...]:
    """Compare ordinary finding records with the envelope and check their required fields."""
    records = _native_records(body, "ID")
    if tuple(finding_id for finding_id, _ in records) != evidence.finding_ids:
        return ("native review result finding IDs do not match its evidence envelope",)
    blockers: list[str] = []
    labels = ("Severity", "Location", "Summary", "Evidence", "Remediation")
    for finding_id, record_body in records:
        fields, field_blockers = _native_record_fields(record_body, section=f"Finding {finding_id}", labels=labels)
        blockers.extend(field_blockers)
        severity = fields.get("Severity")
        if severity is not None and severity not in {"P0", "P1", "P2", "P3"}:
            blockers.append(f"native review result Finding {finding_id} has an invalid severity")
        for label in ("Location", "Summary", "Evidence", "Remediation"):
            value = fields.get(label)
            if value is not None and (value == "none" or len(value) > MAX_NATIVE_IDENTIFIER_LENGTH):
                blockers.append(f"native review result Finding {finding_id} {label} must contain bounded concrete evidence")
    return tuple(blockers)


def _native_repository_path_list(value: str, *, label: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse the report's portable path list, treating the literal 'none' as an empty list."""
    if value == "none":
        return (), ()
    raw_paths = tuple(item[1:-1] if len(item) >= 2 and item.startswith("`") and item.endswith("`") else item for item in value.split(", "))
    try:
        paths = _normalized_repository_paths(raw_paths, label=label)
    except ValueError:
        return (), (f"native result {label} must contain unique portable repository-relative paths",)
    return paths, ()


def _fix_change_record_blockers(change_id: str, record_body: str, *, expected_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract changed paths and report missing change details or a mismatched change ID."""
    blockers: list[str] = []
    if change_id != expected_id:
        blockers.append("native fix result Change IDs do not match the ordered node identity")
    labels = ("Finding IDs", "Files", "What changed", "Why", "Contract preserved")
    fields, field_blockers = _native_record_fields(record_body, section=f"Change {change_id}", labels=labels)
    blockers.extend(field_blockers)
    files = fields.get("Files")
    paths: tuple[str, ...] = ()
    if files is not None:
        paths, file_blockers = _native_repository_path_list(files, label=f"Change {change_id} Files")
        blockers.extend(file_blockers)
    if fields.get("Finding IDs") == "none":
        blockers.append(f"native fix result Change {change_id} must identify a finding or incidental change")
    blockers.extend(
        f"native fix result Change {change_id} {label} must contain concrete evidence"
        for label in ("What changed", "Why", "Contract preserved")
        if fields.get(label) == "none"
    )
    return paths, tuple(blockers)


def _fix_change_blockers(state_verification: str, changes: str, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> tuple[str, ...]:
    """Reconcile a fix worker's change records with its declared changed paths and state verification."""
    if expectation.mode != "fix":
        return ()
    blockers: list[str] = []
    changed_values = _native_field_values(state_verification, "Changed repository paths")
    if len(changed_values) != 1:
        return ("native fix result must report changed repository paths exactly once",)
    changed_paths, path_blockers = _native_repository_path_list(changed_values[0], label="Changed repository paths")
    blockers.extend(path_blockers)
    if evidence.source_mutated is not bool(changed_paths):
        blockers.append("native fix result changed paths contradict its source-mutation evidence")
    unauthorized = tuple(path for path in changed_paths if path not in expectation.planned_paths)
    if unauthorized:
        blockers.append("native fix result changed paths are outside planner authorization: " + ", ".join(unauthorized))
    if not evidence.source_mutated:
        return tuple(blockers)

    records = _native_records(changes, "Change ID")
    if not records:
        blockers.append("native fix result Changes section omits structured change records")
        return tuple(blockers)
    reported_paths: set[str] = set()
    for ordinal, (change_id, record_body) in enumerate(records, start=1):
        paths, record_blockers = _fix_change_record_blockers(change_id, record_body, expected_id=f"{evidence.node_id}-change-{ordinal}")
        reported_paths.update(paths)
        blockers.extend(record_blockers)
    if reported_paths != set(changed_paths):
        blockers.append("native fix result Changes files do not match its changed repository paths")
    return tuple(blockers)


def _native_metadata_transition_blockers(body: str, fingerprints: FingerprintEvidence, *, section: str) -> tuple[str, ...]:
    """Require the bound metadata-transition reference in native evidence."""
    if _native_field_values(body, "External metadata transitions"):
        return (f"native result {section} contains unsupported inline metadata transitions",)
    label = "External metadata transitions reference"
    if not fingerprints.metadata_transitions:
        return (f"native result {section} claims absent metadata transitions",) if _native_field_values(body, label) else ()
    expected = canonical_json(metadata_transition_reference(fingerprints.metadata_transitions))
    return _native_values_blockers(body, section=section, label=label, expected=(expected,))


def _native_state_verification_blockers(body: str, fingerprints: FingerprintEvidence, *, status: str, changed_as_reported: bool = False) -> tuple[str, ...]:
    """Compare observed fingerprints and verification results with the reported state transition."""
    blockers = list(_native_metadata_transition_blockers(body, fingerprints, section="State Verification"))
    for ordinal, label in enumerate(("Observed scope fingerprint", "Observed worktree fingerprint", "Observed repository state fingerprint")):
        blockers.extend(
            _native_values_blockers(
                body, section="State Verification", label=label, expected=(fingerprints.before[ordinal], fingerprints.after[ordinal]), indent="  "
            )
        )
    results = _native_field_values(body, "Result", indent="  ")
    if status != "blocked":
        expected_results = ("matched", "changed-as-reported" if changed_as_reported else "matched")
        if results != expected_results:
            blockers.append("native result State Verification results do not match its evidence envelope")
    elif len(results) != 2 or any(result not in {"matched", "mismatched", "blocked", "changed-as-reported"} for result in results):
        blockers.append("native blocked result State Verification results are incomplete")
    return tuple(blockers)


def _coverage_reuse_native_blockers(scope: str, context: dict[str, Any] | None) -> tuple[str, ...]:
    """Require the reference emitted for the bound coverage proof."""
    blockers: list[str] = []
    if context is not None:
        blockers.extend(
            _native_values_blockers(scope, section="Scope Inspected", label="Coverage reuse reference", expected=(canonical_json(coverage_reference(context)),))
        )
        if _native_field_values(scope, "Coverage reuse"):
            blockers.append("native result contains unsupported inline Coverage reuse")
    elif _native_field_values(scope, "Coverage reuse reference") or _native_field_values(scope, "Coverage reuse"):
        blockers.append("native result claims coverage reuse absent from its expectation")
    return tuple(blockers)


def _scope_provenance_blockers(scope: str, expectation: ReviewEvidenceExpectation) -> tuple[str, ...]:
    """Require compact scope references to match the complete bound metadata."""
    payload = expectation.canonical_worker_payload
    if payload is None or expectation.mode == "independent-review":
        reference = _native_field_values(scope, "Audit input identity reference")
        blockers = list(_coverage_reuse_native_blockers(scope, expectation.coverage_reuse))
        if expectation.mode != "independent-review" and _native_field_values(scope, "Dependency/context reads reference"):
            blockers.append("native review context reference requires independent worker context paths")
        expected_worker_refs = () if payload is None else (canonical_json(worker_payload_reference(payload)),)
        if _native_field_values(scope, "Worker payload reference") != expected_worker_refs or (
            reference and (expectation.mode != "independent-review" or expectation.audit_input_identity is None)
        ):
            return ("native review provenance reference lacks its bound canonical worker payload",)
        if expectation.audit_input_identity is None and _native_field_values(scope, "Audit input identity"):
            blockers.append("native review provenance contains an unbound audit input identity")
        if expectation.audit_input_identity is not None:
            identity = audit_input_reference(expectation.audit_input_identity) if reference else audit_inputs_document(expectation.audit_input_identity)
            serialized = canonical_json(identity)
            label = "Audit input identity reference" if reference else "Audit input identity"
            blockers.extend(_native_values_blockers(scope, section="Scope Inspected", label=label, expected=(serialized,)))
            if reference and _native_field_values(scope, "Audit input identity"):
                blockers.append("native review provenance contains competing audit input identities")
        return tuple(blockers)
    return _compact_scope_blockers(scope, expectation, payload)


def _compact_scope_blockers(scope: str, expectation: ReviewEvidenceExpectation, payload: dict[str, Any]) -> tuple[str, ...]:
    """Verify the exact summary and its mode-specific evidence against the retained payload."""
    inputs = expectation.audit_input_identity
    if expectation.mode == "synthesis":
        if inputs is not None or expectation.coverage_reuse is not None:
            return ("synthesis provenance cannot claim audit inputs or coverage reuse",)
        expected = review_scope_body(payload, mode="synthesis", audit_inputs=None, coverage_reuse=None, compact=True)
        return () if scope == expected else ("native synthesis provenance reference or summary differs from its bound metadata",)
    if expectation.mode != "audit" or inputs is None:
        return ("compact review provenance requires an audit payload and bound input identity",)
    if payload.get("files_inspected") != list(inputs.inspected_paths) or payload.get("nearby_contract_owners") != list(inputs.nearby_contract_owners):
        return ("compact review provenance differs from its audit input identity",)
    if inputs.inherited_paths and (
        inputs.inherited_paths != reused_paths(expectation.coverage_reuse)
        or inputs.inherited_dependency_paths != reused_dependency_paths(expectation.coverage_reuse)
    ):
        return ("inherited audit paths or dependencies differ from the compiler-bound coverage proof",)
    expected = review_scope_body(payload, mode=expectation.mode, audit_inputs=inputs, coverage_reuse=expectation.coverage_reuse, compact=True)
    prefixes = ("- Coverage reuse:", "- Coverage reuse reference:")
    # Coverage proof fields have their own
    # exact verifier. Compare the rest of the provenance independently.
    actual_lines = [line for line in scope.splitlines() if not line.startswith(prefixes)]
    expected_lines = [line for line in expected.splitlines() if not line.startswith(prefixes)]
    return (
        *_coverage_reuse_native_blockers(scope, expectation.coverage_reuse),
        *(("native review provenance reference or summary differs from its bound metadata",) if actual_lines != expected_lines else ()),
    )


def _skill_loading_fields(expectation: ReviewEvidenceExpectation | ValidationEvidenceExpectation) -> tuple[tuple[str, str], ...]:
    """Bind the ordered skill-loading fields to the files identified by the dispatch."""
    return (
        ("Skill file", expectation.skill_path),
        ("Skill digest", expectation.skill_digest),
        ("References loaded", ", ".join(path for path, _ in expectation.reference_digests) or "none"),
        ("Reference digests", ", ".join(f"{path}={digest}" for path, digest in expectation.reference_digests) or "none"),
    )


def _ordinary_review_native_blockers(  # noqa: C901, PLR0912
    sections: Mapping[str, str], expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence
) -> tuple[str, ...]:
    """Reconcile the ordinary worker's Markdown sections with its dispatch and structured result."""
    blockers = list(
        _native_header_blockers(sections["## Skill Loading"], result_kind="Review Skill Loading", expected_fields=_skill_loading_fields(expectation))
    )
    state_verification = sections["## State Verification"]
    blockers.extend(
        _native_state_verification_blockers(state_verification, evidence.fingerprints, status=evidence.status, changed_as_reported=evidence.source_mutated)
    )
    blockers.extend(
        _native_mutation_blockers(
            state_verification,
            section="State Verification",
            source_label="Changed repository paths",
            git_label="HEAD, branch, or index mutated",
            source_mutated=evidence.source_mutated,
            git_mutated=evidence.git_mutated,
        )
    )
    scope = sections["## Scope Inspected"]
    blockers.extend(_scope_provenance_blockers(scope, expectation))
    if evidence.status != "blocked":
        blockers.extend(_native_nonempty_section_blockers(scope, section="Scope Inspected"))
        files = _native_field_values(scope, "Files")
        if len(files) != 1 or not files[0] or files[0] == "none":
            blockers.append("native review result Scope Inspected does not identify concrete files")
    findings = sections["## Findings"]
    if evidence.status == "no-findings":
        if findings != "none":
            blockers.append("native review result no-findings status requires an exact none Findings section")
    elif evidence.finding_ids:
        blockers.extend(_ordinary_finding_blockers(findings, evidence))
    elif not evidence.finding_ids and evidence.status == "completed" and findings != "none":
        blockers.append("native review result Findings section claims entries absent from its evidence envelope")
    validation_requirements = _native_field_values(sections["## Validation Requirements"], "Requirement ID")
    if evidence.validation_requirement_ids:
        if validation_requirements != evidence.validation_requirement_ids:
            blockers.append("native review result validation requirement IDs do not match its evidence envelope")
    elif sections["## Validation Requirements"] != "none":
        blockers.append("native review result Validation Requirements claims entries absent from its evidence envelope")
    blockers.extend(_native_routing_discovery_blockers(sections["## Handoffs"], evidence, section="Handoffs"))
    if expectation.mode == "synthesis" and expectation.predecessor_evidence_ids:
        blockers.extend(_native_nonempty_section_blockers(sections["## Predecessor Coverage"], section="Predecessor Coverage"))
    changes = sections["## Changes"]
    if evidence.source_mutated and (not changes or changes == "none"):
        blockers.append("native review result Changes section omits reported source mutation")
    if not evidence.source_mutated and changes != "none":
        blockers.append("native review result Changes section contradicts its evidence envelope")
    blockers.extend(_fix_change_blockers(state_verification, changes, expectation, evidence))
    if evidence.status == "blocked":
        blockers.extend(_native_nonempty_section_blockers(sections["## Limitations"], section="Limitations"))
    return tuple(blockers)


def _independent_context_blockers(scope: str, files: str, expectation: ReviewEvidenceExpectation) -> tuple[str, ...]:
    """Reconcile the displayed context paths with the worker payload and observed reads."""
    inputs = expectation.audit_input_identity
    paths = inputs.nearby_contract_owners if inputs is not None else ()
    payload = expectation.canonical_worker_payload
    if payload is not None:
        observed = payload.get("nearby_contract_owners", [])
        if not isinstance(observed, list) or not all(isinstance(path, str) for path in observed) or (inputs is not None and observed != list(paths)):
            return ("native independent context paths differ from their bound input identity",)
        paths = tuple(observed)
    expected = independent_context_line(paths, files, section_limit=MAX_NATIVE_SECTION_BYTES)
    lines = tuple(line for line in scope.splitlines() if line.startswith(("- Dependency/context reads:", "- Dependency/context reads reference:")))
    if lines != ((expected,) if expected is not None else ()) or (expected == CONTEXT_READS_REFERENCE and payload is None):
        return ("native independent context paths differ from their bound evidence",)
    return ()


def _independent_review_native_blockers(  # noqa: C901, PLR0912, PLR0915
    sections: Mapping[str, str], expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence
) -> tuple[str, ...]:
    """Check the independent report's scope, findings, limitations, and source evidence against its assignment."""
    blockers: list[str] = []
    scope = sections["## Scope Inspected"]
    blockers.extend(_scope_provenance_blockers(scope, expectation))
    inspected_paths: tuple[str, ...] = ()
    blockers.extend(_native_nonempty_section_blockers(scope, section="Scope Inspected"))
    blockers.extend(_native_values_blockers(scope, section="Scope Inspected", label="Change target", expected=(expectation.change_target or "",)))
    file_values = _native_field_values(scope, "Files")
    if len(file_values) != 1:
        blockers.append("native result Scope Inspected requires exactly one Files value")
    else:
        blockers.extend(_independent_context_blockers(scope, file_values[0], expectation))
        referenced = file_values == (INSPECTED_PATHS_POINTER,)
        if referenced:
            observed = (expectation.canonical_worker_payload or {}).get("files_inspected")
            if not isinstance(observed, list) or not all(isinstance(path, str) for path in observed):
                return (*blockers, "native independent Files reference requires a bound worker path list")
            inspected_paths, file_blockers = tuple(path for path in observed if isinstance(path, str)), ()
        else:
            inspected_paths, file_blockers = _native_repository_path_list(file_values[0], label="native result Scope Inspected Files")
        blockers.extend(file_blockers)
        scope_matches = (
            set(inspected_paths) <= set(expectation.planned_paths) if evidence.status == "blocked" else set(inspected_paths) == set(expectation.planned_paths)
        )
        scope_matches = scope_matches and len(inspected_paths) == len(set(inspected_paths))
        if not referenced and evidence.status != "blocked":
            scope_matches = inspected_paths == expectation.planned_paths
        if not file_blockers and not scope_matches:
            blockers.append("native result Scope Inspected Files values do not match its evidence envelope")
        if expectation.canonical_worker_payload is not None:
            observed = expectation.canonical_worker_payload.get("files_inspected")
            if not isinstance(observed, list) or not all(isinstance(path, str) for path in observed) or sorted(observed) != sorted(inspected_paths):
                blockers.append("native independent Files differ from the bound worker payload's inspected paths")
    findings = sections["## Findings"]
    if evidence.status == "completed":
        blockers.extend(_independent_finding_blockers(findings, expectation, evidence))
    elif evidence.status == "no-findings":
        if findings != "No findings.":
            blockers.append("native independent result no-findings status requires the exact No findings. assertion")
        inspected = _native_field_values(sections["## No-Finding Evidence"], "Inspected")
        if not inspected or any(not value or value == "none" for value in inspected):
            blockers.append("native independent result no-findings status requires concrete No-Finding Evidence")
    elif evidence.finding_ids and _native_field_values(findings, "ID") != evidence.finding_ids:
        blockers.append("native independent result finding IDs do not match its evidence envelope")
    routing_handoffs = sections["## Routing Handoffs"]
    if evidence.handoff_ids:
        blockers.extend(_native_routing_discovery_blockers(routing_handoffs, evidence, section="Routing Handoffs"))
    elif routing_handoffs != "none":
        blockers.append("native independent result Routing Handoffs claims entries absent from its evidence envelope")
    fingerprint_proof = sections["## Fingerprint Proof"]
    blockers.extend(_native_nonempty_section_blockers(fingerprint_proof, section="Fingerprint Proof"))
    blockers.extend(_native_fingerprint_proof_blockers(fingerprint_proof, evidence.fingerprints))
    git_state = sections["## Git State"]
    blockers.extend(_native_nonempty_section_blockers(git_state, section="Git State"))
    blockers.extend(
        _native_mutation_blockers(
            git_state,
            section="Git State",
            source_label="Source-controlled files changed",
            git_label="Git state mutated",
            source_mutated=evidence.source_mutated,
            git_mutated=evidence.git_mutated,
        )
    )
    envelope = sections["## Review Graph Envelope"]
    blockers.extend(_native_metadata_transition_blockers(envelope, evidence.fingerprints, section="Review Graph Envelope"))
    blockers.extend(_native_nonempty_section_blockers(envelope, section="Review Graph Envelope"))
    for label, expected in (
        ("Node ID", evidence.node_id),
        ("Skill", evidence.skill_id),
        ("Mode", evidence.mode),
        ("Status", evidence.status),
        ("Scope fingerprint", evidence.fingerprints.expected[0]),
        ("Worktree fingerprint", evidence.fingerprints.expected[1]),
        ("Repository state fingerprint", evidence.fingerprints.expected[2]),
        ("Skill file", expectation.skill_path),
        ("Change target", expectation.change_target or ""),
        ("Files inspected", file_values[0] if file_values else "none"),
    ):
        blockers.extend(_native_values_blockers(envelope, section="Review Graph Envelope", label=label, expected=(expected,)))
    for ordinal, label in enumerate(("Observed scope fingerprint", "Observed worktree fingerprint", "Observed repository state fingerprint")):
        blockers.extend(
            _native_values_blockers(
                envelope,
                section="Review Graph Envelope",
                label=label,
                expected=(evidence.fingerprints.before[ordinal], evidence.fingerprints.after[ordinal]),
                indent="  ",
            )
        )
    results = _native_field_values(envelope, "Result", indent="  ")
    if evidence.status in {"completed", "no-findings"} and results != ("matched", "matched"):
        blockers.append("native independent result state-verification dispositions contradict accepted status")
    elif evidence.status == "blocked":
        allowed_results = {"matched", "mismatched", "blocked"}
        if len(results) != 2 or any(result not in allowed_results for result in results):
            blockers.append("native blocked independent result state-verification dispositions are incomplete")
        else:
            for observed, result in zip((evidence.fingerprints.before, evidence.fingerprints.after), results, strict=True):
                if result == "matched" and observed != evidence.fingerprints.expected:
                    blockers.append("native blocked independent result reports matched for a mismatched source identity")
                if result == "mismatched" and observed == evidence.fingerprints.expected:
                    blockers.append("native blocked independent result reports mismatched for a matching source identity")
    blockers.extend(
        _native_mutation_blockers(
            envelope,
            section="Review Graph Envelope",
            source_label="Source-controlled files changed",
            git_label="Git state mutated",
            source_mutated=evidence.source_mutated,
            git_mutated=evidence.git_mutated,
        )
    )
    limitations = _native_field_values(envelope, "Limitations")
    if evidence.status in {"completed", "no-findings"} and limitations != ("none",):
        blockers.append("native accepted independent result must report exact none limitations")
    elif evidence.status == "blocked" and (len(limitations) != 1 or not limitations[0] or limitations[0] == "none"):
        blockers.append("native blocked independent result must report one concrete limitation")
    return tuple(blockers)


def _validation_environment_identity(unit: ValidationUnit) -> str:
    """Serialize the execution environment and artifact policy as canonical JSON for comparison."""
    return canonical_json(_validation_environment_fields(unit))


def _validation_reused_evidence_blockers(body: str, expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence) -> tuple[str, ...]:
    """Verify cited reuse records or require the absence marker for an executed validation."""
    if evidence.status != "reused":
        return () if body == "none" else ("native validation result Reused Evidence must be exact none when validation was executed",)
    records = _native_records(body, "Ledger entry")
    expected_ids = expectation.validation_unit.evidence_ids
    blockers: list[str] = []
    if tuple(evidence_id for evidence_id, _ in records) != expected_ids or not expected_ids:
        blockers.append("native reused validation result ledger entries do not match its dispatch")
    requirements_by_evidence = {
        evidence_id: tuple(
            requirement_id for requirement_id, *_rest, mapped_evidence_id in expectation.validation_unit.requirement_plans if mapped_evidence_id == evidence_id
        )
        for evidence_id in expected_ids
    }
    for evidence_id, record_body in records:
        fields, field_blockers = _native_record_fields(record_body, section=f"Reused Evidence {evidence_id}", labels=("Requirement IDs", "Match basis"))
        blockers.extend(field_blockers)
        expected_requirements = ", ".join(requirements_by_evidence.get(evidence_id, ()))
        expected_basis = (
            f"source={evidence.fingerprints.expected[2]}; command={expectation.command_identity_digest}; "
            f"environment={expectation.environment_digest}; selection={expected_requirements}"
        )
        if fields.get("Requirement IDs") != expected_requirements or fields.get("Match basis") != expected_basis:
            blockers.append(f"native reused validation result ledger entry {evidence_id} does not match its dispatch identity")
    return tuple(blockers)


def _parse_native_artifact(path: str, record_body: str, approved: ValidationArtifact) -> tuple[ValidationArtifact | None, tuple[str, ...]]:
    """Return the artifact only when the reported identity and provenance agree with the dispatch."""
    fields, field_blockers = _native_record_fields(
        record_body,
        section=f"Artifact {path}",
        labels=("Artifact ID", "Artifact digest", "Artifact digest mode", "Kind", "Repository status", "Status source", "Status rule"),
    )
    blockers = list(field_blockers)
    artifact_id = fields.get("Artifact ID")
    artifact_id = None if artifact_id == "none" else artifact_id
    artifact_digest = fields.get("Artifact digest")
    artifact_digest = None if artifact_digest == "none" else artifact_digest
    artifact_digest_mode = fields.get("Artifact digest mode")
    artifact_digest_mode = None if artifact_digest_mode == "none" else artifact_digest_mode
    if artifact_digest is None or SHA256_DIGEST_RE.fullmatch(artifact_digest) is None:
        blockers.append(f"native validation result artifact {path} requires a lowercase SHA-256 digest")
    if artifact_digest_mode not in VALIDATION_ARTIFACT_DIGEST_MODES | {"absent-v1"}:
        blockers.append(f"native validation result artifact {path} requires a recognized digest mode")
    if artifact_digest_mode == "absent-v1" and artifact_digest != digest_bytes(b"absent"):
        blockers.append(f"native validation result artifact {path} has an invalid absence digest")
    if artifact_id is not None and (not _nonempty_text(artifact_id) or len(artifact_id) > MAX_NATIVE_IDENTIFIER_LENGTH):
        blockers.append(f"native validation result artifact {path} has an invalid artifact ID")
    if fields.get("Kind") != approved.kind or fields.get("Repository status") != approved.repository_status:
        blockers.append(f"native validation result artifact {path} does not match its approved kind and repository status")
    if fields.get("Status source") != approved.status_source or fields.get("Status rule") != (approved.status_rule or "none"):
        blockers.append(f"native validation result artifact {path} does not match its verified repository-status provenance")
    if approved.artifact_id is not None and artifact_id != approved.artifact_id:
        blockers.append(f"native validation result artifact {path} does not match its approved artifact ID")
    if approved.artifact_digest is not None and (artifact_digest, artifact_digest_mode) != (approved.artifact_digest, approved.artifact_digest_mode):
        blockers.append(f"native validation result artifact {path} does not match its approved digest and mode")
    if blockers:
        return None, tuple(blockers)
    return replace(approved, path=path, artifact_id=artifact_id, artifact_digest=artifact_digest, artifact_digest_mode=artifact_digest_mode), ()


def _validation_artifact_blockers(body: str, expectation: ValidationEvidenceExpectation) -> tuple[tuple[ValidationArtifact, ...], tuple[str, ...]]:
    """Parse reported artifacts and return discrepancies from the validation unit's allowed outputs."""
    expected = expectation.validation_unit.allowed_artifacts
    if not expected:
        blockers = () if body == "none" else ("native validation result claims artifacts absent from its dispatch",)
        return (), blockers
    records = _native_records(body, "Path")
    blockers: list[str] = []
    if tuple(path for path, _ in records) != tuple(artifact.path for artifact in expected):
        blockers.append("native validation result artifact paths do not match its dispatch")
    reported: list[ValidationArtifact] = []
    for (path, record_body), approved in zip(records, expected, strict=False):
        artifact, record_blockers = _parse_native_artifact(path, record_body, approved)
        blockers.extend(record_blockers)
        if artifact is not None:
            reported.append(artifact)
    reported_ids = tuple(artifact.artifact_id for artifact in reported if artifact.artifact_id is not None)
    if _duplicate_values(reported_ids):
        blockers.append("native validation result artifact IDs must be unique")
    return tuple(reported), tuple(blockers)


def _validation_execution_artifact_reference_blockers(value: str | None, artifacts: Sequence[ValidationArtifact], *, execution_id: str) -> tuple[str, ...]:
    """Match an execution's artifact references to declared paths, IDs, digest modes, and digests."""
    if value == "none":
        return ()
    if value is None:
        return (f"native validation result Execution {execution_id} has no artifact-reference record",)
    try:
        raw_references = parse_json_value(value)
    except ValueError:
        return (f"native validation result Execution {execution_id} artifact references are not valid JSON",)
    expected_keys = {"artifact_digest", "artifact_digest_mode", "artifact_id", "path"}
    if (
        not isinstance(raw_references, list)
        or not raw_references
        or any(not isinstance(reference, Mapping) or set(reference) != expected_keys for reference in raw_references)
    ):
        return (f"native validation result Execution {execution_id} artifact references must be a non-empty list of exact identity objects",)
    approved_by_path = {artifact.path: artifact for artifact in artifacts}
    blockers: list[str] = []
    paths: list[str] = []
    for reference in raw_references:
        path = reference["path"]
        artifact_id = reference["artifact_id"]
        artifact_digest = reference["artifact_digest"]
        artifact_digest_mode = reference["artifact_digest_mode"]
        if (
            not isinstance(path, str)
            or not _nonempty_text(path)
            or (artifact_id is not None and not isinstance(artifact_id, str))
            or not isinstance(artifact_digest, str)
            or SHA256_DIGEST_RE.fullmatch(artifact_digest) is None
            or not isinstance(artifact_digest_mode, str)
            or artifact_digest_mode not in VALIDATION_ARTIFACT_DIGEST_MODES
        ):
            blockers.append(f"native validation result Execution {execution_id} has a malformed artifact reference")
            continue
        paths.append(path)
        approved = approved_by_path.get(path)
        if approved is None or (artifact_id, artifact_digest, artifact_digest_mode) != (
            approved.artifact_id,
            approved.artifact_digest,
            approved.artifact_digest_mode,
        ):
            blockers.append(f"native validation result Execution {execution_id} artifact reference does not match a reported artifact identity")
    if _duplicate_values(paths):
        blockers.append(f"native validation result Execution {execution_id} artifact references must be unique")
    return tuple(blockers)


def _validation_ledger_expected_fields(expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence) -> tuple[tuple[str, str], ...]:
    """Derive the ledger fields and reuse disposition from the dispatched unit and its observed result."""
    mutated = evidence.source_mutated or evidence.git_mutated
    disposition = "ineligible" if mutated else "candidate-for-reuse" if evidence.status in {"passed", "reused"} else "evidence-only"
    if evidence.status in {"passed", "failed"}:
        commands_and_selections = ", ".join(f"{evidence.node_id}-exec-{ordinal}" for ordinal in range(1, len(expectation.validation_unit.execution_ids) + 1))
    elif evidence.status == "reused":
        commands_and_selections = ", ".join(expectation.validation_unit.evidence_ids) or "none"
    else:
        commands_and_selections = "none"
    return (
        ("Evidence ID", evidence.evidence_id),
        ("Consumer", "review-graph"),
        ("Disposition", disposition),
        ("Requirement IDs", ", ".join(evidence.requirement_ids) if evidence.requirement_ids else "none"),
        ("Commands and selections", commands_and_selections),
        ("Scope fingerprint", evidence.fingerprints.expected[0]),
        ("Worktree fingerprint", evidence.fingerprints.expected[1]),
        ("Repository state fingerprint", evidence.fingerprints.expected[2]),
        ("Environment/configuration", _validation_environment_identity(expectation.validation_unit)),
        ("Command identity digest", expectation.command_identity_digest),
        ("Environment digest", expectation.environment_digest),
        ("Source and Git state", "changed" if mutated else "unchanged"),
        ("Provenance", f"{evidence.node_id}; graph-dispatched; {evidence.status}; {evidence.raw_result_artifact_id}"),
        ("Handoff", "returned directly to review-graph"),
    )


def _validation_command_fields(unit: ValidationUnit) -> dict[str, object]:
    """Select the command and working directory fields bound to a validation dispatch."""
    if unit.doi_plan:
        return {"doi_plan": asdict(unit.doi_plan), "working_directories": unit.working_directories}
    return {"canonical_recipe": unit.canonical_recipe, "commands": unit.commands, "working_directories": unit.working_directories}


def _validation_environment_fields(unit: ValidationUnit) -> dict[str, object]:
    """Select the environment and shared resources bound to a validation dispatch."""
    return {
        "allowed_artifacts": [asdict(artifact) for artifact in unit.allowed_artifacts],
        "artifact_owner": unit.artifact_owner,
        "environment": unit.environment,
        "features": unit.features,
        "isolation_root": unit.isolation_root,
        "mutation_lock": unit.mutation_lock,
        "platform": unit.platform,
        "toolchain": unit.toolchain,
    }


def _validation_coalescing_identity(unit: ValidationUnit) -> str:
    """Serialize the source, command, and environment identities shown in the validation plan."""
    return canonical_json({"source_state": unit.source_state, **_validation_command_fields(unit), **_validation_environment_fields(unit)})


def _validation_plan_expected_body(expectation: ValidationEvidenceExpectation) -> str:
    """Render the expected Markdown validation plan from the dispatched unit and its requirement authorities."""
    unit = expectation.validation_unit
    authorities = tuple(dict.fromkeys(authority for _, authority, *_ in unit.requirement_plans))
    lines = [
        f"- Request: {unit.request}",
        f"- Requested scope: {unit.requested_scope}",
        f"- Capture command: {unit.capture_command}",
        f"- Captured paths: {', '.join(unit.captured_paths) or 'none'}",
        f"- Authorities inspected: {', '.join(authorities) or 'graph dispatch'}",
    ]
    commands = json.dumps(unit.execution_ids, separators=(",", ":"), ensure_ascii=True) if unit.execution_ids else "none"
    working_directories = json.dumps(unit.working_directories, separators=(",", ":"), ensure_ascii=True) if unit.working_directories else "none"
    configuration = _validation_environment_identity(unit)
    for requirement_id, authority, reason, mutation, expected_evidence, budget, _evidence_id in unit.requirement_plans:
        lines.extend(
            (
                f"- Requirement: {requirement_id}",
                f"  - Authority: {authority}",
                f"  - Selection reason: {reason}",
                f"  - Command: {commands}",
                f"  - Working directory: {working_directories}",
                f"  - Configuration: {configuration}",
                f"  - Mutation classification: {mutation}",
                f"  - Expected evidence: {expected_evidence}",
                f"  - Budget: {budget}",
            )
        )
    lines.extend(
        (
            f"- Coalescing basis: {_validation_coalescing_identity(unit)}",
            f"- Command identity digest: {expectation.command_identity_digest}",
            f"- Environment digest: {expectation.environment_digest}",
            "- Requirement-to-evidence mapping:",
            *(f"  - {requirement_id}: {unit.node_id}; {evidence_id or 'none'}" for requirement_id, *_rest, evidence_id in unit.requirement_plans),
            f"- Meaningful skips: {'; '.join(unit.meaningful_skips) or 'none'}",
            f"- Execution strategy: {unit.execution_strategy}",
            f"- Dependency policy: {unit.dependency_policy}",
            f"- Independence basis: {unit.independence_basis}",
            f"- Planning blocker: {unit.planning_blocker or 'none'}",
        )
    )
    body = "\n".join(lines)
    if len(body.encode()) <= MAX_NATIVE_SECTION_BYTES:
        return body
    if unit.captured_paths:
        lines[3] = (
            f"- Captured paths reference: expectation.validation_unit.captured_paths ({len(unit.captured_paths)} paths, {digest_json(unit.captured_paths)})"
        )
        compact = "\n".join(lines)
        if len(compact.encode()) <= MAX_NATIVE_SECTION_BYTES:
            return compact
    return f"- Validation plan reference: expectation.validation_unit ({len(unit.requirement_ids)} requirements, {digest_json(asdict(unit))})"


def _validation_requirements_expected_body(expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence) -> str:
    """Render each requirement's expected disposition, or the absence marker when there are no requirements."""
    if not evidence.requirement_ids:
        return "none"
    disposition = evidence.status if evidence.status in {"passed", "failed", "blocked", "reused"} else "blocked"
    execution_ids = ", ".join(f"{evidence.node_id}-exec-{ordinal}" for ordinal in range(1, len(expectation.validation_unit.execution_ids) + 1))
    reuse_mapping = {requirement_id: evidence_id for requirement_id, *_rest, evidence_id in expectation.validation_unit.requirement_plans}
    records: list[str] = []
    for requirement_id in evidence.requirement_ids:
        if disposition == "reused":
            requirement_evidence = reuse_mapping.get(requirement_id) or "none"
        elif disposition == "blocked":
            requirement_evidence = "blocked execution"
        else:
            requirement_evidence = execution_ids or "none"
        records.append("\n".join((f"- Requirement: {requirement_id}", f"  - Disposition: {disposition}", f"  - Evidence: {requirement_evidence}")))
    return "\n".join(records)


def validation_execution_result_blockers(*, result: str, exit_code: object, elapsed: object, label: str) -> tuple[str, ...]:
    """Apply the same result-dependent fields to compact and native executions."""
    blockers: list[str] = []
    exit_text = "none" if exit_code is None else str(exit_code)
    elapsed_absent = elapsed is None or (isinstance(elapsed, str) and elapsed.strip(" \t") == "none")
    nonzero_exit = re.fullmatch(r"-?0*[1-9][0-9]*", exit_text) is not None
    if result == "passed" and exit_text != "0":
        blockers.append(f"{label}.exit_code: passed execution requires exit code 0")
    if result == "failed" and not nonzero_exit:
        blockers.append(f"{label}.exit_code: failed execution requires a nonzero exit code")
    if result == "blocked" and exit_text != "none" and not nonzero_exit:
        blockers.append(f"{label}.exit_code: blocked execution requires a nonzero exit code or none")
    if result == "not-run" and exit_text != "none":
        blockers.append(f"{label}.exit_code: not-run execution requires exit code none")
    if (result in {"passed", "failed"} or (result == "blocked" and not elapsed_absent)) and not valid_elapsed_duration(elapsed):
        blockers.append(f"{label}.elapsed: requires finite, nonnegative seconds or a duration with units ms, s, m, or h")
    if result == "not-run" and not elapsed_absent:
        blockers.append(f"{label}.elapsed: not-run execution requires elapsed none")
    return tuple(blockers)


def validation_command_field(command: object) -> tuple[str, str]:
    """Render exact command text on one field line without ambiguous escaping."""
    if not isinstance(command, str) or not command.strip():
        msg = "command must be a non-empty string"
        raise ValueError(msg)
    # Native fields use splitlines() and strip(); JSON protects every character
    # those parsers could remove. The distinct label keeps literal JSON commands
    # unambiguous and preserves existing ordinary single-line evidence.
    if command.splitlines() != [command] or command != command.strip():
        return "Command (JSON)", json.dumps(command, ensure_ascii=True)
    return "Command", command


def _validation_native_sections_blockers(  # noqa: C901, PLR0912, PLR0915
    sections: Mapping[str, str], expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence
) -> tuple[str, ...]:
    """Check the validator's Markdown plan, executions, artifacts, and ledger against the structured evidence."""
    blockers = list(
        _native_header_blockers(sections["## Skill Loading"], result_kind="Validation Skill Loading", expected_fields=_skill_loading_fields(expectation))
    )
    validation_plan = sections["## Validation Plan"]
    if validation_plan != _validation_plan_expected_body(expectation):
        blockers.append("native validation result Validation Plan does not match its complete typed dispatch")
    state_verification = sections["## State Verification"]
    blockers.extend(_native_state_verification_blockers(state_verification, evidence.fingerprints, status=evidence.status))

    requirements_body = sections["## Requirements"]
    if requirements_body != _validation_requirements_expected_body(expectation, evidence):
        blockers.append("native validation result Requirements do not match exact dispositions and evidence")
    requirement_records = () if requirements_body == "none" else _native_records(requirements_body, "Requirement")
    requirement_ids = tuple(requirement_id for requirement_id, _ in requirement_records)
    if requirement_ids != evidence.requirement_ids:
        blockers.append("native validation result Requirements IDs do not match its evidence envelope")
    requirement_dispositions: list[str] = []
    for _, record_body in requirement_records:
        dispositions = _native_field_values(record_body, "Disposition", indent="  ")
        if len(dispositions) != 1 or dispositions[0] not in {"passed", "failed", "blocked", "reused"}:
            blockers.append("native validation result Requirement disposition is missing or invalid")
            continue
        requirement_dispositions.append(dispositions[0])

    reported_artifacts, artifact_blockers = _validation_artifact_blockers(sections["## Artifacts"], expectation)
    blockers.extend(artifact_blockers)
    executions_body = sections["## Executions"]
    execution_records = () if executions_body == "none" else _native_records(executions_body, "Execution ID")
    execution_ids = tuple(execution_id for execution_id, _ in execution_records)
    if any(not execution_id for execution_id in execution_ids) or _duplicate_values(execution_ids):
        blockers.append("native validation result Execution IDs must be unique non-empty values")
    execution_commands: list[str] = []
    execution_results: list[str] = []
    command_fields = tuple(validation_command_field(command) for command in expectation.validation_unit.execution_ids)
    expected_environment = _validation_environment_identity(expectation.validation_unit)
    for ordinal, (execution_id, record_body) in enumerate(execution_records, start=1):
        command_label = command_fields[ordinal - 1][0] if ordinal <= len(command_fields) else "Command"
        execution_labels = (
            "Executor",
            command_label,
            "Working directory",
            "Environment/configuration",
            "Result",
            "Exit code",
            "Elapsed",
            "Evidence",
            "Log or artifact",
        )
        fields, field_blockers = _native_record_fields(record_body, section=f"Execution {execution_id}", labels=execution_labels)
        blockers.extend(field_blockers)
        if execution_id != f"{evidence.node_id}-exec-{ordinal}":
            blockers.append("native validation result Execution IDs do not match the ordered validator identity")
        executor = fields.get("Executor")
        if executor is not None and executor == "none":
            blockers.append(f"native validation result Execution {execution_id} has no concrete executor")
        command = fields.get(command_label)
        if command is not None:
            execution_commands.append(command)
        working_directory = fields.get("Working directory")
        if (
            ordinal <= len(expectation.validation_unit.working_directories)
            and working_directory is not None
            and working_directory != expectation.validation_unit.working_directories[ordinal - 1]
        ):
            blockers.append(f"native validation result Execution {execution_id} working directory does not match its dispatch")
        environment = fields.get("Environment/configuration")
        if environment is not None and environment != expected_environment:
            blockers.append(f"native validation result Execution {execution_id} environment does not match its dispatch")
        result = fields.get("Result")
        if result is None or result not in {"passed", "failed", "blocked", "not-run"}:
            blockers.append("native validation result Execution result is missing or invalid")
        else:
            execution_results.append(result)
            execution_evidence = fields.get("Evidence")
            blockers.extend(
                validation_execution_result_blockers(
                    result=result, exit_code=fields.get("Exit code"), elapsed=fields.get("Elapsed"), label=f"native validation result Execution {execution_id}"
                )
            )
            if execution_evidence is None or execution_evidence == "none":
                blockers.append(f"native validation result Execution {execution_id} requires concrete evidence")
            blockers.extend(_validation_execution_artifact_reference_blockers(fields.get("Log or artifact"), reported_artifacts, execution_id=execution_id))

    expected_commands = tuple(value for _label, value in command_fields)
    if evidence.status in {"passed", "failed"} and tuple(execution_commands) != expected_commands:
        blockers.append("native validation result Executions do not match the exact dispatched commands")
    if evidence.status == "blocked" and tuple(execution_commands) != expected_commands[: len(execution_commands)]:
        blockers.append("native blocked validation result Executions are not an ordered dispatch prefix")
    if evidence.status in {"reused", "not-applicable"} and execution_records:
        blockers.append("native validation result status forbids execution records")
    if expectation.validation_unit.dependency_policy == "stop-on-failure":
        stopping_index = next((index for index, result in enumerate(execution_results) if result in {"failed", "blocked"}), None)
        if stopping_index is not None and any(result != "not-run" for result in execution_results[stopping_index + 1 :]):
            blockers.append("native validation result violates its stop-on-failure dependency policy")
    elif expectation.validation_unit.dependency_policy == "continue-independent" and "not-run" in execution_results:
        blockers.append("native validation result violates its continue-independent dependency policy")
    blockers.extend(_validation_reused_evidence_blockers(sections["## Reused Evidence"], expectation, evidence))

    dispositions = tuple(requirement_dispositions)
    results = tuple(execution_results)
    if evidence.status == "passed" and (
        not results or any(result != "passed" for result in results) or any(item not in {"passed", "reused"} for item in dispositions)
    ):
        blockers.append("native validation result passed status contradicts Requirements or Executions")
    if evidence.status == "failed" and ("failed" not in results or "failed" not in dispositions or "blocked" in dispositions):
        blockers.append("native validation result failed status contradicts Requirements or Executions")
    if evidence.status == "blocked" and "blocked" not in dispositions:
        blockers.append("native validation result blocked status requires a blocked Requirement")
    if evidence.status == "reused" and (not dispositions or any(item != "reused" for item in dispositions)):
        blockers.append("native validation result reused status requires every Requirement to be reused")
    if evidence.status == "not-applicable" and (requirement_records or execution_records):
        blockers.append("native validation result not-applicable status requires zero Requirements and Executions")

    requirement_counts = {status: dispositions.count(status) for status in ("passed", "failed", "blocked", "reused")}
    execution_counts = {status: results.count(status) for status in ("passed", "failed", "blocked", "not-run")}
    outcome = sections["## Outcome Summary"]
    expected_overall = {"passed": "PASSED", "failed": "FAILED", "blocked": "BLOCKED", "reused": "REUSED", "not-applicable": "NOT-APPLICABLE"}.get(
        evidence.status
    )
    expected_requirement_counts = "; ".join(f"{status} {requirement_counts[status]}" for status in ("passed", "failed", "blocked", "reused"))
    expected_execution_counts = "; ".join(f"{status} {execution_counts[status]}" for status in ("passed", "failed", "blocked", "not-run"))
    if expected_overall is None:
        blockers.append("native validation result has an unsupported status")
    else:
        for label, expected in (
            ("Overall", expected_overall),
            ("Requirements", expected_requirement_counts),
            ("Executions", expected_execution_counts),
            ("Review findings", "not evaluated (validation-only)"),
            ("Review severities", "P0 not evaluated; P1 not evaluated; P2 not evaluated; P3 not evaluated"),
        ):
            blockers.extend(_native_values_blockers(outcome, section="Outcome Summary", label=label, expected=(expected,)))

    source_and_git = sections["## Source And Git State"]
    blockers.extend(
        _native_mutation_blockers(
            source_and_git,
            section="Source And Git State",
            source_label="Source-controlled files changed",
            git_label="Git state mutated",
            source_mutated=evidence.source_mutated,
            git_mutated=evidence.git_mutated,
        )
    )
    ledger = sections["## Validation Ledger Export"]
    blockers.extend(_native_nonempty_section_blockers(ledger, section="Validation Ledger Export"))
    blockers.extend(
        _native_header_blockers(ledger, result_kind="Validation Ledger Export", expected_fields=_validation_ledger_expected_fields(expectation, evidence))
    )
    if evidence.status == "blocked":
        blockers.extend(_native_nonempty_section_blockers(sections["## Limitations"], section="Limitations"))
    return tuple(blockers)


def _review_native_header_blockers(body: str, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> tuple[str, ...]:
    """Match a native review report header against its node, authorization, and expected source state."""
    return _native_header_blockers(
        body,
        result_kind="Review Node Result",
        expected_fields=(
            ("Node ID", evidence.node_id),
            ("Skill", evidence.skill_id),
            ("Mode", evidence.mode),
            ("Evidence schema version", str(EVIDENCE_SCHEMA_VERSION)),
            ("Execution profile", evidence.execution_profile),
            ("Execution location", evidence.execution_location),
            ("Status", evidence.status),
            ("Selection reason", expectation.selection_reason),
            ("Scope fingerprint", evidence.fingerprints.expected[0]),
            ("Worktree fingerprint", evidence.fingerprints.expected[1]),
            ("Repository state fingerprint", evidence.fingerprints.expected[2]),
            ("Authorization", expectation.authorization),
        ),
    )


def _validation_native_header_blockers(body: str, evidence: ValidationEvidence) -> tuple[str, ...]:
    """Match a validation report header against the validator invocation and expected fingerprints."""
    return _native_header_blockers(
        body,
        result_kind="Validation Result",
        expected_fields=(
            ("Node ID", evidence.node_id),
            ("Skill", "review-validator"),
            ("Invocation", "graph-dispatched"),
            ("Evidence schema version", str(EVIDENCE_SCHEMA_VERSION)),
            ("Execution profile", evidence.execution_profile),
            ("Execution location", evidence.execution_location),
            ("Status", evidence.status),
            ("Scope fingerprint", evidence.fingerprints.expected[0]),
            ("Worktree fingerprint", evidence.fingerprints.expected[1]),
            ("Repository state fingerprint", evidence.fingerprints.expected[2]),
        ),
    )


def _review_native_result_blockers(content: bytes, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> tuple[str, ...]:
    """Parse the native review report and reconcile its envelope and mode-specific sections."""
    independent = evidence.mode == "independent-review"
    report, parse_blockers = _parse_native_result(
        content,
        expected_heading="# Repository Independent Review" if independent else "# Review Node Result",
        required_sections=_INDEPENDENT_RESULT_SECTIONS if independent else _REVIEW_RESULT_SECTIONS,
    )
    if report is None:
        return parse_blockers
    blockers = list(parse_blockers)
    payload, preamble, sections = report.payload, report.preamble, report.sections
    if independent:
        if preamble:
            blockers.append("native independent result must not contain an untyped result header")
    else:
        blockers.extend(_review_native_header_blockers(preamble, expectation, evidence))
    inspected_values = _native_field_values(sections["## Scope Inspected"], "Files")
    referenced = independent and inspected_values == (INSPECTED_PATHS_POINTER,)
    expected_keys = _INDEPENDENT_REVIEW_NATIVE_EVIDENCE_KEYS if independent else _REVIEW_NATIVE_EVIDENCE_KEYS
    if referenced:
        expected_keys = expected_keys - {"inspected_paths"} | {"inspected_paths_reference"}
    blockers.extend(_native_payload_shape_blockers(payload, expected_keys=expected_keys))
    expected_payload: dict[str, Any] = {
        "after_repository_state_fingerprint": evidence.fingerprints.after[2],
        "after_scope_fingerprint": evidence.fingerprints.after[0],
        "after_worktree_fingerprint": evidence.fingerprints.after[1],
        "artifact_id": evidence.raw_result_artifact_id,
        "before_repository_state_fingerprint": evidence.fingerprints.before[2],
        "before_scope_fingerprint": evidence.fingerprints.before[0],
        "before_worktree_fingerprint": evidence.fingerprints.before[1],
        "evidence_id": evidence.evidence_id,
        "finding_ids": list(evidence.finding_ids),
        "git_mutated": evidence.git_mutated,
        "mode": evidence.mode,
        "node_id": evidence.node_id,
        "predecessor_evidence_ids": list(evidence.predecessor_evidence_ids),
        "repository_state_fingerprint": evidence.fingerprints.expected[2],
        "requirement_ids": list(evidence.requirement_ids),
        "result_type": "independent-review-result" if independent else "review-node-result",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "scope_fingerprint": evidence.fingerprints.expected[0],
        "skill_id": evidence.skill_id,
        "source_mutated": evidence.source_mutated,
        "status": evidence.status,
        "validation_requirement_ids": list(evidence.validation_requirement_ids),
        "worktree_fingerprint": evidence.fingerprints.expected[1],
    }
    if independent:
        expected_payload.update(change_target=expectation.change_target, handoff_ids=list(evidence.handoff_ids))
        if referenced:
            expected_payload["inspected_paths_reference"] = INSPECTED_PATHS_POINTER
        else:
            inspected_paths, _ = _native_repository_path_list(inspected_values[0], label="independent Files") if len(inspected_values) == 1 else ((), ())
            expected_payload["inspected_paths"] = list(inspected_paths)
    for field_name, expected_value in expected_payload.items():
        if payload.get(field_name) != expected_value:
            blockers.append(f"native review result {field_name} does not match its evidence envelope")
    if tuple(evidence.predecessor_evidence_ids) != tuple(expectation.predecessor_evidence_ids):
        blockers.append("native review result predecessor evidence does not match its dispatch")
    blockers.extend(
        _independent_review_native_blockers(sections, expectation, evidence)
        if independent
        else _ordinary_review_native_blockers(sections, expectation, evidence)
    )
    return tuple(blockers)


def _validation_native_result_blockers(content: bytes, expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence) -> tuple[str, ...]:
    """Parse the native validation report and reconcile its envelope, fields, and evidence sections."""
    report, parse_blockers = _parse_native_result(content, expected_heading="# Validation Result", required_sections=_VALIDATION_RESULT_SECTIONS)
    if report is None:
        return parse_blockers
    blockers = list(parse_blockers)
    payload, preamble, sections = report.payload, report.preamble, report.sections
    blockers.extend(_validation_native_header_blockers(preamble, evidence))
    blockers.extend(_native_payload_shape_blockers(payload, expected_keys=_VALIDATION_NATIVE_EVIDENCE_KEYS))
    expected_payload: dict[str, Any] = {
        "after_repository_state_fingerprint": evidence.fingerprints.after[2],
        "after_scope_fingerprint": evidence.fingerprints.after[0],
        "after_worktree_fingerprint": evidence.fingerprints.after[1],
        "artifact_id": evidence.raw_result_artifact_id,
        "before_repository_state_fingerprint": evidence.fingerprints.before[2],
        "before_scope_fingerprint": evidence.fingerprints.before[0],
        "before_worktree_fingerprint": evidence.fingerprints.before[1],
        "command_identity_digest": evidence.command_identity_digest,
        "environment_digest": evidence.environment_digest,
        "evidence_id": evidence.evidence_id,
        "git_mutated": evidence.git_mutated,
        "mode": "validation",
        "node_id": evidence.node_id,
        "repository_state_fingerprint": evidence.fingerprints.expected[2],
        "requirement_ids": list(evidence.requirement_ids),
        "result_type": "validation-result",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "scope_fingerprint": evidence.fingerprints.expected[0],
        "skill_id": "review-validator",
        "source_mutated": evidence.source_mutated,
        "status": evidence.status,
        "validation_status": evidence.status,
        "worktree_fingerprint": evidence.fingerprints.expected[1],
    }
    for field_name, expected_value in expected_payload.items():
        if payload.get(field_name) != expected_value:
            blockers.append(f"native validation result {field_name} does not match its evidence envelope")
    if expectation.requirement_ids != tuple(evidence.requirement_ids):
        blockers.append("native validation result requirements do not match its dispatch")
    blockers.extend(_validation_native_sections_blockers(sections, expectation, evidence))
    return tuple(blockers)


def repository_review_proof_expectation(plan: GraphPlan, *, source_state: tuple[str, str, str]) -> RepositoryReviewProofExpectation:
    """Derive the only proof identity accepted for one graph plan."""
    return RepositoryReviewProofExpectation(plan=plan, source_state=source_state)


def validation_command_identity_digest(unit: ValidationUnit) -> str:
    """Hash the exact command-selection portion of a validator dispatch."""
    return digest_json(_validation_command_fields(unit))


def validation_environment_digest(unit: ValidationUnit) -> str:
    """Hash the exact environment and shared-resource validator identity."""
    return digest_json(_validation_environment_fields(unit))


def validation_evidence_expectation(  # noqa: PLR0913
    unit: ValidationUnit, *, skill_path: str, skill_digest: str, reference_digests: tuple[tuple[str, str], ...], execution_profile: str, execution_location: str
) -> ValidationEvidenceExpectation:
    """Construct a validator expectation from one exact coalesced dispatch."""
    return ValidationEvidenceExpectation(
        node_id=unit.node_id,
        requirement_ids=unit.requirement_ids,
        skill_path=skill_path,
        skill_digest=skill_digest,
        reference_digests=reference_digests,
        source_state=unit.source_state,
        execution_profile=execution_profile,
        execution_location=execution_location,
        validation_unit=unit,
    )


def _manifest_entry_digest(*, evidence_id: str, artifact_id: str, artifact_digest: str) -> str:
    """Bind an evidence ID, artifact ID, and content digest into one manifest entry digest."""
    return digest_json({"artifact_digest": artifact_digest, "artifact_id": artifact_id, "evidence_id": evidence_id})


def _manifest_digest(manifest: ArtifactManifest) -> str:
    """Hash the manifest identity and its entries in a stable order independent of declaration order."""
    entries = sorted(
        (
            {"artifact_digest": entry.artifact_digest, "artifact_id": entry.artifact_id, "entry_digest": entry.entry_digest, "evidence_id": entry.evidence_id}
            for entry in manifest.entries
        ),
        key=lambda item: (item["evidence_id"], item["artifact_id"]),
    )
    return digest_json(
        {"entries": entries, "manifest_id": manifest.manifest_id, "schema_version": manifest.schema_version, "verifier_id": manifest.verifier_id}
    )


def create_artifact_manifest(*, manifest_id: str, verifier_id: str, artifacts: Sequence[tuple[str, str, bytes]]) -> ArtifactManifest:
    """Create canonical manifest metadata; acceptance still recomputes every digest."""
    entries = []
    for evidence_id, artifact_id, content in artifacts:
        artifact_digest = digest_bytes(content)
        entries.append(
            ArtifactManifestEntry(
                evidence_id=evidence_id,
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
                entry_digest=_manifest_entry_digest(evidence_id=evidence_id, artifact_id=artifact_id, artifact_digest=artifact_digest),
            )
        )
    manifest = ArtifactManifest(
        schema_version=EVIDENCE_SCHEMA_VERSION, manifest_id=manifest_id, verifier_id=verifier_id, entries=tuple(entries), manifest_digest="pending"
    )
    return replace(manifest, manifest_digest=_manifest_digest(manifest))


def assess_review_evidence(expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence) -> EvidenceAssessment:  # noqa: C901, PLR0912, PLR0915
    """Accept the same persisted proof envelope for worker or coordinator review."""
    blockers: list[str] = []
    if not _current_evidence_schema(evidence.schema_version):
        blockers.append(f"review evidence schema must be exactly {EVIDENCE_SCHEMA_VERSION}")
    for value, label in (
        (evidence.evidence_id, "evidence ID"),
        (evidence.skill_digest, "skill digest"),
        (evidence.raw_result_artifact_id, "raw result artifact ID"),
        (evidence.raw_result_digest, "raw result digest"),
    ):
        if not _nonempty_text(value):
            blockers.append(f"review evidence has no {label}")
    for actual, expected, label in (
        (evidence.node_id, expectation.node_id, "node ID"),
        (evidence.skill_id, expectation.skill_id, "skill ID"),
        (evidence.mode, expectation.mode, "mode"),
        (evidence.skill_path, expectation.skill_path, "skill path"),
        (evidence.skill_digest, expectation.skill_digest, "skill digest"),
        (evidence.fingerprints.expected, expectation.source_state, "captured source fingerprints"),
        (evidence.execution_profile, expectation.execution_profile, "execution profile"),
    ):
        if actual != expected:
            blockers.append(f"review evidence {label} does not match its dispatch")
    if set(evidence.requirement_ids) != set(expectation.requirement_ids) or _duplicate_values(evidence.requirement_ids):
        blockers.append("review evidence requirement IDs do not match the dispatch exactly")
    blockers.extend(_identifier_tuple_blockers(evidence.requirement_ids, label="review evidence requirement IDs"))
    blockers.extend(_identifier_tuple_blockers(evidence.finding_ids, label="review evidence finding IDs"))
    blockers.extend(_identifier_tuple_blockers(evidence.validation_requirement_ids, label="review evidence validation requirement IDs"))
    blockers.extend(_identifier_tuple_blockers(evidence.handoff_ids, label="review evidence handoff IDs"))
    if any(not _runtime_isinstance(discovery, RoutingDiscovery) for discovery in evidence.routing_discoveries):
        blockers.append("review evidence routing discoveries must be typed")
    else:
        discovery_ids = tuple(discovery.handoff_id for discovery in evidence.routing_discoveries)
        blockers.extend(_identifier_tuple_blockers(discovery_ids, label="review evidence routing discovery handoff IDs"))
        if discovery_ids != evidence.handoff_ids:
            blockers.append("review evidence routing discoveries do not map every handoff ID exactly")
        if any(
            discovery.source_node_id != evidence.node_id or not _nonempty_text(discovery.catalog_id) or not _nonempty_text(discovery.evidence)
            for discovery in evidence.routing_discoveries
        ):
            blockers.append("review evidence routing discoveries have invalid node, catalog, or evidence provenance")
    blockers.extend(_identifier_tuple_blockers(evidence.predecessor_evidence_ids, label="review evidence predecessor evidence IDs"))
    if evidence.predecessor_evidence_ids != expectation.predecessor_evidence_ids:
        blockers.append("review evidence predecessor evidence IDs do not match the dispatch exactly")
    if expectation.mode != "synthesis" and (expectation.predecessor_evidence_ids or evidence.predecessor_evidence_ids):
        blockers.append("non-synthesis review evidence cannot claim predecessor evidence")
    if dict(evidence.reference_digests) != dict(expectation.reference_digests) or _duplicate_values(tuple(path for path, _ in evidence.reference_digests)):
        blockers.append("review evidence reference digests do not match the dispatch exactly")
    if _duplicate_values(tuple(path for path, _ in expectation.reference_digests)) or any(
        not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in expectation.reference_digests
    ):
        blockers.append("review evidence expectation has invalid reference digests")
    if any(not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in evidence.reference_digests):
        blockers.append("review evidence reference paths and digests must be non-empty")
    if (
        not _nonempty_text(expectation.selection_reason)
        or "\n" in expectation.selection_reason
        or len(expectation.selection_reason) > MAX_NATIVE_IDENTIFIER_LENGTH
    ):
        blockers.append("review evidence expectation has no bounded single-line selection reason")
    if expectation.authorization not in {"review-only", "review-and-fix"}:
        blockers.append("review evidence expectation has an invalid authorization")
    if expectation.mode == "fix" and expectation.authorization != "review-and-fix":
        blockers.append("fix evidence expectation requires review-and-fix authorization")
    if expectation.execution_profile not in ExecutionProfile:
        blockers.append("review evidence expectation has an invalid execution profile")
    if expectation.mode not in {"audit", "synthesis", "fix", "revalidation", "independent-review"}:
        blockers.append("review evidence expectation has an invalid mode")
    if expectation.mode in {"fix", "independent-review"}:
        blockers.extend(_identifier_tuple_blockers(expectation.planned_paths, label=f"{expectation.mode} planned paths"))
        try:
            normalized_planned_paths = _normalized_repository_paths(expectation.planned_paths, label=f"{expectation.mode} planned paths")
        except ValueError:
            normalized_planned_paths = ()
            blockers.append(f"{expectation.mode} evidence expectation has invalid planned paths")
        if not expectation.planned_paths:
            blockers.append(f"{expectation.mode} evidence expectation has no planned paths")
        elif normalized_planned_paths != expectation.planned_paths:
            blockers.append(f"{expectation.mode} evidence expectation planned paths are not normalized")
    if expectation.mode == "independent-review":
        if (
            not isinstance(expectation.change_target, str)
            or not expectation.change_target.strip()
            or len(expectation.change_target) > MAX_NATIVE_IDENTIFIER_LENGTH
        ):
            blockers.append("independent-review evidence expectation has no bounded change target")
        if tuple(path for path, _ in expectation.planned_path_line_bounds) != expectation.planned_paths or any(
            not _runtime_isinstance(bound, int) or isinstance(bound, bool) or bound < 0 for _, bound in expectation.planned_path_line_bounds
        ):
            blockers.append("independent-review evidence expectation line bounds do not match its planned paths")
    elif expectation.mode == "fix":
        if expectation.change_target is not None or expectation.planned_path_line_bounds:
            blockers.append("fix review evidence expectation cannot claim independent target provenance")
    elif expectation.change_target is not None or expectation.planned_paths or expectation.planned_path_line_bounds:
        blockers.append("non-independent review evidence expectation cannot claim independent target provenance")
    if evidence.execution_location not in {"worker", "coordinator"}:
        blockers.append("review evidence execution location is invalid")
    elif evidence.execution_location == "worker" and evidence.worker_created is not True:
        blockers.append("worker execution lacks exact worker-creation evidence")
    elif evidence.execution_location == "coordinator" and evidence.worker_created is not False:
        blockers.append("coordinator execution cannot claim worker creation")
    fresh_worker = evidence.execution_location == "worker" and evidence.worker_created is True and evidence.fresh_context is True
    if expectation.execution_profile in {"isolated", "isolated-only"} and not fresh_worker:
        blockers.append("isolated review evidence requires a fresh worker execution")
    if expectation.mode == "independent-review" and not fresh_worker:
        blockers.append("independent review requires a fresh worker")
    if not isinstance(evidence.fresh_context, bool):
        blockers.append("fresh-context evidence must be a boolean")
    if not isinstance(evidence.source_mutated, bool) or not isinstance(evidence.git_mutated, bool):
        blockers.append("review evidence mutation fields must be booleans")
    if evidence.status not in {"completed", "no-findings", "blocked"}:
        blockers.append("review evidence status is invalid")
    if evidence.status == "no-findings" and evidence.finding_ids:
        blockers.append("no-findings review evidence cannot contain finding IDs")
    if expectation.mode == "independent-review" and evidence.status == "completed" and not evidence.finding_ids:
        blockers.append("completed independent-review evidence must contain at least one finding ID")

    satisfies = evidence.status in {"completed", "no-findings"}
    if satisfies:
        expected_after = expectation.expected_after_state or expectation.source_state
        if not evidence.fingerprints.matches(evidence.fingerprints.before):
            blockers.append("review evidence before fingerprints do not match the captured source state")
        if not (
            evidence.fingerprints.matches(evidence.fingerprints.after)
            if expected_after == expectation.source_state
            else evidence.fingerprints.after == expected_after
        ):
            blockers.append("review evidence after fingerprints do not match the expected source state")
        if evidence.git_mutated is not False:
            blockers.append("accepted review evidence mutated Git state")
        if evidence.source_mutated is not expectation.source_mutation_allowed:
            blockers.append("review evidence source-mutation status does not match its dispatch")
    return EvidenceAssessment(not blockers, tuple(blockers), satisfies and not blockers)


def assess_validation_evidence(  # noqa: C901, PLR0912, PLR0915
    expectation: ValidationEvidenceExpectation, evidence: ValidationEvidence
) -> EvidenceAssessment:
    """Accept a persisted review-validator result without transferring trust blindly."""
    blockers: list[str] = []
    if not _current_evidence_schema(evidence.schema_version):
        blockers.append(f"validation evidence schema must be exactly {EVIDENCE_SCHEMA_VERSION}")
    for value, label in (
        (evidence.evidence_id, "evidence ID"),
        (evidence.skill_digest, "skill digest"),
        (evidence.command_identity_digest, "command identity digest"),
        (evidence.environment_digest, "environment digest"),
        (evidence.raw_result_artifact_id, "raw result artifact ID"),
        (evidence.raw_result_digest, "raw result digest"),
    ):
        if not _nonempty_text(value):
            blockers.append(f"validation evidence has no {label}")
    if evidence.node_id != expectation.node_id:
        blockers.append("validation evidence node ID does not match its dispatch")
    if not _nonempty_text(expectation.skill_path) or len(expectation.skill_path) > MAX_NATIVE_IDENTIFIER_LENGTH:
        blockers.append("validation evidence expectation has no bounded skill path")
    if expectation.node_id != expectation.validation_unit.node_id:
        blockers.append("validation evidence expectation node ID does not match its exact validation unit dispatch")
    if set(evidence.requirement_ids) != set(expectation.requirement_ids) or _duplicate_values(evidence.requirement_ids):
        blockers.append("validation evidence requirement IDs do not match the dispatch exactly")
    if set(expectation.requirement_ids) != set(expectation.validation_unit.requirement_ids) or _duplicate_values(expectation.requirement_ids):
        blockers.append("validation evidence expectation requirement IDs do not match its exact validation unit dispatch")
    blockers.extend(_identifier_tuple_blockers(evidence.requirement_ids, label="validation evidence requirement IDs"))
    if evidence.skill_digest != expectation.skill_digest:
        blockers.append("validation evidence skill digest does not match its dispatch")
    if dict(evidence.reference_digests) != dict(expectation.reference_digests) or _duplicate_values(tuple(path for path, _ in evidence.reference_digests)):
        blockers.append("validation evidence reference digests do not match the dispatch exactly")
    if _duplicate_values(tuple(path for path, _ in expectation.reference_digests)) or any(
        not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in expectation.reference_digests
    ):
        blockers.append("validation evidence expectation has invalid reference digests")
    if any(not _nonempty_text(path) or not _nonempty_text(digest) for path, digest in evidence.reference_digests):
        blockers.append("validation evidence reference paths and digests must be non-empty")
    if evidence.fingerprints.expected != expectation.source_state:
        blockers.append("validation evidence captured fingerprints do not match its dispatch")
    if expectation.source_state != expectation.validation_unit.source_state:
        blockers.append("validation evidence expectation source state does not match its exact validation unit dispatch")
    if evidence.command_identity_digest != expectation.command_identity_digest:
        blockers.append("validation evidence command identity digest does not match its exact validation unit dispatch")
    if evidence.environment_digest != expectation.environment_digest:
        blockers.append("validation evidence environment digest does not match its exact validation unit dispatch")
    if evidence.execution_profile != expectation.execution_profile:
        blockers.append("validation evidence execution profile does not match its dispatch")
    if expectation.execution_profile not in ExecutionProfile:
        blockers.append("validation evidence expectation has an invalid execution profile")
    if evidence.execution_location != expectation.execution_location or evidence.execution_location not in {"worker", "coordinator"}:
        blockers.append("validation evidence execution location does not match its dispatch")
    elif evidence.execution_location == "worker" and evidence.worker_created is not True:
        blockers.append("validation worker execution lacks exact worker-creation evidence")
    elif evidence.execution_location == "coordinator" and evidence.worker_created is not False:
        blockers.append("validation coordinator execution cannot claim worker creation")
    if expectation.execution_profile in {"isolated", "isolated-only"} and (
        evidence.execution_location != "worker" or evidence.worker_created is not True or evidence.fresh_context is not True
    ):
        blockers.append("isolated validation evidence requires a fresh worker execution")
    if not isinstance(evidence.fresh_context, bool):
        blockers.append("validation fresh-context evidence must be a boolean")
    if not isinstance(evidence.source_mutated, bool) or not isinstance(evidence.git_mutated, bool):
        blockers.append("validation evidence mutation fields must be booleans")
    if evidence.status not in {"passed", "failed", "blocked", "reused", "not-applicable"}:
        blockers.append("validation evidence status is invalid")
    if evidence.status == "not-applicable" and evidence.requirement_ids:
        blockers.append("not-applicable validation evidence cannot satisfy requirements")

    state_checked_status = evidence.status in {"passed", "failed", "reused", "not-applicable"}
    if state_checked_status:
        if not evidence.fingerprints.matches(evidence.fingerprints.before) or not evidence.fingerprints.matches(evidence.fingerprints.after):
            blockers.append("validation evidence did not preserve the captured source state")
        if evidence.source_mutated is not False or evidence.git_mutated is not False:
            blockers.append("validation evidence mutated source or Git state")
    satisfies = evidence.status in {"passed", "reused"} or (evidence.status == "not-applicable" and not evidence.requirement_ids)
    return EvidenceAssessment(not blockers, tuple(blockers), satisfies and not blockers)


def _proof_mapping_blockers(
    *, label: str, required_ids: Sequence[str], mapping: Sequence[tuple[str, str]], accepted_evidence_ids: Sequence[str], stale_evidence_ids: Sequence[str]
) -> tuple[str, ...]:
    """Check that every required ID maps to accepted, current evidence and diagnose missing or stale mappings."""
    blockers: list[str] = []
    required = set(required_ids)
    mapped_ids = tuple(requirement_id for requirement_id, _ in mapping)
    blockers.extend(_identifier_tuple_blockers(tuple(required_ids), label=f"{label} requirement IDs"))
    blockers.extend(_identifier_tuple_blockers(tuple(accepted_evidence_ids), label=f"accepted {label} evidence IDs"))
    if _duplicate_values(tuple(required_ids)):
        blockers.append(f"{label} requirements contain duplicate IDs")
    if _duplicate_values(mapped_ids):
        blockers.append(f"{label} proof maps a requirement more than once")
    if set(mapped_ids) != required:
        blockers.append(f"{label} proof does not map every required requirement exactly once")
    accepted = set(accepted_evidence_ids)
    stale = set(stale_evidence_ids)
    unaccepted = sorted({evidence_id for _, evidence_id in mapping} - accepted)
    if any(not _nonempty_text(requirement_id) or not _nonempty_text(evidence_id) for requirement_id, evidence_id in mapping):
        blockers.append(f"{label} proof mappings must contain non-empty IDs")
    if unaccepted:
        blockers.append(f"{label} proof references unaccepted evidence: {', '.join(unaccepted)}")
    stale_mappings = sorted({evidence_id for _, evidence_id in mapping} & stale)
    if stale_mappings:
        blockers.append(f"{label} proof references stale evidence: {', '.join(stale_mappings)}")
    return tuple(blockers)


def _planned_node_mapping_blockers(  # noqa: C901, PLR0912
    expectation: RepositoryReviewProofExpectation, proof: RepositoryReviewProof
) -> tuple[str, ...]:
    """Require one unique accepted evidence record for every executable node."""
    blockers: list[str] = []
    expected_nodes = {node.node_id: node for node in expectation.planned_evidence_nodes}
    mapped_node_ids = tuple(node_id for node_id, _ in proof.planned_node_evidence)
    mapped_evidence_ids = tuple(evidence_id for _, evidence_id in proof.planned_node_evidence)
    blockers.extend(_identifier_tuple_blockers(mapped_node_ids, label="planned-node proof node IDs"))
    blockers.extend(_identifier_tuple_blockers(mapped_evidence_ids, label="planned-node proof evidence IDs"))
    if _duplicate_values(mapped_node_ids):
        blockers.append("repository review proof maps a planned node more than once")
    if _duplicate_values(mapped_evidence_ids):
        blockers.append("repository review proof maps one evidence record to multiple planned nodes")
    if set(mapped_node_ids) != set(expected_nodes):
        blockers.append("repository review proof does not map every planned executable node exactly once")
    accepted_review = set(proof.accepted_review_evidence_ids)
    accepted_validation = set(proof.accepted_validation_evidence_ids)
    overlapping = sorted(accepted_review & accepted_validation)
    if overlapping:
        blockers.append("review and validation accepted evidence IDs overlap: " + ", ".join(overlapping))
    reused_review = {evidence_id for _, evidence_id in expectation.exact_reused_review_evidence}
    if reused_review & accepted_validation:
        blockers.append("exactly reused review evidence cannot be accepted as validation evidence")
    accepted = accepted_review | accepted_validation
    mapped = set(mapped_evidence_ids)
    expected_accepted = mapped | reused_review
    if accepted != expected_accepted:
        missing = sorted(mapped - accepted)
        missing_reuse = sorted(reused_review - accepted_review)
        unplanned = sorted(accepted - expected_accepted)
        if missing:
            blockers.append("planned nodes reference unaccepted evidence: " + ", ".join(missing))
        if missing_reuse:
            blockers.append("routed exact-reuse evidence is not accepted review evidence: " + ", ".join(missing_reuse))
        if unplanned:
            blockers.append("accepted evidence is neither mapped to a planned executable node nor exact routed reuse: " + ", ".join(unplanned))
    reuse_node_overlap = sorted(mapped & reused_review)
    if reuse_node_overlap:
        blockers.append("exactly reused evidence cannot also satisfy an executable node: " + ", ".join(reuse_node_overlap))
    stale = sorted(expected_accepted & set(proof.stale_evidence_ids))
    if stale:
        blockers.append("planned nodes reference stale evidence: " + ", ".join(stale))
    mapped_by_node = dict(proof.planned_node_evidence)
    final_evidence_id = mapped_by_node.get(expectation.final_synthesis_identity[0])
    if final_evidence_id != proof.final_synthesis_evidence_id:
        blockers.append("final synthesis evidence does not match the planned repository synthesis node")
    for node_id, evidence_id in proof.planned_node_evidence:
        node = expected_nodes.get(node_id)
        if node is None:
            continue
        expected_set = accepted_validation if node.mode == "validation" else accepted_review
        if evidence_id not in expected_set:
            blockers.append(f"planned {node.mode} node maps to the wrong evidence kind: {node_id} -> {evidence_id}")
    return tuple(blockers)


def assess_repository_review_proof(  # noqa: C901, PLR0912
    expectation: RepositoryReviewProofExpectation, proof: RepositoryReviewProof
) -> Assessment:
    """Require complete, reusable evidence mappings before final synthesis is trusted."""
    blockers: list[str] = []
    if not isinstance(expectation, RepositoryReviewProofExpectation):
        return Assessment(feasible=False, blockers=("repository review proof requires a typed planner-derived expectation",))
    if not _current_evidence_schema(proof.schema_version):
        blockers.append(f"repository review proof schema must be exactly {EVIDENCE_SCHEMA_VERSION}")
    for value, label in (
        (proof.proof_id, "proof ID"),
        (proof.plan_digest, "plan digest"),
        (proof.final_synthesis_evidence_id, "final synthesis evidence ID"),
        (proof.artifact_manifest_id, "artifact manifest ID"),
        (proof.artifact_manifest_digest, "artifact manifest digest"),
        (proof.verifier_id, "verifier ID"),
    ):
        if not _nonempty_text(value):
            blockers.append(f"repository review proof has no {label}")
    if not _has_three_fingerprints(proof.source_state):
        blockers.append("repository review proof must name three source fingerprints")
    for actual, expected, label in (
        (proof.plan_digest, expectation.plan_digest, "plan digest"),
        (proof.source_state, expectation.source_state, "source state"),
        (proof.required_review_requirement_ids, expectation.required_review_requirement_ids, "required review requirement IDs"),
        (proof.exact_reused_review_evidence, expectation.exact_reused_review_evidence, "exact reused review evidence"),
        (proof.required_validation_requirement_ids, expectation.required_validation_requirement_ids, "required validation requirement IDs"),
    ):
        if actual != expected:
            blockers.append(f"repository review proof {label} do not match the planner-derived expectation")
    blockers.extend(_identifier_tuple_blockers(proof.stale_evidence_ids, label="stale evidence IDs"))
    blockers.extend(_identifier_tuple_blockers(proof.resolved_handoff_ids, label="resolved handoff IDs"))
    blockers.extend(_identifier_tuple_blockers(proof.unresolved_handoff_ids, label="unresolved handoff IDs"))
    if any(not _runtime_isinstance(discovery, RoutingDiscovery) for discovery in proof.routing_discoveries):
        blockers.append("repository review proof routing discoveries must be typed")
    else:
        blockers.extend(
            _identifier_tuple_blockers(
                tuple(discovery.handoff_id for discovery in proof.routing_discoveries), label="repository review proof routing discovery handoff IDs"
            )
        )
    handoff_overlap = tuple(sorted(set(proof.resolved_handoff_ids) & set(proof.unresolved_handoff_ids)))
    if handoff_overlap:
        blockers.append("repository review proof handoffs cannot be both resolved and unresolved: " + ", ".join(handoff_overlap))
    blockers.extend(_planned_node_mapping_blockers(expectation, proof))
    reused_requirement_ids = {requirement_id for requirement_id, _ in expectation.exact_reused_review_evidence}
    proof_reuse_mapping = tuple(
        sorted((requirement_id, evidence_id) for requirement_id, evidence_id in proof.review_requirement_evidence if requirement_id in reused_requirement_ids)
    )
    if proof_reuse_mapping != expectation.exact_reused_review_evidence:
        blockers.append("repository review proof substitutes routed exact-reuse evidence IDs")
    blockers.extend(
        _proof_mapping_blockers(
            label="review",
            required_ids=proof.required_review_requirement_ids,
            mapping=proof.review_requirement_evidence,
            accepted_evidence_ids=proof.accepted_review_evidence_ids,
            stale_evidence_ids=proof.stale_evidence_ids,
        )
    )
    blockers.extend(
        _proof_mapping_blockers(
            label="validation",
            required_ids=proof.required_validation_requirement_ids,
            mapping=proof.validation_requirement_evidence,
            accepted_evidence_ids=proof.accepted_validation_evidence_ids,
            stale_evidence_ids=proof.stale_evidence_ids,
        )
    )
    if proof.final_synthesis_evidence_id not in set(proof.accepted_review_evidence_ids):
        blockers.append("final synthesis evidence is not accepted review evidence")
    if proof.final_synthesis_evidence_id in set(proof.stale_evidence_ids):
        blockers.append("final synthesis evidence is stale")
    if proof.unresolved_handoff_ids:
        blockers.append("repository review proof has unresolved routing handoffs: " + ", ".join(proof.unresolved_handoff_ids))
    return Assessment(not blockers, tuple(blockers))


def review_source_state_blockers(  # noqa: PLR0911 - fail closed at each provenance boundary.
    plan: GraphPlan, expectation: ReviewEvidenceExpectation, evidence: ReviewEvidence, source_state: tuple[str, str, str]
) -> tuple[str, ...]:
    """Accept old audit bytes only through a planner-bound unchanged-input proof."""
    if expectation.source_state == source_state:
        return ()
    transitions = tuple(item for item in plan.audit_reuse_transitions if item.evidence_id == evidence.evidence_id)
    if len(transitions) != 1:
        return (f"review evidence has a different source state without verified reuse: {evidence.evidence_id}",)
    transition = transitions[0]
    inputs = expectation.audit_input_identity
    if (
        expectation.mode != "audit"
        or evidence.mode != "audit"
        or evidence.status not in {"completed", "no-findings"}
        or inputs is None
        or evidence.predecessor_evidence_ids
        or expectation.execution_profile != plan.execution_profile
    ):
        return ("cross-capture reuse requires a complete independent audit leaf with bound inputs",)
    if (transition.source_state, transition.target_state, transition.artifact_digest) != (expectation.source_state, source_state, evidence.raw_result_digest):
        return ("audit reuse transition differs from original artifact or current source state",)
    identities = tuple(item for item in plan.reused_review_identities if item.evidence_id == evidence.evidence_id)
    if changed := {item.requirement_id for item in identities} ^ set(evidence.requirement_ids):
        return ("audit reuse routed requirements changed: " + ", ".join(sorted(changed)),)
    expected = {key: getattr(evidence, key) for key in ("skill_id", "skill_path", "skill_digest", "reference_digests", "mode")}
    expected["planned_paths"] = inputs.owned_paths
    for item in identities:
        if (changed_field := next((key for key, value in expected.items() if getattr(item, key) != value), None)) is not None:
            return (f"audit reuse identity changed for {item.requirement_id} ({changed_field})",)
    snapshots = {item.source_state: item for item in plan.reuse_source_snapshots}
    if len(snapshots) != len(plan.reuse_source_snapshots) or transition.source_state not in snapshots or source_state not in snapshots:
        return ("audit reuse requires unique origin and target source snapshots",)
    try:
        verify_reuse_inputs(snapshots[transition.source_state], snapshots[source_state], inputs, transition)
    except ValueError as error:
        return (str(error),)
    return ()


def _review_bundle_blockers(  # noqa: C901, PLR0912
    proof_expectation: RepositoryReviewProofExpectation, proof: RepositoryReviewProof, records: Sequence[tuple[ReviewEvidenceExpectation, ReviewEvidence]]
) -> tuple[tuple[str, ...], dict[str, tuple[ReviewEvidenceExpectation, ReviewEvidence]]]:
    """Index review records by evidence ID and check their identity, source state, and reuse against the proof."""
    blockers = list(_identifier_tuple_blockers(tuple(evidence.evidence_id for _, evidence in records), label="review bundle evidence IDs"))
    by_id = {evidence.evidence_id: (expectation, evidence) for expectation, evidence in records}
    accepted_handoff_ids = tuple(
        handoff_id for evidence_id in proof.accepted_review_evidence_ids if evidence_id in by_id for handoff_id in by_id[evidence_id][1].handoff_ids
    )
    if _duplicate_values(accepted_handoff_ids):
        blockers.append("accepted review evidence handoff IDs must be globally unique")
    accepted_discoveries = tuple(
        sorted(
            (
                discovery
                for evidence_id in proof.accepted_review_evidence_ids
                if evidence_id in by_id
                for discovery in by_id[evidence_id][1].routing_discoveries
            ),
            key=lambda discovery: discovery.handoff_id,
        )
    )
    proof_discoveries = (
        tuple(sorted(proof.routing_discoveries, key=lambda discovery: discovery.handoff_id))
        if all(isinstance(discovery, RoutingDiscovery) for discovery in proof.routing_discoveries)
        else ()
    )
    if proof_discoveries != accepted_discoveries:
        blockers.append("repository review proof routing discoveries do not equal verified accepted review evidence mappings")
    decisions = {decision.catalog_id: decision.disposition for decision in proof_expectation.plan.routing_decisions}
    resolved_dispositions = {"exact-evidence-reused", "selected", "user-excluded"}
    derived_resolved_handoff_ids = tuple(
        sorted(discovery.handoff_id for discovery in accepted_discoveries if decisions.get(discovery.catalog_id) in resolved_dispositions)
    )
    derived_unresolved_handoff_ids = tuple(
        sorted(discovery.handoff_id for discovery in accepted_discoveries if decisions.get(discovery.catalog_id) not in resolved_dispositions)
    )
    if proof.resolved_handoff_ids != derived_resolved_handoff_ids:
        blockers.append("repository review proof resolved handoffs do not match verified current routing decisions")
    if proof.unresolved_handoff_ids != derived_unresolved_handoff_ids:
        blockers.append("repository review proof unresolved handoffs do not match verified current routing decisions")
    accounted_handoff_ids = tuple(sorted((*proof.resolved_handoff_ids, *proof.unresolved_handoff_ids)))
    if accounted_handoff_ids != tuple(sorted(accepted_handoff_ids)):
        blockers.append("repository review proof resolved and unresolved handoffs do not equal accepted review evidence handoffs")
    extra_ids = sorted(set(by_id) - set(proof.accepted_review_evidence_ids))
    if extra_ids:
        blockers.append("review bundle contains evidence not accepted by the proof: " + ", ".join(extra_ids))
    for evidence_id in proof.accepted_review_evidence_ids:
        record = by_id.get(evidence_id)
        if record is None:
            blockers.append(f"accepted review evidence is missing from the bundle: {evidence_id}")
            continue
        expectation, evidence = record
        assessment = assess_review_evidence(expectation, evidence)
        blockers.extend(f"{evidence_id}: {blocker}" for blocker in assessment.blockers)
        if not assessment.satisfies_requirements:
            blockers.append(f"accepted review evidence does not satisfy its requirements: {evidence_id}")
        blockers.extend(review_source_state_blockers(proof_expectation.plan, expectation, evidence, proof.source_state))
    synthesis_record = by_id.get(proof.final_synthesis_evidence_id)
    if synthesis_record is not None:
        expectation, evidence = synthesis_record
        for owner, identity in (("expectation", expectation), ("envelope", evidence)):
            observed = (identity.node_id, identity.skill_id, identity.mode)
            if observed != proof_expectation.final_synthesis_identity:
                blockers.append(f"final synthesis evidence {owner} identity must be node/skill/mode {'/'.join(proof_expectation.final_synthesis_identity)}")
    for reuse in proof_expectation.reused_review_identities:
        record = by_id.get(reuse.evidence_id)
        if record is None:
            continue
        record_expectation, envelope = record
        for owner, identity in (("expectation", record_expectation), ("envelope", envelope)):
            if not reuse.matches_review(identity):
                blockers.append(f"exactly reused review evidence {owner} identity does not match routed requirement {reuse.requirement_id}")
        if not reuse.matches_target(record_expectation):
            blockers.append(f"exactly reused independent-review evidence expectation provenance does not match routed requirement {reuse.requirement_id}")
    return tuple(blockers), by_id


def _validation_bundle_blockers(
    proof: RepositoryReviewProof, records: Sequence[tuple[ValidationEvidenceExpectation, ValidationEvidence]]
) -> tuple[tuple[str, ...], dict[str, tuple[ValidationEvidenceExpectation, ValidationEvidence]]]:
    """Index validation records by evidence ID and compare outcomes and source states with the proof."""
    blockers = list(_identifier_tuple_blockers(tuple(evidence.evidence_id for _, evidence in records), label="validation bundle evidence IDs"))
    by_id = {evidence.evidence_id: (expectation, evidence) for expectation, evidence in records}
    extra_ids = sorted(set(by_id) - set(proof.accepted_validation_evidence_ids))
    if extra_ids:
        blockers.append("validation bundle contains evidence not accepted by the proof: " + ", ".join(extra_ids))
    for evidence_id in proof.accepted_validation_evidence_ids:
        record = by_id.get(evidence_id)
        if record is None:
            blockers.append(f"accepted validation evidence is missing from the bundle: {evidence_id}")
            continue
        expectation, evidence = record
        assessment = assess_validation_evidence(expectation, evidence)
        blockers.extend(f"{evidence_id}: {blocker}" for blocker in assessment.blockers)
        # A verified failure completes execution evidence, but does not pass validation.
        if not (assessment.satisfies_requirements or (assessment.feasible and evidence.status == "failed")):
            blockers.append(f"accepted validation evidence does not satisfy its requirements: {evidence_id}")
        if expectation.source_state != proof.source_state:
            blockers.append(f"accepted validation evidence has a different source state: {evidence_id}")
    return tuple(blockers), by_id


def _mapping_ownership_blockers(*, label: str, mapping: Sequence[tuple[str, str]], records: Mapping[str, tuple[Any, Any]]) -> tuple[str, ...]:
    """Check that both the dispatch expectation and its evidence claim each mapped requirement."""
    blockers: list[str] = []
    for requirement_id, evidence_id in mapping:
        record = records.get(evidence_id)
        if record is None:
            continue
        expectation, evidence = record
        if requirement_id not in expectation.requirement_ids:
            blockers.append(f"{label} proof requirement is not owned by its evidence expectation: {requirement_id} -> {evidence_id}")
        if requirement_id not in evidence.requirement_ids:
            blockers.append(f"{label} proof requirement is not owned by its evidence envelope: {requirement_id} -> {evidence_id}")
    return tuple(blockers)


def _planned_mapping_blockers(
    *,
    label: str,
    proof_mapping: Sequence[tuple[str, str]],
    planned_mapping: Sequence[tuple[str, str]],
    planned_node_evidence: Sequence[tuple[str, str]],
    records: Mapping[str, tuple[Any, Any]],
) -> tuple[str, ...]:
    """Compare proof mappings with the worker nodes and evidence IDs assigned during planning."""
    blockers: list[str] = []
    planned_nodes = dict(planned_mapping)
    evidence_by_node = dict(planned_node_evidence)
    for requirement_id, evidence_id in proof_mapping:
        expected_node_id = planned_nodes.get(requirement_id)
        record = records.get(evidence_id)
        if expected_node_id is not None and evidence_by_node.get(expected_node_id) != evidence_id:
            blockers.append(
                f"{label} proof requirement evidence does not match its planned-node evidence mapping: "
                f"{requirement_id} -> {evidence_id}, expected {evidence_by_node.get(expected_node_id)}"
            )
        if expected_node_id is not None and record is not None and record[0].node_id != expected_node_id:
            blockers.append(
                f"{label} proof requirement evidence does not match its planner-derived node: "
                f"{requirement_id} -> {record[0].node_id}, expected {expected_node_id}"
            )
    return tuple(blockers)


def _planned_node_bundle_blockers(  # noqa: C901, PLR0912, PLR0915
    expectation: RepositoryReviewProofExpectation,
    proof: RepositoryReviewProof,
    review_records: Mapping[str, tuple[ReviewEvidenceExpectation, ReviewEvidence]],
    validation_records: Mapping[str, tuple[ValidationEvidenceExpectation, ValidationEvidence]],
) -> tuple[str, ...]:
    """Bind every mapped artifact envelope to its exact planned node identity."""
    blockers: list[str] = []
    planned = {node.node_id: node for node in expectation.planned_evidence_nodes}
    evidence_by_node = dict(proof.planned_node_evidence)
    accepted = set(proof.accepted_review_evidence_ids) | set(proof.accepted_validation_evidence_ids)
    for node_id, evidence_id in proof.planned_node_evidence:
        node = planned.get(node_id)
        if node is None:
            continue
        if node.mode == "validation":
            record = validation_records.get(evidence_id)
            if record is None:
                blockers.append(f"planned validation node has no validation evidence record: {node_id}")
                continue
            record_expectation, envelope = record
            expectation_identity = (
                record_expectation.node_id,
                record_expectation.skill_path,
                record_expectation.skill_digest,
                record_expectation.reference_digests,
                digest_json(asdict(record_expectation.validation_unit)),
            )
            planned_identity = (node.node_id, node.skill_path, node.skill_digest, node.reference_digests, node.validation_unit_digest)
            envelope_identity = (envelope.node_id, envelope.skill_digest, envelope.reference_digests)
            planned_envelope_identity = (node.node_id, node.skill_digest, node.reference_digests)
            if expectation_identity != planned_identity:
                blockers.append(f"planned validation evidence identity does not match node {node_id}")
            if envelope_identity != planned_envelope_identity:
                blockers.append(f"planned validation evidence envelope provenance does not match node {node_id}")
        else:
            record = review_records.get(evidence_id)
            if record is None:
                blockers.append(f"planned {node.mode} node has no review evidence record: {node_id}")
                continue
            record_expectation, envelope = record
            planned_identity = (node.node_id, node.skill_id, node.skill_path, node.skill_digest, node.reference_digests, node.mode)
            expectation_identity = (
                record_expectation.node_id,
                record_expectation.skill_id,
                record_expectation.skill_path,
                record_expectation.skill_digest,
                record_expectation.reference_digests,
                record_expectation.mode,
            )
            envelope_identity = (envelope.node_id, envelope.skill_id, envelope.skill_path, envelope.skill_digest, envelope.reference_digests, envelope.mode)
            if expectation_identity != planned_identity:
                blockers.append(f"review evidence expectation identity does not match planned node {node_id}")
            if envelope_identity != planned_identity:
                blockers.append(f"review evidence envelope identity does not match planned node {node_id}")
            if node.mode in {"fix", "independent-review"} and (
                record_expectation.change_target != node.change_target
                or record_expectation.planned_paths != node.planned_paths
                or record_expectation.planned_path_line_bounds != node.planned_path_line_bounds
            ):
                blockers.append(f"{node.mode} evidence provenance does not match planned node {node_id}")
    for node in expectation.planned_evidence_nodes:
        if node.mode != "synthesis":
            continue
        synthesis_evidence_id = evidence_by_node.get(node.node_id)
        if synthesis_evidence_id not in accepted:
            continue
        missing_predecessors = tuple(predecessor for predecessor in node.predecessors if evidence_by_node.get(predecessor) not in accepted)
        if missing_predecessors:
            blockers.append(f"synthesis node {node.node_id} lacks accepted mapped predecessor evidence: " + ", ".join(missing_predecessors))
        record = review_records.get(synthesis_evidence_id)
        if record is None:
            continue
        expected_predecessor_evidence = tuple(
            dict.fromkeys(
                (
                    *(evidence_by_node[predecessor] for predecessor in node.predecessors if predecessor in evidence_by_node),
                    *_synthesis_reused_evidence_ids(expectation.plan, node.node_id),
                )
            )
        )
        record_expectation, envelope = record
        if record_expectation.predecessor_evidence_ids != expected_predecessor_evidence:
            blockers.append(f"synthesis expectation predecessor evidence does not match planner mappings: {node.node_id}")
        if envelope.predecessor_evidence_ids != expected_predecessor_evidence:
            blockers.append(f"synthesis evidence predecessor coverage does not match planner mappings: {node.node_id}")
    return tuple(blockers)


def _artifact_manifest_blockers(  # noqa: C901, PLR0912, PLR0915
    proof: RepositoryReviewProof,
    manifest: ArtifactManifest | None,
    trusted_verifier: TrustedArtifactVerifier | None,
    review_records: Mapping[str, tuple[ReviewEvidenceExpectation, ReviewEvidence]],
    validation_records: Mapping[str, tuple[ValidationEvidenceExpectation, ValidationEvidence]],
) -> tuple[str, ...]:
    """Verify artifact claims and recomputed digests against the trusted verifier and repository proof."""
    blockers: list[str] = []
    if not isinstance(trusted_verifier, TrustedArtifactVerifier):
        blockers.append("artifact verification requires a typed trusted verifier")
        return tuple(blockers)
    if trusted_verifier.digest_algorithm != "sha256":
        blockers.append(f"artifact verifier uses an unsupported digest algorithm: {trusted_verifier.digest_algorithm}")
    if proof.verifier_id != trusted_verifier.verifier_id:
        blockers.append(f"repository review proof names an unknown verifier: {proof.verifier_id}")
    if any(not _runtime_isinstance(artifact, ArtifactPayload) for artifact in trusted_verifier.artifacts):
        blockers.append("artifact verifier contains an untyped payload")
        return tuple(blockers)
    verifier_artifact_ids = tuple(artifact.artifact_id for artifact in trusted_verifier.artifacts)
    blockers.extend(_identifier_tuple_blockers(verifier_artifact_ids, label="artifact verifier artifact IDs"))
    if any(not _runtime_isinstance(artifact.content, bytes) for artifact in trusted_verifier.artifacts):
        blockers.append("artifact verifier payload content must be bytes")
        return tuple(blockers)
    verifier_artifacts = {artifact.artifact_id: artifact.content for artifact in trusted_verifier.artifacts}
    if not isinstance(manifest, ArtifactManifest):
        blockers.append("artifact verification requires a typed manifest")
        return tuple(blockers)
    if not _current_evidence_schema(manifest.schema_version):
        blockers.append(f"artifact manifest schema must be exactly {EVIDENCE_SCHEMA_VERSION}")
    if manifest.manifest_id != proof.artifact_manifest_id:
        blockers.append("artifact manifest ID does not match the repository review proof")
    if manifest.verifier_id != trusted_verifier.verifier_id:
        blockers.append("artifact manifest verifier does not match the trusted verifier")
    if any(not _nonempty_text(value) for value in (manifest.manifest_id, manifest.verifier_id, manifest.manifest_digest)):
        blockers.append("artifact manifest identity and digest must be non-empty strings")
    if any(not _runtime_isinstance(entry, ArtifactManifestEntry) for entry in manifest.entries):
        blockers.append("artifact manifest contains an untyped entry")
        return tuple(blockers)

    evidence_ids = tuple(entry.evidence_id for entry in manifest.entries)
    artifact_ids = tuple(entry.artifact_id for entry in manifest.entries)
    blockers.extend(_identifier_tuple_blockers(evidence_ids, label="artifact manifest evidence IDs"))
    blockers.extend(_identifier_tuple_blockers(artifact_ids, label="artifact manifest artifact IDs"))
    accepted_ids = set(proof.accepted_review_evidence_ids) | set(proof.accepted_validation_evidence_ids)
    if set(evidence_ids) != accepted_ids:
        missing = sorted(accepted_ids - set(evidence_ids))
        extra = sorted(set(evidence_ids) - accepted_ids)
        detail = []
        if missing:
            detail.append("missing " + ", ".join(missing))
        if extra:
            detail.append("unexpected " + ", ".join(extra))
        blockers.append("artifact manifest does not cover accepted evidence exactly: " + "; ".join(detail))
    if set(artifact_ids) != set(verifier_artifacts):
        blockers.append("artifact manifest does not cover trusted verifier artifacts exactly")

    for entry in manifest.entries:
        if any(not _nonempty_text(value) for value in (entry.evidence_id, entry.artifact_id, entry.artifact_digest, entry.entry_digest)):
            blockers.append(f"artifact manifest entry fields must be non-empty strings: {entry.evidence_id!r}")
            continue
        expected_entry_digest = _manifest_entry_digest(evidence_id=entry.evidence_id, artifact_id=entry.artifact_id, artifact_digest=entry.artifact_digest)
        if entry.entry_digest != expected_entry_digest:
            blockers.append(f"artifact manifest entry digest does not verify: {entry.evidence_id}")
        content = verifier_artifacts.get(entry.artifact_id)
        if content is not None and entry.artifact_digest != digest_bytes(content):
            blockers.append(f"artifact manifest artifact digest does not verify: {entry.evidence_id}")
        review_record = review_records.get(entry.evidence_id)
        validation_record = validation_records.get(entry.evidence_id)
        record = review_record or validation_record
        if record is not None:
            evidence = record[1]
            if (entry.artifact_id, entry.artifact_digest) != (evidence.raw_result_artifact_id, evidence.raw_result_digest):
                blockers.append(f"artifact manifest entry does not match its evidence envelope: {entry.evidence_id}")
        if content is not None and review_record is not None:
            expectation, evidence = review_record
            blockers.extend(f"{entry.evidence_id}: {blocker}" for blocker in _review_native_result_blockers(content, expectation, evidence))
        if content is not None and validation_record is not None:
            expectation, evidence = validation_record
            blockers.extend(f"{entry.evidence_id}: {blocker}" for blocker in _validation_native_result_blockers(content, expectation, evidence))

    recomputed_manifest_digest = _manifest_digest(manifest)
    if manifest.manifest_digest != recomputed_manifest_digest:
        blockers.append("artifact manifest digest does not verify")
    if proof.artifact_manifest_digest != recomputed_manifest_digest:
        blockers.append("repository review proof artifact manifest digest does not verify")
    return tuple(blockers)


def assess_evidence_bundle(  # noqa: PLR0913
    expectation: RepositoryReviewProofExpectation,
    proof: RepositoryReviewProof,
    *,
    review_records: Sequence[tuple[ReviewEvidenceExpectation, ReviewEvidence]],
    validation_records: Sequence[tuple[ValidationEvidenceExpectation, ValidationEvidence]],
    artifact_manifest: ArtifactManifest | None = None,
    trusted_verifier: TrustedArtifactVerifier | None = None,
) -> EvidenceBundleAssessment:
    """Verify every evidence object trusted by one repository review proof."""
    blockers = list(assess_repository_review_proof(expectation, proof).blockers)
    review_blockers, review_ids = _review_bundle_blockers(expectation, proof, review_records)
    validation_blockers, validation_ids = _validation_bundle_blockers(proof, validation_records)
    blockers.extend(review_blockers)
    blockers.extend(validation_blockers)
    blockers.extend(_mapping_ownership_blockers(label="review", mapping=proof.review_requirement_evidence, records=review_ids))
    blockers.extend(_mapping_ownership_blockers(label="validation", mapping=proof.validation_requirement_evidence, records=validation_ids))
    blockers.extend(
        _planned_mapping_blockers(
            label="review",
            proof_mapping=proof.review_requirement_evidence,
            planned_mapping=expectation.review_requirement_nodes,
            planned_node_evidence=proof.planned_node_evidence,
            records=review_ids,
        )
    )
    blockers.extend(
        _planned_mapping_blockers(
            label="validation",
            proof_mapping=proof.validation_requirement_evidence,
            planned_mapping=expectation.validation_requirement_nodes,
            planned_node_evidence=proof.planned_node_evidence,
            records=validation_ids,
        )
    )
    blockers.extend(_planned_node_bundle_blockers(expectation, proof, review_ids, validation_ids))
    blockers.extend(_artifact_manifest_blockers(proof, artifact_manifest, trusted_verifier, review_ids, validation_ids))
    overlapping_ids = sorted(set(review_ids) & set(validation_ids))
    if overlapping_ids:
        blockers.append("review and validation evidence IDs overlap: " + ", ".join(overlapping_ids))
    return EvidenceBundleAssessment(
        feasible=not blockers, blockers=tuple(blockers), proof_id=proof.proof_id, plan_digest=expectation.plan_digest, source_state=expectation.source_state
    )


def stop_after_worker_creation_failure(failure: CreationFailure) -> ResumeManifest:
    """Halt dispatch and account for all work requiring a fresh worker."""
    _validate_unique_ids((node.node_id for node in failure.planned_nodes), label="planned node")
    _validate_unique_ids(failure.accepted_node_ids, label="accepted node")
    _validate_unique_ids(failure.unaccepted_node_ids, label="unaccepted node")
    by_id = {node.node_id: node for node in failure.planned_nodes}
    if failure.failed_node_id not in by_id:
        msg = "failed node must belong to the planned graph"
        raise ValueError(msg)
    accepted = set(failure.accepted_node_ids)
    unknown_accepted = sorted(accepted - set(by_id))
    if unknown_accepted:
        msg = "accepted nodes do not belong to the planned graph: " + ", ".join(unknown_accepted)
        raise ValueError(msg)
    unknown_unaccepted = sorted(set(failure.unaccepted_node_ids) - set(by_id))
    if unknown_unaccepted:
        msg = "unaccepted nodes do not belong to the planned graph: " + ", ".join(unknown_unaccepted)
        raise ValueError(msg)
    overlap = sorted(accepted & set(failure.unaccepted_node_ids))
    if overlap:
        msg = "accepted and unaccepted nodes must be disjoint: " + ", ".join(overlap)
        raise ValueError(msg)
    if failure.failed_node_id in accepted:
        msg = "failed node cannot be accepted"
        raise ValueError(msg)

    def resume_node(node: WorkerNode) -> ResumeNode:
        """Preserve the failed worker's assignment and provenance for the resume plan."""
        return ResumeNode(
            node_id=node.node_id,
            skill_id=node.skill_id,
            skill_path=node.skill_path,
            mode=node.mode,
            requirement_ids=node.requirement_ids,
            priority=node.priority,
            predecessors=node.predecessors,
            coverage=node.coverage,
            router_ids=node.router_ids,
            rule_ids=node.rule_ids,
            selection_reasons=node.selection_reasons,
            owners=node.owners,
            instruction_paths=node.instruction_paths,
            static_references=node.static_references,
        )

    remaining = tuple(resume_node(node) for node in failure.planned_nodes if node.node_id not in accepted)
    unaccepted_ids = set(failure.unaccepted_node_ids) | {failure.failed_node_id} | {node.node_id for node in remaining}
    return ResumeManifest(
        reason=f"worker creation failed for {failure.failed_node_id}; no later node was dispatched",
        source_state=failure.source_state,
        undispatched_nodes=remaining,
        unaccepted_nodes=tuple(resume_node(node) for node in failure.planned_nodes if node.node_id in unaccepted_ids),
        outstanding_validation_mappings=tuple(item for item in failure.validation_mappings if item.validation_unit_id in unaccepted_ids),
        accepted_nonexecution_catalog_ids=failure.accepted_nonexecution_catalog_ids,
        journal_location=failure.journal_location,
        dispatch_halted=True,
        fresh_root_task_may_be_required=True,
        complete_node_count=len(failure.planned_nodes),
        execution_epochs=failure.execution_epochs,
        current_epoch_ordinal=failure.current_epoch_ordinal,
        routing_catalog_closed=failure.routing_catalog_closed,
        unresolved_handoff_ids=failure.unresolved_handoff_ids,
        routing_revalidation_required=failure.routing_revalidation_required,
    )


def _missing_completion_evidence(required: Sequence[str], satisfied: Sequence[str], label: str) -> str | None:
    """Return a sorted diagnostic for unsatisfied IDs or None when every requirement is covered."""
    missing = sorted(set(required) - set(satisfied))
    return f"{label}: {', '.join(missing)}" if missing else None


def assess_completion(evidence: CompletionEvidence) -> Assessment:  # noqa: C901
    """Return whether the review can complete, with the blockers that prevented completion.

    Reconcile the caller's coverage claims against the verified review and
    validation records. Outstanding handoffs or missing synthesis also block completion.
    """
    blockers: list[str] = []
    expectation = evidence.repository_review_expectation
    proof = evidence.repository_review_proof
    bound = _runtime_isinstance(expectation, RepositoryReviewProofExpectation) and _runtime_isinstance(proof, RepositoryReviewProof)
    records_typed = (
        isinstance(evidence.review_records, tuple)
        and all(
            isinstance(record, tuple) and len(record) == 2 and isinstance(record[0], ReviewEvidenceExpectation) and isinstance(record[1], ReviewEvidence)
            for record in evidence.review_records
        )
        and isinstance(evidence.validation_records, tuple)
        and all(
            isinstance(record, tuple)
            and len(record) == 2
            and isinstance(record[0], ValidationEvidenceExpectation)
            and isinstance(record[1], ValidationEvidence)
            for record in evidence.validation_records
        )
    )
    bundle_verified = False
    if not bound:
        blockers.append("completion requires the exact typed repository proof expectation and proof")
    elif not records_typed:
        blockers.append("completion requires complete typed review and validation evidence records")
    else:
        verified_bundle = assess_evidence_bundle(
            expectation,
            proof,
            review_records=evidence.review_records,
            validation_records=evidence.validation_records,
            artifact_manifest=evidence.artifact_manifest,
            trusted_verifier=evidence.trusted_artifact_verifier,
        )
        blockers.extend(f"repository review evidence bundle: {blocker}" for blocker in verified_bundle.blockers)
        bundle_verified = verified_bundle.feasible and not verified_bundle.blockers

    if bound and bundle_verified:
        planned_nodes = expectation.planned_evidence_nodes
        evidence_by_node = dict(proof.planned_node_evidence)
        accepted_review = set(proof.accepted_review_evidence_ids)
        accepted_validation = set(proof.accepted_validation_evidence_ids)
        expected_required_reviews = expectation.required_review_requirement_ids
        mapped_review_requirements = {requirement_id for requirement_id, evidence_id in proof.review_requirement_evidence if evidence_id in accepted_review}
        expected_completed_reviews = tuple(sorted(set(expectation.plan.selected_review_requirements) & mapped_review_requirements))
        expected_reused_reviews = tuple(
            sorted(requirement_id for requirement_id, evidence_id in expectation.exact_reused_review_evidence if evidence_id in accepted_review)
        )
        required_node_ids = {node.node_id for node in expectation.plan.actual_worker_nodes if node.required}
        expected_validation_nodes = tuple(node.node_id for node in planned_nodes if node.mode == "validation" and node.node_id in required_node_ids)
        expected_accepted_validation = tuple(node_id for node_id in expected_validation_nodes if evidence_by_node.get(node_id) in accepted_validation)
        expected_synthesis_nodes = tuple(node.node_id for node in planned_nodes if node.mode == "synthesis")
        expected_accepted_synthesis = tuple(node_id for node_id in expected_synthesis_nodes if evidence_by_node.get(node_id) in accepted_review)
        independent_nodes = tuple(node.node_id for node in planned_nodes if node.mode == "independent-review")
        independent_reuse = tuple(item for item in expectation.reused_review_identities if item.mode == "independent-review")
        expected_independent_required = bool(independent_nodes or independent_reuse)
        expected_independent_accepted = (
            expected_independent_required
            and all(evidence_by_node.get(node_id) in accepted_review for node_id in independent_nodes)
            and all(item.evidence_id in accepted_review for item in independent_reuse)
        )
        expected_final_synthesized = evidence_by_node.get(expectation.final_synthesis_identity[0]) in accepted_review
        for actual, expected, label in (
            (evidence.required_requirement_ids, expected_required_reviews, "required review coverage"),
            (evidence.completed_requirement_ids, expected_completed_reviews, "completed review coverage"),
            (evidence.exact_reused_requirement_ids, expected_reused_reviews, "exact-reuse review coverage"),
            (evidence.required_validation_node_ids, expected_validation_nodes, "required validation coverage"),
            (evidence.accepted_validation_node_ids, expected_accepted_validation, "accepted validation coverage"),
            (evidence.required_synthesis_node_ids, expected_synthesis_nodes, "required synthesis coverage"),
            (evidence.accepted_synthesis_node_ids, expected_accepted_synthesis, "accepted synthesis coverage"),
            (evidence.independent_review_required, expected_independent_required, "independent-review requirement"),
            (evidence.independent_review_accepted, expected_independent_accepted, "independent-review acceptance"),
            (evidence.final_report_synthesized, expected_final_synthesized, "final synthesis status"),
        ):
            if actual != expected:
                blockers.append(f"caller-supplied {label} does not match the verified repository proof")

        completed_review_requirements = tuple(sorted(mapped_review_requirements))
        completed_validation_requirements = tuple(
            sorted(requirement_id for requirement_id, evidence_id in proof.validation_requirement_evidence if evidence_id in accepted_validation)
        )
        for required, satisfied, label in (
            (expected_required_reviews, completed_review_requirements, "required review requirements are incomplete"),
            (expectation.required_validation_requirement_ids, completed_validation_requirements, "required validation requirements are incomplete"),
            (expected_validation_nodes, expected_accepted_validation, "baseline or required validation is incomplete"),
            (expected_synthesis_nodes, expected_accepted_synthesis, "required production synthesis is incomplete"),
            (
                (*independent_nodes, *(item.requirement_id for item in independent_reuse)),
                (*independent_nodes, *(item.requirement_id for item in independent_reuse)) if expected_independent_accepted else (),
                "required independent repository review is incomplete",
            ),
        ):
            if (blocker := _missing_completion_evidence(required, satisfied, label)) is not None:
                blockers.append(blocker)

    documentation_blocker = _missing_completion_evidence(
        evidence.required_documentation_ids, evidence.completed_documentation_ids, "required documentation or citation coverage is incomplete"
    )
    if documentation_blocker is not None:
        blockers.append(documentation_blocker)
    valid_execution_profile = evidence.execution_profile in ExecutionProfile
    if not valid_execution_profile:
        blockers.append("final execution profile must be exactly grouped, isolated, isolated-only, or mixed")
    elif bound and evidence.execution_profile != expectation.plan.execution_profile:
        blockers.append("final execution profile does not match the bound graph plan")
    isolated_execution_profile = valid_execution_profile and evidence.execution_profile in {"isolated", "isolated-only"}
    blockers.extend(
        message
        for condition, message in (
            (bool(evidence.unaccepted_node_ids), "unaccepted nodes remain: " + ", ".join(evidence.unaccepted_node_ids)),
            (bool(evidence.undispatched_node_ids), "undispatched nodes remain: " + ", ".join(evidence.undispatched_node_ids)),
            (
                bool(evidence.completion_blocking_omission_ids),
                "completion-blocking routing dispositions remain: " + ", ".join(evidence.completion_blocking_omission_ids),
            ),
            (not evidence.routing_catalog_closed, "routing catalog is not exhaustively closed"),
            (bool(evidence.unresolved_handoff_ids), "late applicability handoffs remain unresolved: " + ", ".join(evidence.unresolved_handoff_ids)),
            (not evidence.routing_revalidated_after_changes, "routing was not revalidated after source-surface changes"),
            (not evidence.fingerprints_matched, "source-state fingerprints did not remain matched"),
            (isolated_execution_profile and bool(evidence.isolation_failures), "isolation failures occurred: " + ", ".join(evidence.isolation_failures)),
            (not evidence.final_report_synthesized, "final report was not synthesized"),
            (not evidence.findings_deduplicated, "final findings were not deduplicated"),
            (not bundle_verified, "repository review evidence bundle was not verified"),
        )
        if condition
    )
    return Assessment(not blockers, tuple(blockers))


def _migration_trial_blockers(trial: MigrationTrial) -> tuple[str, ...]:
    """Compare observed routing and findings with the migration expectations and check required recovery evidence."""
    expected_skills = set(trial.expected_applicable_skill_ids)
    observed_skills = set(trial.observed_applicable_skill_ids)
    expected_findings = set(trial.expected_canonical_finding_ids)
    observed_findings = set(trial.observed_canonical_finding_ids)
    blockers: list[str] = []
    missing_skills = sorted(expected_skills - observed_skills)
    if missing_skills:
        blockers.append(f"{trial.trial_id} missed applicable skills: {', '.join(missing_skills)}")
    if trial.unexpected_skill_ids:
        blockers.append(f"{trial.trial_id} has unexplained extra skills: {', '.join(trial.unexpected_skill_ids)}")
    if not isinstance(trial.runtime_artifact_id, str) or not trial.runtime_artifact_id.strip():
        blockers.append(f"{trial.trial_id} has no runtime trial artifact")
    elif trial.runtime_artifact_verified is not True or not isinstance(trial.runtime_artifact_verifier, str) or not trial.runtime_artifact_verifier.strip():
        blockers.append(f"{trial.trial_id} runtime trial artifact was not independently verified")
    if not _runtime_isinstance(trial.workers_created, int) or isinstance(trial.workers_created, bool):
        blockers.append(f"{trial.trial_id} has an invalid runtime worker count")
    elif trial.workers_created < 1:
        blockers.append(f"{trial.trial_id} created no runtime workers")
    missing_findings = sorted(expected_findings - observed_findings)
    if missing_findings:
        blockers.append(f"{trial.trial_id} missed canonical findings: {', '.join(missing_findings)}")
    for condition, label in (
        (trial.nodes_reconciled, "node lifecycle"),
        (trial.validation_complete, "validation"),
        (trial.synthesis_complete, "synthesis"),
        (trial.fingerprints_matched, "fingerprints"),
        (trial.report_complete, "report"),
        (trial.accepted, "accepted outcome"),
    ):
        if condition is not True:
            blockers.append(f"{trial.trial_id} failed {label}")
    return tuple(blockers)


def assess_migration_trials(trials: Sequence[MigrationTrial], *, required_consecutive: int = 3) -> Assessment:
    """Require verified forward parity before promoting isolated review."""
    if required_consecutive < 1:
        msg = "required consecutive migration trials must be positive"
        raise ValueError(msg)
    _validate_unique_ids((trial.trial_id for trial in trials), label="migration trial")
    required_modes = ("branch-read-only", "baseline-release", "review-and-fix")
    streaks = dict.fromkeys(required_modes, 0)
    active_failure_blockers: dict[str, tuple[str, ...]] = dict.fromkeys(required_modes, ())
    blockers: list[str] = []
    for trial in trials:
        trial_blockers = _migration_trial_blockers(trial)
        if trial.mode not in streaks:
            blockers.extend(trial_blockers)
            blockers.append(f"unknown migration trial mode: {trial.mode}")
            continue
        if trial_blockers:
            streaks[trial.mode] = 0
            active_failure_blockers[trial.mode] = trial_blockers
            continue
        streaks[trial.mode] += 1
        if streaks[trial.mode] >= required_consecutive:
            active_failure_blockers[trial.mode] = ()
    for mode, streak in streaks.items():
        if streak < required_consecutive:
            blockers.extend(active_failure_blockers[mode])
            blockers.append(f"{mode} has {streak} consecutive accepted trials; requires {required_consecutive}")
    if not any(
        not _migration_trial_blockers(trial)
        and trial.worker_creation_failure_forced is True
        and trial.recovery_completed is True
        and trial.grouped_fallback_completed is True
        for trial in trials
    ):
        blockers.append("no accepted forced worker-creation failure trial completed grouped fallback")
    if not any(not _migration_trial_blockers(trial) and trial.multi_epoch_completed is True for trial in trials):
        blockers.append("no accepted multi-epoch fresh-root continuation trial completed")
    return Assessment(not blockers, tuple(blockers))


def _context_paths(value: object, path: str = "$") -> tuple[str, ...]:
    """Return sensitive key paths without retaining or rendering their values."""
    matches: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}"
            if key_text.casefold().replace("-", "_") in _CONTEXT_KEYS:
                matches.append(child_path)
                continue
            matches.extend(_context_paths(item, child_path))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            matches.extend(_context_paths(item, f"{path}[{index}]"))
    return tuple(matches)


@dataclass(frozen=True, slots=True)
class WorkerSlots:
    """One authoritative aggregate observation shared by planning and scheduling."""

    concurrent_limit: int
    active_workers: int

    def __post_init__(self) -> None:
        """Reject invalid slot counts before computing free capacity."""
        if type(self.concurrent_limit) is not int or self.concurrent_limit < 1:
            msg = "concurrent-worker capacity is unknown or invalid"
            raise ValueError(msg)
        if type(self.active_workers) is not int or self.active_workers < 0:
            msg = "active-worker count is unknown or invalid"
            raise ValueError(msg)
        if self.active_workers > self.concurrent_limit:
            msg = "active-worker count exceeds the concurrent-worker limit"
            raise ValueError(msg)

    @property
    def free_slots(self) -> int:
        """Return the available slots at the time of this observation."""
        return self.concurrent_limit - self.active_workers

    @classmethod
    def from_document(cls, metadata: Mapping[str, Any]) -> WorkerSlots:
        """Read one identified observation without coercing strings or booleans."""
        source = metadata.get("source")
        if not isinstance(source, str) or not source.strip():
            msg = "capacity evidence source is unknown or invalid"
            raise ValueError(msg)
        return cls(metadata.get("concurrent_worker_limit", 0), metadata.get("active_workers", -1))


@dataclass(frozen=True, slots=True)
class _PlanningCapacity:
    """The usable slot observation and optional lifetime forecast."""

    slots: WorkerSlots
    remaining: int | None

    @classmethod
    def from_document(cls, metadata: object) -> _PlanningCapacity:
        """Read aggregate capacity, guarding task isolation before exposing diagnostics."""
        exposed_context = _context_paths(metadata)
        if exposed_context:
            msg = "isolation-failure: capacity evidence exposed task context at " + ", ".join(exposed_context)
            raise ValueError(msg)
        if not isinstance(metadata, Mapping) or any(not isinstance(key, str) for key in metadata):
            msg = "capacity evidence must be an object with string fields"
            raise ValueError(msg)
        unexpected = sorted(set(metadata) - _CAPACITY_FIELDS)
        if unexpected:
            msg = "capacity evidence contains unsupported fields: " + ", ".join(unexpected)
            raise ValueError(msg)
        missing = sorted(_REQUIRED_CAPACITY_FIELDS - set(metadata))
        if missing:
            msg = "capacity evidence is missing required fields: " + ", ".join(missing)
            raise ValueError(msg)
        slots = WorkerSlots.from_document(metadata)
        lifetime_fields = _OPTIONAL_CAPACITY_FIELDS.intersection(metadata)
        if not lifetime_fields:
            return cls(slots, None)
        if lifetime_fields != _OPTIONAL_CAPACITY_FIELDS:
            msg = "optional lifetime-capacity evidence is incomplete"
            raise ValueError(msg)
        remaining = metadata["fresh_worker_creations_remaining"]
        if type(remaining) is not int or remaining < 0:
            msg = "fresh total-worker creation capacity is invalid"
            raise ValueError(msg)
        if metadata["lifecycle_semantics"] not in ("bounded-total", "release-on-completion"):
            msg = "worker lifecycle semantics are invalid"
            raise ValueError(msg)
        return cls(slots, remaining)

    def assess(self, required_creations: int, required_peak: int) -> CapacityAssessment:
        """Check an already-bounded plan against this observation."""
        remaining = self.remaining
        free_slots = self.slots.free_slots
        blockers: list[str] = []
        if required_creations > 0 and remaining == 0:
            blockers.append("no fresh-worker creation capacity remains")
        elif remaining is not None and remaining < required_creations:
            blockers.append(f"known fresh-worker capacity is smaller than the bounded plan: requires {required_creations}, has {remaining}")
        if free_slots < required_peak:
            blockers.append(f"insufficient concurrent-worker capacity: requires {required_peak}, has {free_slots}")
        guaranteed = None if remaining is None else remaining >= required_creations
        return CapacityAssessment(not blockers, tuple(blockers), remaining, required_creations, free_slots, required_peak, guaranteed)


def _blocked_capacity(reason: str, *, required_fresh_worker_creations: int, required_peak_workers: int) -> CapacityAssessment:
    """Create one capacity blocker without leaking rejected metadata values."""
    return CapacityAssessment(
        feasible=False,
        blockers=(reason,),
        fresh_worker_creations_remaining=None,
        required_fresh_worker_creations=required_fresh_worker_creations,
        free_concurrent_slots=None,
        required_peak_workers=required_peak_workers,
        full_plan_creation_capacity_guaranteed=None,
    )


def assess_worker_capacity(metadata: Mapping[str, Any], *, required_fresh_worker_creations: int, required_peak_workers: int = 1) -> CapacityAssessment:
    """Require known lifetime capacity to cover the already-bounded plan."""
    if (
        type(required_fresh_worker_creations) is not int
        or required_fresh_worker_creations < 0
        or type(required_peak_workers) is not int
        or required_peak_workers < 1
    ):
        msg = "worker requirements must be nonnegative with a positive peak"
        raise ValueError(msg)

    try:
        capacity = _PlanningCapacity.from_document(metadata)
    except ValueError as error:
        return _blocked_capacity(str(error), required_fresh_worker_creations=required_fresh_worker_creations, required_peak_workers=required_peak_workers)
    return capacity.assess(required_fresh_worker_creations, required_peak_workers)


def _malformed_execution_profile_assessment(
    *, isolated_requested: object, isolated_only: object, fresh_workers_supported: object, budget: WorkerBudget
) -> ExecutionProfileAssessment | None:
    """Return the fail-closed profile for malformed boundary values."""
    input_blockers = [
        f"{field} must be a boolean"
        for field, value in (("isolated_requested", isolated_requested), ("isolated_only", isolated_only), ("fresh_workers_supported", fresh_workers_supported))
        if not isinstance(value, bool)
    ]
    input_blockers.extend(
        f"{field} must be a non-boolean integer"
        for field, value in (("worker budget total", budget.total), ("worker budget recovery/finalization reserve", budget.recovery_finalization_reserve))
        if not _runtime_isinstance(value, int) or isinstance(value, bool)
    )
    if not input_blockers:
        return None

    strict_isolated_only = isolated_only is True or not isinstance(isolated_only, bool)
    return ExecutionProfileAssessment(
        feasible=not strict_isolated_only,
        blockers=tuple(input_blockers),
        profile="blocked" if strict_isolated_only else "grouped",
        reason=(
            "malformed isolated-only execution inputs cannot be used safely"
            if strict_isolated_only
            else "malformed isolation preference inputs require grouped delivery"
        ),
        isolated_requested=isolated_requested is True or strict_isolated_only,
        isolated_only=strict_isolated_only,
        configured_worker_budget=(budget.total if _runtime_isinstance(budget.total, int) and not isinstance(budget.total, bool) else None),
    )


def select_execution_profile(  # noqa: C901, PLR0912
    *,
    isolated_requested: bool = False,
    isolated_only: bool = False,
    fresh_workers_supported: bool = False,
    capacity_metadata: Mapping[str, Any] | None = None,
    budget: WorkerBudget | None = None,
) -> ExecutionProfileAssessment:
    """Choose useful grouped delivery unless strict isolation is both requested and feasible."""
    selected_budget = budget if budget is not None else WorkerBudget()
    malformed = _malformed_execution_profile_assessment(
        isolated_requested=isolated_requested, isolated_only=isolated_only, fresh_workers_supported=fresh_workers_supported, budget=selected_budget
    )
    if malformed is not None:
        return malformed

    if isolated_only:
        isolated_requested = True

    if not isolated_requested:
        return ExecutionProfileAssessment(
            feasible=True,
            blockers=(),
            profile="grouped",
            reason="adaptive grouped delivery is the default profile",
            isolated_requested=False,
            isolated_only=False,
            configured_worker_budget=selected_budget.total,
        )

    blockers: list[str] = []
    effective_budget: int | None = None
    if not fresh_workers_supported:
        blockers.append("fresh no-inherited-turn workers are unavailable")
    if selected_budget.total <= selected_budget.recovery_finalization_reserve or selected_budget.recovery_finalization_reserve < 1:
        blockers.append("configured fresh-worker budget must exceed a positive recovery/finalization reserve")
    if capacity_metadata is None:
        blockers.append("safe aggregate worker-capacity metadata is unavailable")
    else:
        try:
            capacity = _PlanningCapacity.from_document(capacity_metadata)
        except ValueError as error:
            blockers.append(str(error))
        else:
            if capacity.remaining is None:
                blockers.append("authoritative lifetime fresh-worker capacity is unavailable")
            else:
                effective_budget = min(selected_budget.total, capacity.remaining)
                blockers.extend(capacity.assess(max(1, effective_budget), 1).blockers)
                if effective_budget <= selected_budget.recovery_finalization_reserve:
                    blockers.append("effective fresh-worker budget must exceed the recovery/finalization reserve")

    if not blockers:
        return ExecutionProfileAssessment(
            feasible=True,
            blockers=(),
            profile="isolated",
            reason="explicit isolation request passed the worker-capability gate",
            isolated_requested=True,
            isolated_only=isolated_only,
            configured_worker_budget=selected_budget.total,
            effective_worker_budget=effective_budget,
        )

    if isolated_only:
        return ExecutionProfileAssessment(
            feasible=False,
            blockers=tuple(blockers),
            profile="blocked",
            reason="isolated-only execution cannot start safely",
            isolated_requested=True,
            isolated_only=True,
            configured_worker_budget=selected_budget.total,
            effective_worker_budget=effective_budget,
        )

    return ExecutionProfileAssessment(
        feasible=True,
        blockers=tuple(blockers),
        profile="grouped",
        reason="isolated execution was requested but unavailable; using grouped delivery",
        isolated_requested=True,
        isolated_only=False,
        configured_worker_budget=selected_budget.total,
        effective_worker_budget=effective_budget,
    )


def _ordered_timing_nodes(nodes: Sequence[PlanNode]) -> tuple[PlanNode, ...]:
    """Require unique nodes and closed, acyclic dependencies before estimating time."""
    by_id = {node.node_id: node for node in nodes}
    if len(by_id) != len(nodes):
        msg = "node IDs must be unique"
        raise ValueError(msg)
    for node in nodes:
        missing = sorted(set(node.predecessors) - set(by_id))
        if missing:
            msg = f"node {node.node_id} has missing predecessors: {', '.join(missing)}"
            raise ValueError(msg)
    try:
        return tuple(by_id[key] for key in TopologicalSorter({key: node.predecessors for key, node in by_id.items()}).static_order())
    except CycleError as error:
        msg = f"dependency cycle includes {error.args[1][0]}"
        raise ValueError(msg) from error


def critical_path_seconds(nodes: Sequence[PlanNode], *, sequential: bool) -> int:
    """Return the bounded schedule length, rejecting dependency cycles."""
    ordered = _ordered_timing_nodes(nodes)
    if sequential:
        return sum(node.elapsed_seconds for node in ordered)
    complete: dict[str, int] = {}
    for node in ordered:
        complete[node.node_id] = node.elapsed_seconds + max((complete[key] for key in node.predecessors), default=0)
    return max(complete.values(), default=0)


def assess_time_budget(nodes: Sequence[PlanNode], budget: TimeBudget) -> BudgetAssessment:
    """Report worst-case deadline risk while allowing incremental dispatch."""
    values = (budget.coordinator_reserve_seconds, budget.validation_reserve_seconds, budget.fix_revalidation_reserve_seconds)
    critical_path = critical_path_seconds(nodes, sequential=budget.sequential)
    reserves = sum(values)
    required = critical_path + reserves
    if budget.overall_seconds is None:
        dispatch_window = None
        completion_guaranteed = None
        blockers: tuple[str, ...] = ()
        policy = "per-node-caps-only"
    else:
        dispatch_window = max(0, budget.overall_seconds - reserves)
        completion_guaranteed = required <= budget.overall_seconds
        blockers = ("global deadline leaves no time for worker dispatch after required reserves",) if nodes and dispatch_window == 0 else ()
        policy = "run-until-deadline-account-for-unrun"
    return BudgetAssessment(
        not blockers,
        blockers,
        critical_path,
        budget.coordinator_reserve_seconds,
        budget.validation_reserve_seconds,
        budget.fix_revalidation_reserve_seconds,
        required,
        budget.overall_seconds,
        dispatch_window,
        completion_guaranteed,
        policy,
    )


def bounded_node_dispatch_seconds(*, node_cap_seconds: int, elapsed_seconds: int, budget: TimeBudget) -> int:
    """Return the node timeout allowed by the remaining hard deadline."""
    if any(type(value) is not int or value < 0 for value in (node_cap_seconds, elapsed_seconds)):
        msg = "node cap and elapsed time must be nonnegative integer seconds"
        raise ValueError(msg)
    if budget.overall_seconds is None:
        return node_cap_seconds
    reserves = budget.coordinator_reserve_seconds + budget.validation_reserve_seconds + budget.fix_revalidation_reserve_seconds
    remaining = max(0, budget.overall_seconds - elapsed_seconds - reserves)
    return min(node_cap_seconds, remaining)


def python_packaging_signals(pyproject_text: str) -> tuple[str, ...]:
    """Detect only the packaging signals needed by the graph-side routing guard."""
    document = tomllib.loads(pyproject_text)
    project = document.get("project", {})
    tool = document.get("tool", {})
    setuptools = tool.get("setuptools", {})
    uv = tool.get("uv", {})
    signals: list[str] = []
    if document.get("build-system"):
        signals.append("build-system")
    if project.get("scripts"):
        signals.append("project.scripts")
    if project.get("gui-scripts"):
        signals.append("project.gui-scripts")
    if project.get("entry-points"):
        signals.append("project.entry-points")
    if setuptools.get("package-dir"):
        signals.append("tool.setuptools.package-dir")
    if setuptools.get("py-modules"):
        signals.append("tool.setuptools.py-modules")
    if setuptools.get("packages"):
        signals.append("tool.setuptools.packages")
    if uv.get("package") is True:
        signals.append("tool.uv.package")
    return tuple(signals)


def guard_packaged_python_routing(selected_skills: Iterable[str], pyproject_text: str) -> RoutingGuard:
    """Require build-portability without duplicating the Python routing matrix."""
    selected = list(dict.fromkeys(selected_skills))
    signals = python_packaging_signals(pyproject_text)
    required = bool(signals) and "python-build-portability" not in selected
    if required:
        selected.append("python-build-portability")
    return RoutingGuard(tuple(selected), signals, required)


def reconcile_execution(ledger: ExecutionLedger) -> Assessment:
    """Reconcile node, executor, skill, and validator lifecycle sets."""
    selected = set(ledger.selected_nodes)
    accepted = set(ledger.accepted_nodes)
    blocked_after = set(ledger.blocked_after_execution)
    blocked_before = set(ledger.blocked_before_execution)
    invalidated = set(ledger.invalidated_nodes)
    attempts = set(ledger.worker_attempts)
    created = set(ledger.workers_created)
    creation_failures = set(ledger.worker_creation_failures)
    coordinator_executions = set(ledger.coordinator_executions)
    executors = created | coordinator_executions
    executed_skills = set(ledger.skills_executed)
    validator_plan = set(ledger.planned_validators)
    validator_runs = set(ledger.executed_validators)
    validator_skips = set(ledger.validators_not_run)
    outcomes = accepted | blocked_after | blocked_before | invalidated
    outcome_sets = (accepted, blocked_after, blocked_before, invalidated)
    checks = (
        (selected != outcomes, "selected nodes do not reconcile with accepted, blocked, and invalidated lifecycle outcomes"),
        (any(left & right for index, left in enumerate(outcome_sets) for right in outcome_sets[index + 1 :]), "node lifecycle outcome sets overlap"),
        (bool(attempts != created | creation_failures or created & creation_failures), "worker creation attempts do not reconcile"),
        (not created <= attempts, "created-worker records lack a worker attempt"),
        (not coordinator_executions <= selected, "coordinator execution records are not selected graph nodes"),
        (not executed_skills <= executors, "executed-skill records lack a worker or coordinator execution"),
        (not (accepted | blocked_after | invalidated) <= executors, "executed node outcomes lack a worker or coordinator execution"),
        (
            not (accepted | invalidated) <= executed_skills or not executed_skills <= accepted | blocked_after | invalidated,
            "accepted, invalidated, and executed-skill records do not reconcile",
        ),
        (bool(blocked_before & executors), "pre-execution blocked nodes incorrectly claim an executor"),
        (bool(validator_plan != validator_runs | validator_skips or validator_runs & validator_skips), "planned validators do not reconcile"),
        (not validator_plan <= selected, "planned validators are not selected graph nodes"),
        (not validator_runs <= accepted | invalidated, "executed validators lack an accepted or invalidated node result"),
    )
    blockers = [message for failed, message in checks if failed]
    return Assessment(not blockers, tuple(blockers))


def _tuple_field(item: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """Read a JSON string array in order and use an empty tuple for an absent field."""
    value = item.get(name, [])
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        msg = f"{name} must be a list of strings"
        raise ValueError(msg)
    return tuple(entry for entry in value if isinstance(entry, str))


def _bounded_text_field(item: Mapping[str, Any], name: str) -> str:
    """Require nonblank text within the native identifier length limit."""
    value = item.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NATIVE_IDENTIFIER_LENGTH:
        msg = f"{name} must be a bounded non-empty string"
        raise ValueError(msg)
    return value


def _optional_bounded_text_field(item: Mapping[str, Any], name: str) -> str | None:
    """Return None for an absent or null field and validate the length of supplied text."""
    return None if item.get(name) is None else _bounded_text_field(item, name)


def _source_state_field(item: Mapping[str, Any]) -> tuple[str, str, str]:
    """Read the scope, worktree, and repository fingerprints in their declared order."""
    value = item.get("source_state")
    if not isinstance(value, list) or len(value) != 3:
        msg = "source_state must be exactly three bounded non-empty strings"
        raise ValueError(msg)
    scope, worktree, repository = value
    if not isinstance(scope, str) or not isinstance(worktree, str) or not isinstance(repository, str):
        msg = "source_state must be exactly three bounded non-empty strings"
        raise ValueError(msg)  # noqa: TRY004 - JSON schema violations use one public ValueError contract.
    if any(not entry.strip() or len(entry) > MAX_NATIVE_IDENTIFIER_LENGTH for entry in (scope, worktree, repository)):
        msg = "source_state must be exactly three bounded non-empty strings"
        raise ValueError(msg)
    return scope, worktree, repository


def _git_ignore_provenance(output: bytes, *, probe: str, path: str) -> tuple[str, str]:
    """Parse one unquoted NUL record and reject explicit unignore matches."""
    fields = output.split(b"\0")
    if (
        len(fields) != 5
        or fields[-1] != b""
        or not fields[0]
        or not fields[1].isdigit()
        or int(fields[1]) < 1
        or not fields[2]
        or fields[3] != os.fsencode(probe)
    ):
        msg = f"could not parse Git ignore provenance for artifact: {path}"
        raise ValueError(msg)
    source, line, pattern, _reported_path, _terminator = map(os.fsdecode, fields)
    if pattern.startswith("!"):
        msg = f"artifact declared ignored is not ignored by repository policy: {path}"
        raise ValueError(msg)
    return source, f"{source}:{line}:{pattern}"


def _verified_artifact_status(  # noqa: C901, PLR0912, PLR0915
    path: str, repository_status: str, repository_root: Path | None, isolation_root: str | None = None
) -> ArtifactStatusSource:
    """Verify artifact isolation against repository-owned Git policy."""
    if not path.strip() or "\n" in path:
        msg = "allowed artifact path must be one non-empty line"
        raise ValueError(msg)
    candidate = Path(path)
    if repository_status == "outside-repository":
        if not candidate.is_absolute():
            msg = f"outside-repository artifact path must be absolute: {path}"
            raise ValueError(msg)
        resolved = candidate.resolve(strict=False)
        if repository_root is not None and resolved.is_relative_to(repository_root):
            msg = f"artifact declared outside-repository is inside the captured repository: {path}"
            raise ValueError(msg)
        if isolation_root is None:
            msg = f"outside-repository artifact requires a dispatched isolation root: {path}"
            raise ValueError(msg)
        root = Path(isolation_root)
        if not root.is_absolute():
            msg = f"dispatched isolation root must be absolute: {isolation_root}"
            raise ValueError(msg)
        resolved_root = root.resolve(strict=False)
        resolved_repository_root = repository_root.resolve(strict=False) if repository_root is not None else None
        if resolved_repository_root is not None and (
            resolved_root.is_relative_to(resolved_repository_root) or resolved_repository_root.is_relative_to(resolved_root)
        ):
            msg = f"dispatched isolation root overlaps the captured repository: {isolation_root}"
            raise ValueError(msg)
        if not resolved.is_relative_to(resolved_root):
            msg = f"outside-repository artifact is not under the dispatched isolation root: {path}"
            raise ValueError(msg)
        return "isolated-output-directory", None
    if repository_status != "ignored":
        msg = f"unsupported artifact repository_status {repository_status}"
        raise ValueError(msg)
    if repository_root is None:
        msg = f"ignored artifact status requires a trusted repository_root: {path}"
        raise ValueError(msg)
    resolved = (candidate if candidate.is_absolute() else repository_root / candidate).resolve(strict=False)
    if not resolved.is_relative_to(repository_root):
        msg = f"ignored artifact path is outside the captured repository: {path}"
        raise ValueError(msg)
    relative = resolved.relative_to(repository_root).as_posix()
    git = shutil.which("git")
    if git is None:
        msg = "artifact status verification requires Git"
        raise ValueError(msg)
    rule: tuple[str, str] | None = None
    for probe in (relative, relative.rstrip("/") + "/.review-graph-generated-descendant"):
        current = run_command_bytes(
            git,
            ("-c", f"core.excludesFile={os.devnull}", "-C", str(repository_root), "check-ignore", "--no-index", "-v", "-z", "--stdin"),
            input=os.fsencode(probe) + b"\0",
            check=False,
            timeout=30,
        )
        if current.returncode not in {0, 1}:
            current.check_returncode()
        if current.returncode == 0 and current.stdout:
            rule = _git_ignore_provenance(current.stdout, probe=probe, path=path)
            break
    if rule is None:
        msg = f"artifact declared ignored is not ignored by repository policy: {path}"
        raise ValueError(msg)
    source, provenance = rule
    source_path = (repository_root / source).resolve(strict=False) if not Path(source).is_absolute() else Path(source).resolve(strict=False)
    repository_exclude = (repository_root / ".git" / "info" / "exclude").resolve(strict=False)
    if source_path == repository_exclude:
        msg = f"ignored artifact relies on repository-local exclude rather than a tracked rule: {path}"
        raise ValueError(msg)
    if not source_path.is_relative_to(repository_root) or source_path.name != ".gitignore":
        msg = f"ignored artifact relies on a user-global exclude rather than a repository rule: {path}"
        raise ValueError(msg)
    source_relative = source_path.relative_to(repository_root).as_posix()
    tracked = run_command_bytes(
        git, ("--literal-pathspecs", "-C", str(repository_root), "ls-files", "--error-unmatch", "--", source_relative), check=False, timeout=30
    )
    if tracked.returncode not in {0, 1}:
        tracked.check_returncode()
    if tracked.returncode != 0:
        msg = f"ignored artifact relies on an untracked repository rule: {path}"
        raise ValueError(msg)
    return "repository-rule", provenance


def _bind_log_targets(artifacts: list[ValidationArtifact], isolation_root: str | None) -> tuple[ValidationArtifact, ...]:
    """Preserve an isolated log link and the bytes at its granted destination separately."""
    if isolation_root is None:
        return tuple(artifacts)
    root = Path(isolation_root).resolve()
    declared = {item.path for item in artifacts}
    targets = {}
    for item in artifacts:
        if item.kind != "log" or item.repository_status != "outside-repository" or not Path(item.path).is_symlink():
            continue
        target = Path(item.path).resolve()
        if target.is_relative_to(root) and str(target) not in declared:
            targets[target] = ValidationArtifact(str(target), "log", item.repository_status, item.status_source)
    return (*artifacts, *targets.values())


def _allowed_artifacts_field(item: Mapping[str, Any], repository_root: Path | None, isolation_root: str | None) -> tuple[ValidationArtifact, ...]:
    """Parse artifact declarations, checking path ownership and paired digest and digest-mode fields."""
    value = item.get("allowed_artifacts", [])
    required_keys = {"kind", "path", "repository_status"}
    optional_keys = {"artifact_digest", "artifact_digest_mode", "artifact_id"}
    if not isinstance(value, list) or any(
        not isinstance(entry, Mapping) or not required_keys.issubset(entry) or not set(entry).issubset(required_keys | optional_keys) for entry in value
    ):
        msg = "allowed_artifacts must be a list of path/kind/repository_status objects with optional artifact identity"
        raise ValueError(msg)
    result: list[ValidationArtifact] = []
    for entry in value:
        path, kind, repository_status = entry["path"], entry["kind"], entry["repository_status"]
        if not all(isinstance(field, str) for field in (path, kind, repository_status)):
            msg = "allowed_artifacts path, kind, and repository_status must be strings"
            raise ValueError(msg)
        artifact_id = entry.get("artifact_id")
        artifact_digest = entry.get("artifact_digest")
        artifact_digest_mode = entry.get("artifact_digest_mode", "content-sha256-v1" if artifact_digest is not None else None)
        if (
            (artifact_id is not None and not isinstance(artifact_id, str))
            or (artifact_digest is not None and not isinstance(artifact_digest, str))
            or (artifact_digest_mode is not None and not isinstance(artifact_digest_mode, str))
            or ((artifact_digest is None) != (artifact_digest_mode is None))
        ):
            msg = "allowed_artifacts artifact identity requires paired string digest and digest mode values"
            raise ValueError(msg)
        status_source, status_rule = _verified_artifact_status(path, repository_status, repository_root, isolation_root)
        # Bind relative declarations before comparing late requests or hashing dispatch identities.
        if repository_root is not None and not Path(path).is_absolute():
            path = str(repository_root / normalize_repository_path(path, label="allowed_artifacts"))
        result.append(
            ValidationArtifact(
                path=path,
                kind=kind,
                repository_status=repository_status,
                artifact_id=artifact_id,
                artifact_digest=artifact_digest,
                artifact_digest_mode=artifact_digest_mode,
                status_source=status_source,
                status_rule=status_rule,
            )
        )
    return _bind_log_targets(result, isolation_root)


def _boolean_field(item: Mapping[str, Any], name: str, *, default: bool, label: str | None = None) -> bool:
    """Apply the default only when the field is absent and require a boolean when supplied."""
    if name not in item:
        return default
    value = item[name]
    if not isinstance(value, bool):
        msg = f"{label or name} must be a boolean"
        raise ValueError(msg)  # noqa: TRY004 - JSON schema violations use one public ValueError contract.
    return value


def _normalized_repository_paths(values: Sequence[str], *, label: str) -> tuple[str, ...]:
    """Normalize paths in input order and reject duplicates after normalization."""
    normalized = tuple(normalize_repository_path(value, label=label) for value in values)
    if len(normalized) != len(set(normalized)):
        msg = f"{label} must not contain duplicate normalized paths"
        raise ValueError(msg)
    return normalized


def _normalized_line_bounds(pairs: Iterable[tuple[object, object]]) -> tuple[tuple[str, int], ...]:
    """Normalize and order captured line bounds, rejecting collisions before building the lookup."""
    normalized: dict[str, int] = {}
    for raw_path, raw_bound in pairs:
        if not isinstance(raw_path, str):
            msg = "captured_path_line_bounds keys must be repository-relative path strings"
            raise ValueError(msg)  # noqa: TRY004 - JSON schema violations use one public ValueError contract.
        path = normalize_repository_path(raw_path, label="captured_path_line_bounds")
        if path in normalized:
            msg = "captured_path_line_bounds must not contain duplicate normalized paths"
            raise ValueError(msg)
        if not isinstance(raw_bound, int) or isinstance(raw_bound, bool) or raw_bound < 0:
            msg = f"captured_path_line_bounds value for {path} must be a nonnegative integer"
            raise ValueError(msg)
        normalized[path] = raw_bound
    return tuple(sorted(normalized.items()))


def _captured_path_line_bounds_from_document(document: Mapping[str, Any], captured_paths: Sequence[str] | None) -> tuple[tuple[str, int], ...]:
    """Parse declared maximum addressable lines before independent verification."""
    raw_bounds = document.get("captured_path_line_bounds")
    if raw_bounds is None:
        return ()
    if captured_paths is None or not isinstance(raw_bounds, Mapping):
        msg = "captured_path_line_bounds requires captured_paths and a JSON object"
        raise ValueError(msg)
    bounds = _normalized_line_bounds(raw_bounds.items())
    captured = set(captured_paths)
    outside = [path for path, _ in bounds if path not in captured]
    if outside:
        msg = "captured_path_line_bounds contains paths outside captured_paths: " + ", ".join(outside)
        raise ValueError(msg)
    return bounds


def _capture_pathspecs_from_document(document: Mapping[str, Any]) -> tuple[str, ...]:
    """Normalize requested capture paths while preserving the repository-wide dot selector."""
    raw_pathspecs = _tuple_field(document, "requested_paths")
    normalized = tuple("." if path == "." else normalize_repository_path(path, label="requested_paths") for path in raw_pathspecs)
    if len(normalized) != len(set(normalized)):
        msg = "requested_paths must not contain duplicate normalized paths"
        raise ValueError(msg)
    return normalized


def _verify_repair_metadata_recapture(transition: MetadataTransition, expected_manifest: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Bind the intermediate repair to a real, independently recaptured staging state."""
    transition.verify()
    before = asdict(transition.before)
    before["captured_scope_paths"] = list(before["captured_scope_paths"])
    before["requested_paths"] = list(before["requested_paths"])
    if any(before.get(field) != expected for field, expected in expected_manifest.items()):
        msg = "repair planning metadata transition does not start at the supplied repair capture"
        raise ValueError(msg)
    if source_snapshot(manifest) != transition.after:
        msg = "post-repair metadata capture does not match independent recapture"
        raise ValueError(msg)


def _verified_captured_source(
    document: Mapping[str, Any],
    captured_paths: Sequence[str],
    repository_root: Path | None,
    declared_bounds: Sequence[tuple[str, int]],
    observed_metadata_transition: MetadataTransition | None = None,
) -> dict[str, Any]:
    """Recapture source state and verify the declared line bounds and fenced Python examples."""
    if repository_root is None:
        msg = "independent-review line bounds require a trusted repository_root"
        raise ValueError(msg)
    git = shutil.which("git")
    if git is None:
        msg = "independent-review line-bound verification requires Git"
        raise ValueError(msg)
    capture_mode = document.get("capture_mode")
    if capture_mode not in {"branch", "staged", "worktree", "baseline"}:
        msg = "independent-review line-bound verification requires an exact capture_mode"
        raise ValueError(msg)
    base_ref = document.get("base_ref")
    if base_ref is not None and not isinstance(base_ref, str):
        msg = "base_ref must be a string or null"
        raise ValueError(msg)
    requested_paths = _capture_pathspecs_from_document(document)
    try:
        manifest = _scope_data(git, repository_root, capture_mode, base_ref, requested_paths)
    except (RuntimeError, subprocess.SubprocessError) as error:
        msg = f"could not independently verify captured source line bounds: {format_exception_diagnostics(error)}"
        raise ValueError(msg) from error
    expected_manifest = {
        "base_ref": base_ref,
        **({"branch": document.get("branch")} if capture_mode == "baseline" and base_ref is not None else {}),
        "capture_mode": capture_mode,
        "captured_scope_paths": list(captured_paths),
        "captured_worktree_fingerprint": document.get("captured_worktree_fingerprint"),
        "head": document.get("head"),
        "merge_base": document.get("merge_base"),
        "repository_root": str(repository_root),
        "repository_state_fingerprint": document.get("repository_state_fingerprint"),
        "requested_paths": list(requested_paths),
        "scope_fingerprint": document.get("scope_fingerprint"),
    }
    if observed_metadata_transition is not None:
        _verify_repair_metadata_recapture(observed_metadata_transition, expected_manifest, manifest)
        # The verified transition binds identical bytes, line bounds and boundaries.
        # Keep the actual pre-staging identity in this intermediate repair plan.
        expected_manifest["repository_state_fingerprint"] = observed_metadata_transition.after.repository_state_fingerprint
    # Capture omits the field when there are no examples. The bootstrap document may use [].
    expected_manifest["captured_python_example_paths"] = list(_tuple_field(document, "captured_python_example_paths")) or None
    mismatches = tuple(field for field, expected in expected_manifest.items() if manifest.get(field) != expected)
    if mismatches:
        msg = "captured source manifest does not match independent recapture: " + ", ".join(mismatches)
        raise ValueError(msg)
    raw_derived = manifest.get("captured_path_line_bounds")
    if not isinstance(raw_derived, Mapping):
        msg = "trusted capture did not produce typed captured_path_line_bounds"
        raise ValueError(msg)  # noqa: TRY004 - capture schema violations use the public ValueError contract.
    if tuple(declared_bounds) != _normalized_line_bounds(raw_derived.items()):
        msg = "captured_path_line_bounds do not match independently recaptured source bytes"
        raise ValueError(msg)
    return manifest


def _independent_change_surface(decision: RoutingDecision, command: str, capture: Mapping[str, Any], repository_root: Path | None) -> RoutingDecision:
    """Limit the independent review to the complete delivery or repair within a baseline."""
    if capture["capture_mode"] != "baseline":
        return decision
    base = capture.get("merge_base")
    if base and not matches_branch_sides(command, base, capture["requested_paths"]):
        msg = "independent delivery comparison differs from the captured merge base and paths"
        raise ValueError(msg)
    if not base and not covers_captured_worktree(command, capture):
        return decision
    git = shutil.which("git")
    if git is None or repository_root is None:
        msg = "independent review coverage requires Git and a trusted repository_root"
        raise ValueError(msg)
    paths = captured_head_changes(git, repository_root, capture)
    if base:
        paths = tuple(sorted(set(paths).union(capture["delivery_change_paths"])))
    if not paths:
        msg = "independent review comparison contains no changed or untracked paths"
        raise ValueError(msg)
    if missing := sorted(set(paths) - set(decision.review_surface)):
        msg = "independent review coverage omits changed or untracked paths: " + ", ".join(missing)
        raise ValueError(msg)
    return replace(decision, review_surface=paths)


def _constrain_routing_surfaces(
    catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision], *, captured_paths: Sequence[str]
) -> tuple[tuple[RoutingDecision, ...], tuple[str, ...]]:
    """Normalize decision paths and report selected or reused worker surfaces outside the capture."""
    catalog_by_id = {entry.catalog_id: entry for entry in catalog}
    captured = set(captured_paths)
    normalized: list[RoutingDecision] = []
    blockers: list[str] = []
    for decision in decisions:
        entry = catalog_by_id.get(decision.catalog_id)
        review_surface = _normalized_repository_paths(decision.review_surface, label=f"{decision.catalog_id} review_surface")
        if entry is not None and entry.target_kind in {"leaf", "independent"} and decision.disposition in {"selected", "exact-evidence-reused"}:
            outside = tuple(sorted(set(review_surface) - captured))
            if outside:
                blockers.append(f"{decision.catalog_id} review_surface is outside captured_paths: {', '.join(outside)}")
        normalized.append(replace(decision, review_surface=review_surface))
    return tuple(normalized), tuple(blockers)


def _apply_review_scope(
    decisions: tuple[RoutingDecision, ...], exclusions: tuple[dict[str, str], ...], *, captured_paths: Sequence[str]
) -> tuple[RoutingDecision, ...]:
    """Reconcile explicit policy exclusions before assigning substantive reads."""
    by_id = {decision.catalog_id: decision for decision in decisions}
    captured = frozenset(captured_paths)
    excluded_by_id: dict[str, set[str]] = {catalog_id: set() for catalog_id in by_id}
    for item in exclusions:
        decision = by_id.get(item["catalog_id"])
        if decision is None or decision.disposition not in {"selected", "exact-evidence-reused"} or item["path"] not in captured:
            msg = "scope exclusions must name captured paths and selected or reused specialists"
            raise ValueError(msg)
        if item["policy_source"] not in {decision.skill_path, *decision.instruction_paths}:
            msg = "scope exclusion policy_source must be the selected skill or an applicable instruction"
            raise ValueError(msg)
        excluded_by_id[item["catalog_id"]].add(item["path"])
    return tuple(
        replace(decision, review_surface=tuple(path for path in decision.review_surface if path not in excluded_by_id[decision.catalog_id]))
        for decision in decisions
    )


def _baseline_skill_coverage(
    catalog: tuple[RoutingCatalogEntry, ...], decisions: tuple[RoutingDecision, ...], paths: Sequence[str], exclusions: tuple[dict[str, str], ...]
) -> tuple[str, ...]:
    """Check explicit whole-repo skill contracts independently of union ownership."""
    surfaces = {item.catalog_id: item.review_surface for item in decisions if item.disposition in {"selected", "exact-evidence-reused"}}
    blockers: list[str] = []
    for entry in catalog:
        if not entry.requires_whole_repository_coverage or entry.catalog_id not in surfaces:
            continue
        # Classifier guards and projection exclusions are hints. Only bound policy can excuse a required path.
        required = {path for path in paths if any(_catalog_path_matches(path, pattern) for pattern in entry.path_patterns)}
        missing = sorted(required.difference(surfaces[entry.catalog_id], excluded_paths(exclusions, (entry.catalog_id,))))
        if missing:
            blockers.append(f"{entry.catalog_id} whole-repository coverage omits required paths: " + ", ".join(missing))
    return tuple(blockers)


def _resolved_reference_tuple(item: Mapping[str, Any], name: str, skill_roots: Sequence[Path]) -> tuple[str, ...]:
    """Resolve the declared static references against the approved skill roots in input order."""
    return tuple(str(_resolve_skill_root_path(path, skill_roots)) for path in _tuple_field(item, name))


def _validated_repository_root(repository_root: Path | None) -> Path | None:
    """Resolve an explicitly supplied absolute checkout directory, preserving None for an unbound plan."""
    if repository_root is None:
        return None
    if not repository_root.is_absolute():
        msg = "repository_root must be an absolute path"
        raise ValueError(msg)
    resolved = repository_root.resolve()
    if not resolved.is_dir():
        msg = f"repository_root is missing or not a directory: {repository_root}"
        raise ValueError(msg)
    return resolved


def _resolve_repository_instruction_path(raw_path: str, repository_root: Path | None, skill_roots: Sequence[Path]) -> Path:
    """Return the bound installed instruction or resolve a file within the repository or approved skill roots."""
    roots = tuple(root.resolve() for root in skill_roots)
    if (binding := frozen_user_instruction()) and raw_path in {binding["path"], binding["resolved_path"]}:
        return Path(binding["path"])
    if raw_path.startswith("$SKILLS_ROOT/"):
        return _resolve_skill_root_path(raw_path, roots)
    if not raw_path.strip() or "\\" in raw_path or ".." in PurePosixPath(raw_path).parts:
        msg = f"repository instruction path must not be empty or traverse directories: {raw_path}"
        raise ValueError(msg)
    if raw_path.startswith("$REPOSITORY_ROOT/"):
        if repository_root is None:
            msg = "repository instruction paths require repository_root"
            raise ValueError(msg)
        candidate = repository_root / raw_path.removeprefix("$REPOSITORY_ROOT/")
    else:
        path = Path(raw_path)
        if path.is_absolute():
            candidate = path
        elif repository_root is not None:
            candidate = repository_root / path
        else:
            return _resolve_skill_root_path(raw_path, roots)
    resolved = candidate.resolve()
    approved_roots = (*roots, repository_root) if repository_root is not None else roots
    if not resolved.is_file() or not _path_is_within(resolved, approved_roots):
        msg = f"repository instruction path is missing or outside repository and approved roots: {raw_path}"
        raise ValueError(msg)
    return resolved


def _resolved_instruction_tuple(item: Mapping[str, Any], name: str, repository_root: Path | None, skill_roots: Sequence[Path]) -> tuple[str, ...]:
    """Resolve declared instructions in order, preserving the installed name of the frozen user instruction."""
    return tuple(str(_resolve_repository_instruction_path(path, repository_root, skill_roots)) for path in _tuple_field(item, name))


def _routing_decisions_from_document(document: Mapping[str, Any], repository_root: Path | None, skill_roots: Sequence[Path]) -> tuple[RoutingDecision, ...]:
    """Parse explicit routing decisions and bind their skill, instruction, and reference paths."""
    return tuple(
        RoutingDecision(
            catalog_id=_text_field(item, "catalog_id"),
            requirement_id=_text_field(item, "requirement_id" if "requirement_id" in item else "catalog_id"),
            router_id=_text_field(item, "router_id"),
            rule_id=_text_field(item, "rule_id"),
            skill_id=_text_field(item, "skill_id"),
            skill_path=str(_resolve_checked_skill_path(_text_field(item, "skill_path"), _text_field(item, "skill_id"), skill_roots)),
            disposition=_text_field(item, "disposition"),
            reason=_text_field(item, "reason"),
            applicability_evidence=required_routing_texts(item, "applicability_evidence"),
            review_surface=_tuple_field(item, "review_surface"),
            instruction_paths=_resolved_instruction_tuple(item, "instruction_paths", repository_root, skill_roots),
            static_references=_resolved_reference_tuple(item, "static_references", skill_roots),
            validation_requirement_ids=_tuple_field(item, "validation_requirement_ids"),
            synthesis_dependency=(_text_field(item, "synthesis_dependency") if item.get("synthesis_dependency") is not None else None),
            priority=(_text_field(item, "priority") if item.get("priority") is not None else None),
            owners=_tuple_field(item, "owners"),
            evidence_id=(_text_field(item, "evidence_id") if item.get("evidence_id") is not None else None),
        )
        for item in object_records(document, "routing_decisions")
    )


def _routing_discoveries_from_document(document: Mapping[str, Any]) -> tuple[RoutingDiscovery, ...]:
    """Recover handoff discoveries in the order supplied by the planning document."""
    return tuple(
        RoutingDiscovery(
            handoff_id=_text_field(item, "handoff_id"),
            source_node_id=_text_field(item, "source_node_id"),
            catalog_id=_text_field(item, "catalog_id"),
            evidence=_text_field(item, "evidence"),
        )
        for item in object_records(document, "routing_discoveries")
    )


def synthesis_nodes_from_routing(catalog: Sequence[RoutingCatalogEntry], decisions: Sequence[RoutingDecision]) -> tuple[WorkerNode, ...]:
    """Derive selected synthesis nodes without caller-authored identity fields."""
    entries = {entry.catalog_id: entry for entry in catalog}
    nodes: list[WorkerNode] = []
    for decision in decisions:
        entry = entries.get(decision.catalog_id)
        if entry is None or entry.target_kind != "synthesis" or decision.disposition != "selected":
            continue
        prefix = "repository" if decision.catalog_id.startswith("repo.") else decision.catalog_id.split(".", 1)[0]
        nodes.append(
            WorkerNode(
                node_id=f"{prefix}-synthesis",
                skill_id=entry.skill_id,
                skill_path=entry.skill_path,
                mode="synthesis",
                priority="required-routing-synthesis",
                required=True,
                instruction_paths=decision.instruction_paths,
                static_references=decision.static_references,
            )
        )
    return tuple(nodes)


def _compact_routing_overrides_from_document(
    document: Mapping[str, Any], repository_root: Path | None, skill_roots: Sequence[Path]
) -> tuple[Mapping[str, Any], ...]:
    """Copy compact overrides and resolve any instruction and static-reference paths they declare."""
    overrides: list[Mapping[str, Any]] = []
    for raw in object_records(document, "routing_overrides"):
        item = dict(raw)
        if "instruction_paths" in item:
            item["instruction_paths"] = _resolved_instruction_tuple(item, "instruction_paths", repository_root, skill_roots)
        if "static_references" in item:
            item["static_references"] = _resolved_reference_tuple(item, "static_references", skill_roots)
        overrides.append(item)
    return tuple(overrides)


def _workspace_effects_field(item: Mapping[str, Any], repository_root: Path | None) -> tuple[str, ...]:
    """Normalize workspace effects and check them as ignored output paths when a repository is available."""
    label = f"validation requirement {item.get('requirement_id', '<unknown>')} expected_workspace_effects"
    paths = _normalized_repository_paths(_tuple_field(item, "expected_workspace_effects"), label=label)
    for path in paths:
        if any(character in path for character in ("\n", "\r", "\x00")):
            msg = f"{label} must contain concrete single-line paths, not prose"
            raise ValueError(msg)
        if repository_root is not None and not item.get("requires_isolation", False):
            try:
                _verified_artifact_status(path, "ignored", repository_root)
            except ValueError as error:
                msg = f"{label} must name concrete ignored output paths: {path}: {error}"
                raise ValueError(msg) from error
    return paths


def validation_directory(raw: str, repository_root: Path | None, *, replay: bool = False, isolation_root: Path | None = None) -> str:
    """Bind plain paths once. Replay must never reinterpret a subsequently changed link."""
    directory = Path(raw)
    if not directory.is_absolute():
        if repository_root is None or not repository_root.is_absolute():
            msg = "relative validation working directories require an explicit absolute repository root"
            raise ValueError(msg)
        directory = repository_root / directory
    # An isolated plan may name its external workspace through a symlink.
    # Only that prefix may resolve differently. The isolation checks still
    # verify the physical root against the checkout and every working path.
    expected = directory
    if not replay and isolation_root is not None and directory.is_relative_to(isolation_root):
        expected = isolation_root.resolve() / directory.relative_to(isolation_root)
    if (
        not raw.strip()
        or raw != str(Path(raw))
        or raw.startswith(("//", "~"))
        or ntpath.splitdrive(raw)[0]
        or ".." in directory.parts
        or any(char in raw for char in ("\\", "\n", "\r", "\0"))
        or (not replay and directory.resolve() != expected)
    ):
        msg = f"unsafe or ambiguous working_directory {raw!r}; use a canonical absolute path without symlinks or traversal"
        raise ValueError(msg)
    return str(directory)


def _validation_working_directories(item: Mapping[str, Any], repository_root: Path | None) -> tuple[str, ...]:
    """Bind relative directories before hashing, never to a later helper's cwd."""
    isolation = _optional_bounded_text_field(item, "isolation_root") if item.get("requires_isolation") is True else None
    root = Path(isolation) if isolation is not None else None
    return tuple(validation_directory(directory, repository_root, isolation_root=root) for directory in _tuple_field(item, "working_directories"))


def plan_doi_check(inputs: DoiInputs, *, store: Path, node_id: str, requirement_id: str, retained: Mapping[str, Any] | None = None) -> DoiPlan:
    """Bind a new input inventory or restore a sealed one without reading historical paths."""
    request = DoiRequest.reserve(inputs, store=store, node_id=node_id, requirement_id=requirement_id)
    if retained is None:
        return DoiPlan.build(request, ParsedBibliography.read(inputs))
    plan = DoiPlan.from_document(retained.get(requirement_id))
    if plan.request != request:
        msg = "retained DOI plan differs from the submitted inputs or reserved destination"
        raise ValueError(msg)
    return plan


def doi_execution(plan: DoiPlan, directory: str) -> dict[str, Any]:
    """Derive the same execution and evidence policy for initial and discovered checks."""
    request = plan.request
    return {
        "commands": [],
        "doi_plan": plan,
        "working_directories": [directory],
        "isolation_root": str(Path(request.report).parent),
        "allowed_artifacts": [{"path": request.report, "kind": "report", "repository_status": "outside-repository"}],
    }


def _planned_requirement(item: Mapping[str, Any], repository_root: Path | None) -> Mapping[str, Any]:
    """Allocate canonical rechecks and initial DOI jobs from literal input paths."""
    if "doi_check" not in item:
        if "doi_plan" in item and not isinstance(item["doi_plan"], DoiPlan):
            msg = "only the planner can supply a doi_plan, submit doi_check inputs"
            raise ValueError(msg)
        return item
    directories = _validation_working_directories(item, repository_root)
    if len(directories) != 1 or any(item.get(key, []) != [] for key in ("commands", "allowed_artifacts")) or item.get("doi_plan") is not None:
        msg = "doi_check requires commands: [], one working directory and planner-owned artifacts. See scientific-citation-audit/references/doi-validation.md"
        raise ValueError(msg)
    store = Path(_bounded_text_field(item, "isolation_root"))
    inputs = DoiInputs.parse(item["doi_check"], Path(directories[0]), repository_root=repository_root)
    plan = plan_doi_check(inputs, store=store, node_id="validation", requirement_id=_bounded_text_field(item, "requirement_id"))
    return {**item, **doi_execution(plan, directories[0])}


def validation_requirements_from_document(document: Mapping[str, Any], repository_root: Path | None) -> tuple[ValidationRequirement, ...]:
    """Parse validation plans consistently for bootstrap and source-preserving expansion."""
    requirements = tuple(
        ValidationRequirement(
            requirement_id=_bounded_text_field(item, "requirement_id"),
            source_state=_source_state_field(item),
            commands=_tuple_field(item, "commands"),
            doi_plan=item.get("doi_plan"),
            working_directories=_validation_working_directories(item, repository_root),
            environment=_bounded_text_field(item, "environment"),
            toolchain=_bounded_text_field(item, "toolchain"),
            features=_tuple_field(item, "features"),
            platform=_bounded_text_field(item, "platform"),
            artifact_owner=_bounded_text_field(item, "artifact_owner"),
            mutation_lock=_bounded_text_field(item, "mutation_lock"),
            request=_bounded_text_field(item, "request"),
            requested_scope=_bounded_text_field(item, "requested_scope"),
            capture_command=_bounded_text_field(item, "capture_command"),
            captured_paths=_tuple_field(item, "captured_paths"),
            authority=_bounded_text_field(item, "authority"),
            selection_reason=_bounded_text_field(item, "selection_reason"),
            mutation_classification=_bounded_text_field(item, "mutation_classification"),
            expected_evidence=_bounded_text_field(item, "expected_evidence"),
            elapsed_time_budget=_bounded_text_field(item, "elapsed_time_budget"),
            dependency_policy=_bounded_text_field(item, "dependency_policy"),
            meaningful_skips=_tuple_field(item, "meaningful_skips"),
            execution_strategy=_bounded_text_field(item, "execution_strategy"),
            independence_basis=_bounded_text_field(item, "independence_basis"),
            planning_blocker=_optional_bounded_text_field(item, "planning_blocker"),
            allowed_artifacts=_allowed_artifacts_field(item, repository_root, _optional_bounded_text_field(item, "isolation_root")),
            canonical_recipe=_optional_bounded_text_field(item, "canonical_recipe"),
            evidence_id=_optional_bounded_text_field(item, "evidence_id"),
            required=_boolean_field(item, "required", default=True, label=f"validation requirement {item.get('requirement_id', '<unknown>')} required"),
            baseline=_boolean_field(item, "baseline", default=False, label=f"validation requirement {item.get('requirement_id', '<unknown>')} baseline"),
            expected_workspace_effects=_workspace_effects_field(item, repository_root),
            requires_isolation=_boolean_field(
                item, "requires_isolation", default=False, label=f"validation requirement {item.get('requirement_id', '<unknown>')} requires_isolation"
            ),
            isolation_root=_optional_bounded_text_field(item, "isolation_root"),
        )
        for item in (_planned_requirement(raw, repository_root) for raw in object_records(document, "validation_requirements"))
    )
    for item in requirements:
        if item.requires_isolation and repository_root is not None:
            validate_isolation_root(item.isolation_root or "", repository_root)
    return requirements


def plan_from_document(  # noqa: C901, PLR0912, PLR0913, PLR0915
    document: Mapping[str, Any],
    *,
    catalog_path: Path = DEFAULT_ROUTING_CATALOG,
    skill_roots: Sequence[Path] = (DEFAULT_SKILL_ROOT,),
    repository_root: Path | None = None,
    observed_metadata_transition: MetadataTransition | None = None,
    selection: CaptureSelection | None = None,
    control_root: Path | None = None,
    delivery_profile: str | None = None,
) -> GraphPlan:
    """Resolve the planning document's routing and requirements into a graph.

    Supply the absolute repository_root to bind a new plan for execution.
    control_root selects an external directory for its run-control files.
    Check dispatch_allowed and blockers on the returned plan before dispatch.
    """
    if selection is not None and tuple(selection.read()) != _capture_pathspecs_from_document(document):
        msg = "capture selection differs from the ordered requested_paths"
        raise ValueError(msg)
    lifecycle = lifecycle_from_document(document.get("review_lifecycle"))
    lifecycle.require_active()
    purpose = document.get("planning_purpose", "initial-review")
    if purpose not in {"initial-review", "repair-verification", "comprehensive-restart"}:
        msg = "unknown planning_purpose"
        raise ValueError(msg)
    if replace(lifecycle, run_control=None) != ReviewLifecycle() and purpose == "initial-review":
        msg = "an existing review lifecycle requires targeted repair verification or an explicitly authorized comprehensive restart"
        raise ValueError(msg)
    if purpose == "comprehensive-restart" and not lifecycle.comprehensive_restarts:
        msg = "comprehensive restart requires a recorded concrete trigger"
        raise ValueError(msg)
    if (
        purpose == "comprehensive-restart"
        and isinstance(restart := lifecycle.comprehensive_restarts[-1], SourceRestart)
        and restart.replacement_repository_state != document.get("repository_state_fingerprint")
    ):
        msg = "fresh restart planning requires the explicitly authorized replacement capture"
        raise ValueError(msg)
    execution_profile = document.get("execution_profile", "grouped")
    execution_profile = ExecutionProfile.parse(execution_profile)
    release_readiness = _boolean_field(document, "release_readiness", default=False)
    repository_root = _validated_repository_root(repository_root)
    if control_root is not None and repository_root is not None:
        validate_isolation_root(str(control_root), repository_root)
    compact_routing = document.get("routing_overrides") is not None
    if compact_routing and document.get("routing_decisions") is not None:
        msg = "use routing_overrides or routing_decisions, not both"
        raise ValueError(msg)
    exhaustive_routing = document.get("routing_decisions") is not None or compact_routing
    change_target: str | None = None
    captured_paths = (
        _normalized_repository_paths(_tuple_field(document, "captured_paths"), label="captured_paths") if document.get("captured_paths") is not None else None
    )
    captured_path_line_bounds = _captured_path_line_bounds_from_document(document, captured_paths)
    verified_capture: dict[str, Any] | None = None
    if observed_metadata_transition is not None:
        if captured_paths is None:
            msg = "repair metadata composition requires captured_paths"
            raise ValueError(msg)
        verified_capture = _verified_captured_source(document, captured_paths, repository_root, captured_path_line_bounds, observed_metadata_transition)
    routing_assessment: RoutingLedgerAssessment | None = None
    routing_catalog: tuple[RoutingCatalogEntry, ...] = ()
    routing_decisions: tuple[RoutingDecision, ...] = ()
    path_inventory: dict[str, Any] = {}
    exclusions = scope_exclusions(document.get("review_scope_exclusions", []))
    if unknown := document.keys() - load_schema(PLANNING_SCHEMA)["properties"].keys():
        msg = f"unsupported planning input fields: {sorted(unknown)}"
        raise ValueError(msg)
    if not exhaustive_routing:
        msg = "graph documents require exhaustive routing_decisions or routing_overrides"
        raise ValueError(msg)
    whole_repository = is_whole_repository(document)
    routing_catalog = load_routing_catalog(catalog_path, skill_roots=skill_roots, whole_repository=whole_repository)
    if verified_capture is None and captured_paths is not None and repository_root is not None and "capture_mode" in document:
        verified_capture = _verified_captured_source(document, captured_paths, repository_root, captured_path_line_bounds)
    python_example_paths = _tuple_field(verified_capture if verified_capture is not None else document, "captured_python_example_paths")
    consulted_routers = _routers_for_examples(_tuple_field(document, "consulted_routers"), python_example_paths)
    concrete_change_target = document.get("concrete_change_target")
    if not isinstance(concrete_change_target, bool):
        msg = "exhaustive routing requires concrete_change_target=true or false"
        raise ValueError(msg)  # noqa: TRY004 - invalid planning input.
    raw_change_target = document.get("change_target")
    if concrete_change_target is True:
        if not isinstance(raw_change_target, str) or not raw_change_target.strip() or len(raw_change_target) > MAX_NATIVE_IDENTIFIER_LENGTH:
            msg = "a concrete independent review requires one bounded non-empty change_target"
            raise ValueError(msg)
        change_target = raw_change_target
    elif raw_change_target is not None:
        msg = "change_target is permitted only when concrete_change_target is true"
        raise ValueError(msg)
    elif verified_capture is not None:
        if verified_capture["capture_mode"] == "baseline":
            has_changes = bool(verified_capture.get("merge_base")) or (
                purpose == "repair-verification" and bool(captured_head_changes("git", Path(verified_capture["repository_root"]), verified_capture))
            )
        else:
            has_changes = bool(verified_capture["captured_scope_paths"])
        if has_changes:
            msg = "verified changes require concrete_change_target=true and a bounded change_target"
            raise ValueError(msg)
    if compact_routing:
        if captured_paths is None:
            msg = "compact routing requires captured_paths"
            raise ValueError(msg)
        global_instruction_paths = _resolved_instruction_tuple(document, "instruction_paths", repository_root, skill_roots)
        routing_decisions = expand_compact_routing(
            routing_catalog,
            consulted_routers=consulted_routers,
            captured_paths=captured_paths,
            python_example_paths=python_example_paths,
            overrides=_compact_routing_overrides_from_document(document, repository_root, skill_roots),
            instruction_paths=global_instruction_paths,
            change_target=change_target,
            release_readiness=release_readiness,
        )
    else:
        routing_decisions = _routing_decisions_from_document(document, repository_root, skill_roots)
    if captured_paths is not None:
        routing_decisions, routing_surface_blockers = _constrain_routing_surfaces(routing_catalog, routing_decisions, captured_paths=captured_paths)
        exclusions = tuple(
            {**item, "policy_source": str(_resolve_repository_instruction_path(item["policy_source"], repository_root, skill_roots))} for item in exclusions
        )
        routing_decisions = _apply_review_scope(routing_decisions, exclusions, captured_paths=captured_paths)
    else:
        routing_surface_blockers = ()
    routing_assessment = validate_routing_ledger(routing_catalog, routing_decisions, consulted_routers=consulted_routers)
    routing_metadata_blockers: list[str] = list(routing_surface_blockers)
    if verified_capture is None and any(PurePosixPath(path).suffix.lower() in MARKDOWN_SUFFIXES for path in captured_paths or ()):
        routing_metadata_blockers.append("Markdown example routing requires an independently verified capture")
    scope_mode = document.get("scope_mode")
    if scope_mode not in {"branch", "staged-only", "changed-file-only", "baseline", "release-readiness"}:
        routing_metadata_blockers.append("exhaustive routing requires a known scope_mode")
    independent_decision = next((item for item in routing_decisions if item.catalog_id == "repo.independent"), None)
    if independent_decision is not None and independent_decision.disposition in {"selected", "exact-evidence-reused"}:
        if captured_paths is None:
            msg = "independent-review line-bound verification requires captured_paths"
            raise ValueError(msg)
        if verified_capture is None:
            verified_capture = _verified_captured_source(document, captured_paths, repository_root, captured_path_line_bounds)
        require_complete_change_surface(change_target or "", verified_capture, independent_decision.review_surface)
        if purpose == "repair-verification" or (verified_capture["capture_mode"] == "baseline" and verified_capture.get("merge_base")):
            independent_decision = _independent_change_surface(independent_decision, change_target or "", verified_capture, repository_root)
            routing_decisions = tuple(independent_decision if item.catalog_id == "repo.independent" else item for item in routing_decisions)
            routing_assessment = validate_routing_ledger(routing_catalog, routing_decisions, consulted_routers=consulted_routers)
    if change_target is not None:
        line_bounds = dict(captured_path_line_bounds)
        routing_assessment = replace(
            routing_assessment,
            reused_review_identities=tuple(
                replace(
                    item,
                    change_target=change_target,
                    planned_path_line_bounds=tuple((path, line_bounds[path]) for path in item.planned_paths if path in line_bounds),
                )
                if item.mode == "independent-review"
                else item
                for item in routing_assessment.reused_review_identities
            ),
        )
    routing_assessment = replace(
        routing_assessment, reused_review_identities=tuple(_bind_reused_review_provenance(item) for item in routing_assessment.reused_review_identities)
    )
    if concrete_change_target is True and (independent_decision is None or independent_decision.disposition not in {"selected", "exact-evidence-reused"}):
        routing_metadata_blockers.append("a concrete change target requires selected or exactly reused repository-independent-review")
    if concrete_change_target is False and independent_decision is not None and independent_decision.disposition in {"selected", "exact-evidence-reused"}:
        routing_metadata_blockers.append("a pure baseline without a concrete change must not select or reuse repository-independent-review")
    if independent_decision is not None and independent_decision.disposition in {"selected", "exact-evidence-reused"}:
        missing_line_bounds = tuple(sorted(set(independent_decision.review_surface) - set(dict(captured_path_line_bounds))))
        if missing_line_bounds:
            routing_metadata_blockers.append("repository-independent-review paths lack trusted captured_path_line_bounds: " + ", ".join(missing_line_bounds))
    if captured_paths is not None:
        classifier = assess_repository_classifier_floor(
            routing_catalog,
            routing_decisions,
            classify_repository_paths(captured_paths, catalog=routing_catalog, release_readiness=release_readiness, python_example_paths=python_example_paths),
        )
        if not classifier.feasible:
            routing_metadata_blockers.extend(classifier.blockers)
        if whole_repository:
            routing_metadata_blockers.extend(_baseline_skill_coverage(routing_catalog, routing_decisions, captured_paths, exclusions))
            leaf_ids = {entry.catalog_id for entry in routing_catalog if entry.target_kind == "leaf"}
            path_inventory = captured_path_inventory(
                captured_paths,
                {
                    decision.catalog_id: decision.review_surface
                    for decision in routing_decisions
                    if decision.catalog_id in leaf_ids and decision.disposition in {"selected", "exact-evidence-reused"}
                },
                {
                    decision.catalog_id
                    for decision in routing_decisions
                    if decision.catalog_id in leaf_ids and decision.disposition in {"selected", "exact-evidence-reused"}
                },
                document.get("captured_path_dispositions", []),
            )
            if unassessed := path_inventory["unassessed_captured_paths"]:
                routing_metadata_blockers.append(
                    f"whole-repository path assessment required for {len(unassessed)} unassigned captured paths; "
                    "extend owning leaf review_surface or supply captured_path_dispositions (see captured_path_inventory)"
                )
    else:
        routing_metadata_blockers.append("exhaustive routing requires captured_paths for classifier comparison")
    if routing_metadata_blockers:
        routing_assessment = replace(routing_assessment, feasible=False, blockers=(*routing_assessment.blockers, *routing_metadata_blockers))
    discovery_assessment = assess_routing_discoveries(routing_decisions, _routing_discoveries_from_document(document))
    if not discovery_assessment.feasible:
        routing_assessment = replace(routing_assessment, feasible=False, blockers=(*routing_assessment.blockers, *discovery_assessment.blockers))
    review_requirements = review_requirements_from_routing(routing_catalog, routing_decisions)
    routed_additional_nodes = independent_nodes_from_routing(
        routing_catalog,
        routing_decisions,
        change_target=change_target or "",
        reserved_node_ids=tuple(_reserved_node_ids(evidence_id for _requirement_id, evidence_id in routing_assessment.exact_reused_review_evidence)),
    )
    validation_requirements = validation_requirements_from_document(document, repository_root)
    if verified_capture is not None and verified_capture["capture_mode"] == "staged":
        require_captured_doi_inputs((item.doi_plan for item in validation_requirements if item.doi_plan is not None), source_snapshot(verified_capture))
    synthesis_nodes = (
        synthesis_nodes_from_routing(routing_catalog, routing_decisions)
        if compact_routing and document.get("synthesis_nodes") is None
        else tuple(
            WorkerNode(
                node_id=_text_field(item, "node_id"),
                skill_id=_text_field(item, "skill_id"),
                skill_path=str(_resolve_checked_skill_path(_text_field(item, "skill_path"), _text_field(item, "skill_id"), skill_roots)),
                mode="synthesis",
                priority="required-routing-synthesis",
                required=True,
                requirement_ids=_tuple_field(item, "requirement_ids"),
                coverage=_tuple_field(item, "coverage"),
                predecessors=_tuple_field(item, "predecessors"),
                instruction_paths=_resolved_instruction_tuple(item, "instruction_paths", repository_root, skill_roots),
                static_references=_resolved_reference_tuple(item, "static_references", skill_roots),
            )
            for item in object_records(document, "synthesis_nodes")
        )
    )
    if routing_decisions:
        catalog_by_id = {entry.catalog_id: entry for entry in routing_catalog}
        selected_synthesis_skills = {
            decision.skill_id
            for decision in routing_decisions
            if decision.disposition == "selected" and catalog_by_id[decision.catalog_id].target_kind == "synthesis"
        }
        declared_synthesis_skills = {node.skill_id for node in synthesis_nodes}
        if selected_synthesis_skills != declared_synthesis_skills:
            missing = sorted(selected_synthesis_skills - declared_synthesis_skills)
            extra = sorted(declared_synthesis_skills - selected_synthesis_skills)
            details = []
            if missing:
                details.append("missing " + ", ".join(missing))
            if extra:
                details.append("unrouted " + ", ".join(extra))
            msg = "declared synthesis nodes do not match exhaustive routing: " + "; ".join(details)
            raise ValueError(msg)
    declared_additional_nodes: list[WorkerNode] = []
    for item in object_records(document, "additional_nodes"):
        node_id = _text_field(item, "node_id")
        mode = _text_field(item, "mode")
        node_target = _text_field(item, "change_target") if "change_target" in item else None
        coverage = _tuple_field(item, "coverage")
        if captured_paths is None:
            msg = f"additional node {node_id} coverage requires captured_paths"
            raise ValueError(msg)
        coverage = _normalized_repository_paths(coverage, label=f"additional node {node_id} coverage")
        outside = tuple(sorted(set(coverage) - set(captured_paths)))
        if outside:
            msg = f"additional node {node_id} coverage is outside captured_paths: {', '.join(outside)}"
            raise ValueError(msg)
        if mode == "independent-review":
            missing_bounds = sorted(set(coverage) - dict(captured_path_line_bounds).keys())
            if missing_bounds:
                msg = f"additional node {node_id} lacks trusted captured_path_line_bounds: {', '.join(missing_bounds)}"
                raise ValueError(msg)
            if verified_capture is None:
                verified_capture = _verified_captured_source(document, captured_paths, repository_root, captured_path_line_bounds)
            node_target = node_target or change_target
            require_complete_change_surface(node_target or "", verified_capture, coverage)
        declared_additional_nodes.append(
            WorkerNode(
                node_id=node_id,
                skill_id=_text_field(item, "skill_id"),
                skill_path=str(_resolve_checked_skill_path(_text_field(item, "skill_path"), _text_field(item, "skill_id"), skill_roots)),
                mode=mode,
                priority=_text_field(item, "priority"),
                required=_boolean_field(item, "required", default=False, label=f"additional node {node_id} required"),
                requirement_ids=_tuple_field(item, "requirement_ids"),
                coverage=coverage,
                predecessors=_tuple_field(item, "predecessors"),
                synthesis_dependency=(_text_field(item, "synthesis_dependency") if item.get("synthesis_dependency") is not None else None),
                instruction_paths=_resolved_instruction_tuple(item, "instruction_paths", repository_root, skill_roots),
                static_references=_resolved_reference_tuple(item, "static_references", skill_roots),
                change_target=node_target,
            )
        )
    plan = plan_graph(
        review_requirements,
        validation_requirements,
        synthesis_nodes,
        additional_nodes=(*routed_additional_nodes, *declared_additional_nodes),
        routing_assessment=routing_assessment,
        execution_profile=execution_profile,
        delivery_profile=delivery_profile,
        independent_review_after_audits=_boolean_field(document, "independent_review_after_audits", default=False),
        budget=WorkerBudget(
            total=document.get("worker_budget", DEFAULT_TOTAL_FRESH_WORKER_BUDGET),
            recovery_finalization_reserve=document.get("recovery_finalization_reserve", DEFAULT_RECOVERY_FINALIZATION_RESERVE),
        ),
        validator_skill_path=str(_resolve_checked_skill_path("$SKILLS_ROOT/review-validator/SKILL.md", "review-validator", skill_roots)),
        captured_path_line_bounds=captured_path_line_bounds,
        captured_python_example_paths=_tuple_field(verified_capture, "captured_python_example_paths") if verified_capture is not None else None,
        routing_decisions=routing_decisions,
        path_inventory=path_inventory,
        capture=capture_request(verified_capture or document, selection),
        pre_review_validation_requirement_ids=_tuple_field(document, "pre_review_validation_requirement_ids"),
        review_lifecycle=lifecycle if document.get("review_lifecycle") is not None else None,
        control_root=control_root,
        repository_root=repository_root,
    )
    if purpose == "comprehensive-restart" and plan.exact_reused_review_evidence:
        msg = "fresh restart planning requires new judgments for the replacement capture"
        raise ValueError(msg)
    return replace(plan, review_scope_exclusions=exclusions)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one deterministic planning dry run or inspect a terminal bootstrap bundle."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="JSON graph-planning fixture")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_ROUTING_CATALOG, help="machine-readable routing catalog")
    parser.add_argument("--skill-root", action="append", type=Path, help="approved skill root; repeat for multiple roots")
    parser.add_argument("--repository-root", type=Path, help="trusted repository root used to recapture independent-review source")
    args = parser.parse_args(argv)
    try:
        from review_graph_session import verify_current_snapshot  # noqa: PLC0415 - verify before loading plan inputs.

        verify_current_snapshot()
        document = read_json_object(args.input)
        bundle_fields = {"lifecycle_input", "materialization_input", "plan", "planning_input", "schema_version"}
        if bundle_fields <= set(document):
            from review_graph_runtime import _graph_plan  # noqa: PLC0415 - runtime restoration uses the planner's domain types.

            plan_document = document.get("plan")
            planning_input = document.get("planning_input")
            materialization_input = document.get("materialization_input")
            lifecycle_input = document.get("lifecycle_input")
            terminal = canonical_json(plan_document)
            if (
                type(document["schema_version"]) is not int
                or document["schema_version"] != 1
                or not isinstance(plan_document, dict)
                or not isinstance(planning_input, Mapping)
                or not isinstance(materialization_input, Mapping)
                or not isinstance(lifecycle_input, Mapping)
                or canonical_json(materialization_input.get("plan")) != terminal
                or canonical_json(lifecycle_input.get("plan")) != terminal
            ):
                msg = "bootstrap bundle plan and stage inputs must contain one identical terminal plan"
                raise ValueError(msg)
            plan = _graph_plan(plan_document)
            require_schema(planning_input, PLANNING_SCHEMA)
        else:
            require_schema(document, PLANNING_SCHEMA)
            plan = plan_from_document(
                document, catalog_path=args.catalog, skill_roots=tuple(args.skill_root or (DEFAULT_SKILL_ROOT,)), repository_root=args.repository_root
            )
    except (ExecutableNotFoundError, OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(
            json.dumps(
                {
                    "status": "rejected",
                    "message": f"review_graph_plan: {format_exception_diagnostics(error)}",
                    "rejection": EvaluationRejection.from_exception(error).as_dict(),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(asdict(plan), indent=2, sort_keys=True))
    return 0 if plan.dispatch_allowed else 2


if __name__ == "__main__":
    raise SystemExit(main())
