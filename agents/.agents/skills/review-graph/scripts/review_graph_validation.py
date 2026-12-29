"""Parse the standard compiled validation record before handoff or reuse."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from review_graph_doi import replay_doi_lookup_complete
from review_graph_integrity import SHA256_DIGEST_RE, digest_bytes, digest_json, parse_sha256_digest
from review_graph_plan import (
    VALIDATION_ARTIFACT_DIGEST_MODES,
    ValidationEvidence,
    ValidationEvidenceExpectation,
    ValidationUnit,
    _validation_native_result_blockers,
    assess_validation_evidence,
    validation_command_identity_digest,
    validation_environment_digest,
    validation_execution_result_blockers,
)
from review_graph_provenance import canonical_worker_payload
from review_graph_results import parse_json_object
from review_graph_reuse import WORKTREE_SELECTION_ALGORITHM, ExternalMetadataTransition, ReviewSourceSnapshot, source_snapshot
from review_graph_schema import require_schema
from review_graph_validation_contracts import CONTRACT_PATH, ContractBinding, ContractGitInput, object_fields

if TYPE_CHECKING:
    from collections.abc import Callable

VALIDATION_PAYLOAD_SCHEMA = Path(__file__).resolve().parents[1] / "references/schemas/validation-payload.schema.json"


class ValidationStatus(StrEnum):
    """Finite dispositions of a standard validation result."""

    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"


class ExecutionResult(StrEnum):
    """Finite outcomes of an individual command."""

    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    NOT_RUN = "not-run"


class FailureKind(StrEnum):
    """A valid failed check may describe a source or an execution failure."""

    SOURCE = "source"
    INFRASTRUCTURE = "infrastructure"
    TIMEOUT = "timeout"
    INCONCLUSIVE = "inconclusive"


class GitDependencyKind(StrEnum):
    """The existing standard semantic Git dependency categories."""

    SOURCE_DISCOVERY = "source-discovery"
    INPUT_SELECTION = "input-selection"
    INDEX = "index"
    HEAD = "head"
    HISTORY = "history"


def _object(raw: object, label: str) -> dict[str, object]:
    """Require a string-keyed validation object and return a shallow copy."""
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        msg = f"{label} must be an object with string keys"
        raise TypeError(msg)
    return {key: value for key, value in raw.items() if isinstance(key, str)}


def _text(raw: object, label: str) -> str:
    """Require nonblank validation text and preserve its spelling."""
    if not isinstance(raw, str) or not raw.strip():
        msg = f"{label} must be a nonempty string"
        raise ValueError(msg)
    return raw


def _array(raw: object, label: str) -> tuple[object, ...]:
    """Accept a list or tuple and return an immutable sequence of its elements."""
    if not isinstance(raw, (list, tuple)):
        msg = f"{label} must be an array"
        raise TypeError(msg)
    return tuple(raw)


def _texts(raw: object, label: str) -> tuple[str, ...]:
    """Parse a sequence of nonblank strings in declaration order."""
    return tuple(_text(value, label) for value in _array(raw, label))


def _require_tuple(raw: object, element_type: type, label: str) -> None:
    """Require an immutable sequence containing only instances of the declared element type."""
    if not isinstance(raw, tuple) or any(not isinstance(item, element_type) for item in raw):
        msg = f"{label} must be an immutable tuple of {element_type.__name__}"
        raise TypeError(msg)


type Duration = int | float | str


def _require_outcome(result: ExecutionResult, exit_code: object, elapsed: object) -> None:
    """Use the native report's exit-code and duration rules at every construction boundary."""
    if isinstance(exit_code, bool) or isinstance(elapsed, bool):
        msg = "execution requires non-boolean exit/timing values"
        raise TypeError(msg)
    if exit_code is not None and type(exit_code) is not int:
        msg = "execution exit_code must be an integer or null"
        raise TypeError(msg)
    if elapsed is not None and not isinstance(elapsed, int | float | str):
        msg = "execution elapsed must be a number, string, or null"
        raise TypeError(msg)
    if isinstance(elapsed, str) and elapsed.strip(" \t") == "none":
        msg = "execution elapsed requires null for an absent duration"
        raise ValueError(msg)
    blockers = validation_execution_result_blockers(result=result, exit_code=exit_code, elapsed=elapsed, label="execution")
    if blockers:
        raise ValueError("; ".join(blockers))


@dataclass(frozen=True, slots=True)
class PassedExecution:
    """A completed successful command always has a duration and exit code zero."""

    elapsed: Duration
    result: ClassVar = ExecutionResult.PASSED
    exit_code: ClassVar = 0

    def __post_init__(self) -> None:
        """Require a finite, nonnegative duration."""
        _require_outcome(self.result, self.exit_code, self.elapsed)


@dataclass(frozen=True, slots=True)
class FailedExecution:
    """A completed failure retains the nonzero code and duration that were reported."""

    exit_code: int
    elapsed: Duration
    result: ClassVar = ExecutionResult.FAILED

    def __post_init__(self) -> None:
        """Require a nonzero exit code and a measured duration."""
        _require_outcome(self.result, self.exit_code, self.elapsed)


@dataclass(frozen=True, slots=True)
class BlockedExecution:
    """A blocked command may have partial exit and timing evidence."""

    exit_code: int | None
    elapsed: Duration | None
    result: ClassVar = ExecutionResult.BLOCKED

    def __post_init__(self) -> None:
        """Check the optional exit and timing measurements independently."""
        _require_outcome(self.result, self.exit_code, self.elapsed)


@dataclass(frozen=True, slots=True)
class NotRunExecution:
    """A command that never ran has no exit or timing evidence."""

    result: ClassVar = ExecutionResult.NOT_RUN
    exit_code: ClassVar = None
    elapsed: ClassVar = None


type ExecutionOutcome = PassedExecution | FailedExecution | BlockedExecution | NotRunExecution


def _parse_outcome(result: ExecutionResult, exit_code: int | None, elapsed: Duration | None) -> ExecutionOutcome:
    """Parse current JSON fields into the indicated outcome."""
    if result is ExecutionResult.PASSED and type(exit_code) is int and exit_code == 0 and elapsed is not None:
        return PassedExecution(elapsed)
    if result is ExecutionResult.FAILED and exit_code is not None and elapsed is not None:
        return FailedExecution(exit_code, elapsed)
    if result is ExecutionResult.BLOCKED:
        return BlockedExecution(exit_code, elapsed)
    _require_outcome(result, exit_code, elapsed)
    if result is ExecutionResult.NOT_RUN:
        return NotRunExecution()
    msg = "execution outcome lacks required exit or timing evidence"
    raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ValidationExecution:
    """A command outcome with result-dependent exit and timing invariants."""

    command: str
    working_directory: str
    executor: str
    evidence: str
    outcome: ExecutionOutcome
    artifact_paths: tuple[str, ...]

    def __post_init__(self) -> None:
        """Reject invalid construction as well as invalid JSON."""
        _text(self.command, "execution command")
        _text(self.working_directory, "execution working_directory")
        if "\n" in self.working_directory:
            msg = "execution working directory must fit on a single line"
            raise ValueError(msg)
        for label, value in (("executor", self.executor), ("evidence", self.evidence)):
            _text(value, f"execution {label}")
            if value.strip() == "none":
                msg = "validation execution requires a concrete executor" if label == "executor" else "validation execution requires concrete evidence"
                raise ValueError(msg)
            if value.splitlines() != [value]:
                msg = f"execution {label} must fit on a single line"
                raise ValueError(msg)
        if not isinstance(self.outcome, (PassedExecution, FailedExecution, BlockedExecution, NotRunExecution)):
            msg = "execution requires a parsed command outcome"
            raise TypeError(msg)
        _require_tuple(self.artifact_paths, str, "execution artifact_paths")
        if len(set(self.artifact_paths)) != len(self.artifact_paths) or any(not path.strip() for path in self.artifact_paths):
            msg = "execution artifact paths must be unique and nonempty"
            raise TypeError(msg)

    @property
    def result(self) -> ExecutionResult:
        """Report the existing machine-readable disposition."""
        return self.outcome.result

    @classmethod
    def from_raw(cls, raw: object) -> ValidationExecution:
        """Parse one already schema-bound execution into immutable data."""
        data = object_fields(
            raw, "execution", required={"command", "working_directory", "executor", "result", "exit_code", "elapsed", "evidence", "artifact_paths"}
        )
        exit_code, elapsed = data.get("exit_code"), data.get("elapsed")
        if not isinstance(exit_code, (int, type(None))) or not isinstance(elapsed, (int, float, str, type(None))):
            msg = "execution exit_code must be integer or null and elapsed must be a duration or null"
            raise TypeError(msg)
        return cls(
            _text(data.get("command"), "execution command"),
            _text(data.get("working_directory"), "execution working_directory"),
            _text(data.get("executor"), "execution executor"),
            _text(data.get("evidence"), "execution evidence"),
            _parse_outcome(ExecutionResult(_text(data.get("result"), "execution result")), exit_code, elapsed),
            _texts(data.get("artifact_paths"), "execution artifact_paths"),
        )


@dataclass(frozen=True, slots=True)
class ArtifactIdentity:
    """One runtime-observed validation artifact identity."""

    path: str
    digest: str
    digest_mode: str
    kind: str
    repository_status: str
    artifact_id: str | None = None

    def __post_init__(self) -> None:
        """Retain the same identity categories as the standard payload."""
        _text(self.path, "artifact path")
        if self.artifact_id is not None:
            _text(self.artifact_id, "artifact ID")
        if "\n" in self.path:
            msg = "artifact path must not contain a line feed"
            raise ValueError(msg)
        parse_sha256_digest(self.digest, "artifact digest")
        if (
            self.digest_mode not in VALIDATION_ARTIFACT_DIGEST_MODES | {"absent-v1"}
            or self.kind not in {"build", "cache", "coverage", "coverage-product", "log", "report", "test-result", "other"}
            or self.repository_status not in {"ignored", "outside-repository"}
        ):
            msg = "artifact identity has an unsupported mode, kind, or repository status"
            raise ValueError(msg)
        if not self.exists and self.digest != digest_bytes(b"absent"):
            msg = "absent artifact requires the canonical absence identity"
            raise ValueError(msg)

    @property
    def exists(self) -> bool:
        """Distinguish permitted absent outputs from observed artifact contents."""
        return self.digest_mode != "absent-v1"

    @classmethod
    def from_raw(cls, raw: object) -> ArtifactIdentity:
        """Parse a compiler-observed artifact, never a worker-invented hash."""
        data = _object(raw, "artifact")
        return cls(
            _text(data.get("path"), "artifact path"),
            parse_sha256_digest(data.get("artifact_digest"), "artifact digest"),
            _text(data.get("artifact_digest_mode"), "artifact digest_mode"),
            _text(data.get("kind"), "artifact kind"),
            _text(data.get("repository_status"), "artifact repository_status"),
            _text(data["artifact_id"], "artifact ID") if data.get("artifact_id") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class GitDependency:
    """Immutable semantic dependency from the standard command ledger."""

    kind: GitDependencyKind
    reason: str
    command: str | None
    selection_algorithm: str | None = None

    def __post_init__(self) -> None:
        """Reject unsupported categories and empty reasons at construction."""
        if not isinstance(self.kind, GitDependencyKind):
            msg = "Git dependency requires a typed kind"
            raise TypeError(msg)
        _text(self.reason, "Git dependency reason")
        if self.command is not None:
            _text(self.command, "Git dependency command")
        if self.kind == GitDependencyKind.INPUT_SELECTION:
            if self.command is None or self.selection_algorithm != WORKTREE_SELECTION_ALGORITHM:
                msg = f"input-selection requires an exact executed command and selection_algorithm={WORKTREE_SELECTION_ALGORITHM!r}"
                raise ValueError(msg)
        elif self.selection_algorithm is not None:
            msg = "selection_algorithm applies only to input-selection dependencies"
            raise ValueError(msg)

    @classmethod
    def from_raw(cls, raw: object) -> GitDependency:
        """Parse the standard dependency declaration."""
        data = _object(raw, "Git dependency")
        command = data.get("command")
        return cls(
            GitDependencyKind(_text(data.get("kind"), "Git dependency kind")),
            _text(data.get("reason"), "Git dependency reason"),
            _text(command, "Git dependency command") if command is not None else None,
            _text(data["selection_algorithm"], "selection algorithm") if "selection_algorithm" in data else None,
        )


@dataclass(frozen=True, slots=True)
class ValidationPayload:
    """Parsed semantic output in the existing standard worker format."""

    status: ValidationStatus
    executions: tuple[ValidationExecution, ...]
    limitations: tuple[str, ...]
    git_dependencies: tuple[GitDependency, ...] | None
    failure_kind: FailureKind | None = None
    artifacts: tuple[ArtifactIdentity, ...] = ()

    def __post_init__(self) -> None:
        """Preserve format and semantic invariants before any publication."""
        if not isinstance(self.status, ValidationStatus):
            msg = "validation payload requires a typed status"
            raise TypeError(msg)
        _require_tuple(self.executions, ValidationExecution, "validation executions")
        _require_tuple(self.limitations, str, "validation limitations")
        _require_tuple(self.artifacts, ArtifactIdentity, "validation artifacts")
        if len({artifact.path for artifact in self.artifacts}) != len(self.artifacts):
            msg = "validation artifact roots must be unique"
            raise ValueError(msg)
        if self.git_dependencies is not None:
            _require_tuple(self.git_dependencies, GitDependency, "validation git_dependencies")
        if any(not item.strip() for item in self.limitations):
            msg = "validation limitations must be nonempty"
            raise ValueError(msg)
        _require_disposition(self.status, self.executions, self.limitations)
        if self.failure_kind is not None and (not isinstance(self.failure_kind, FailureKind) or self.status != ValidationStatus.FAILED):
            msg_0 = "failure_kind requires a typed category and failed validation"
            raise ValueError(msg_0)
        _require_git_dependencies(self.executions, self.git_dependencies)

    @classmethod
    def from_raw(cls, raw: object) -> ValidationPayload:
        """Parse untrusted transport once into finite, immutable fields."""
        require_schema(raw, VALIDATION_PAYLOAD_SCHEMA)
        data = _object(raw, "validation payload")
        if type(data["schema_version"]) is not int:
            msg = "unsupported validation format; schema_version must be an integer"
            raise ValueError(msg)
        dependencies = data.get("git_dependencies")
        return cls(
            ValidationStatus(_text(data.get("status"), "validation status")),
            tuple(ValidationExecution.from_raw(item) for item in _array(data.get("executions"), "validation executions")),
            _texts(data.get("limitations"), "validation limitations"),
            tuple(GitDependency.from_raw(item) for item in _array(dependencies, "validation git_dependencies")) if "git_dependencies" in data else None,
            FailureKind(_text(data["failure_kind"], "failure_kind")) if "failure_kind" in data else None,
            tuple(ArtifactIdentity.from_raw(item) for item in _array(data.get("artifacts", []), "validation artifacts")),
        )


def _payload_fields(data: dict[str, object]) -> dict[str, object]:
    """Select worker fields from the compiler's normalized report."""
    fields = {"schema_version", "status", "executions", "limitations", "git_dependencies", "failure_kind", "native_ci", "artifacts"}
    return {key: value for key, value in data.items() if key in fields}


@dataclass(frozen=True, slots=True)
class ValidationRecord:
    """Trusted format of a compiler-bound validation handoff, independent of reuse."""

    node_id: str
    evidence_id: str
    payload: ValidationPayload
    source_state: tuple[str, str, str]
    command_digest: str
    environment_digest: str
    artifact_digest: str
    doi_lookup_complete: bool
    source_inputs: ReviewSourceSnapshot | None = None
    contract_binding: ContractBinding | None = None
    native_ci_heads: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Make invalid construction fail before the record can be consumed."""
        _text(self.node_id, "validation node_id")
        _text(self.evidence_id, "validation evidence_id")
        for value in (self.command_digest, self.environment_digest, self.artifact_digest):
            parse_sha256_digest(value, "validation identity")
        _require_tuple(self.source_state, str, "validation source_state")
        if type(self.doi_lookup_complete) is not bool:
            msg = "DOI lookup completion must be a boolean"
            raise TypeError(msg)
        if not isinstance(self.payload, ValidationPayload) or len(self.source_state) != 3 or any(not value for value in self.source_state):
            msg = "validation requires a typed status and three source fingerprints"
            raise ValueError(msg)
        if self.contract_binding is not None:
            if not isinstance(self.contract_binding, ContractBinding) or self.source_inputs is None:
                msg = "validation contract requires typed binding and captured source inputs"
                raise TypeError(msg)
            self.contract_binding.verify_inputs(self.source_inputs)
        _require_tuple(self.native_ci_heads, str, "native CI heads")
        if any(not head.strip() for head in self.native_ci_heads):
            msg = "native CI requires a concrete exact commit identity"
            raise ValueError(msg)
        present_paths = {artifact.path for artifact in self.payload.artifacts if artifact.exists}
        if any(set(execution.artifact_paths) - present_paths for execution in self.payload.executions):
            msg = "validation artifact references require observed artifact roots"
            raise ValueError(msg)
        if self.source_inputs is not None and self.source_inputs.source_state != self.source_state:
            msg = "validation source inputs differ from its observed source state"
            raise ValueError(msg)
        if any(dependency.kind == GitDependencyKind.INPUT_SELECTION for dependency in self.payload.git_dependencies or ()) and self.source_inputs is None:
            msg = "input-selection validation requires runtime-captured selection membership; recapture before execution"
            raise ValueError(msg)

    @classmethod
    def from_raw(cls, raw: object) -> ValidationRecord:
        """Parse the existing normalized record after artifact/native verification."""
        data = _object(raw, "validation record")
        if data.get("record_type") != "validation" or data.get("mode") != "validation":
            msg = "validation record requires the standard validation type and mode"
            raise ValueError(msg)
        state = _texts(data.get("observed_source_state"), "validation source_state")
        if len(state) != 3:
            msg = "validation source_state requires three fingerprints"
            raise ValueError(msg)
        payload = ValidationPayload.from_raw(_payload_fields(data))
        inputs = data.get("source_inputs")
        return cls(
            _text(data.get("node_id"), "validation node_id"),
            _text(data.get("evidence_id"), "validation evidence_id"),
            payload,
            (state[0], state[1], state[2]),
            parse_sha256_digest(data.get("command_identity_digest"), "validation command_digest"),
            parse_sha256_digest(data.get("environment_digest"), "validation environment_digest"),
            parse_sha256_digest(data.get("artifact_digest"), "validation artifact_digest"),
            data.get("doi_lookup_complete") is True,
            source_snapshot(_object(inputs, "validation source_inputs")) if inputs is not None else None,
            ContractBinding.from_raw(data["contract_binding"]) if "contract_binding" in data else None,
            tuple(
                _text(_object(item, "native CI result").get("head_sha"), "native CI head") for item in _array(data.get("native_ci", []), "native CI results")
            ),
        )


@dataclass(frozen=True, slots=True)
class RetainedExecution:
    """Sealed launch and workspace observations needed on subsequent metadata changes."""

    shell: str | None
    after_workspace_json: str
    launch_blocked: bool
    selection_verified: bool


@dataclass(frozen=True, slots=True)
class VerifiedValidationRecord:
    """A parsed result bound to verified artifact bytes and its exact dispatch.

    Only the evidence loader should publish this representation. Core consumers
    use its typed record; passive report dictionaries are serialization exports.
    """

    report_json: str
    expectation: ValidationEvidenceExpectation
    evidence: ValidationEvidence
    artifact_bytes: bytes
    retained: RetainedExecution | None = None
    archived_workspace_json: str | None = None
    ordinary_launch_blocked: bool = False
    record: ValidationRecord = field(init=False)

    def __post_init__(self) -> None:
        """Reject forged or inconsistent typed bindings before publication."""
        if not isinstance(self.expectation, ValidationEvidenceExpectation) or not isinstance(self.evidence, ValidationEvidence):
            msg = "verified validation requires typed record, expectation and evidence"
            raise TypeError(msg)
        document = parse_json_object(self.report_json)
        record = ValidationRecord.from_raw(document)
        if not isinstance(self.artifact_bytes, bytes) or digest_bytes(self.artifact_bytes) != record.artifact_digest:
            msg = "verified validation artifact bytes differ from the recorded digest"
            raise ValueError(msg)
        # Compilation adds an empty artifact list when the worker omitted it.
        sealed = {"artifacts": [], **canonical_worker_payload(self.artifact_bytes)}
        plan = self.expectation.validation_unit.doi_plan
        if plan is not None and sealed.get("failure_kind") == FailureKind.SOURCE:
            # The compiler downgrades unresolved lookups. Verify the same rows
            # before accepting that change, even for in-memory replacements.
            complete = replay_doi_lookup_complete({**document, **sealed}, plan)
            if document.get("doi_lookup_complete") is not complete:
                msg = "validation report differs from the bound DOI lookup result"
                raise ValueError(msg)
            if not complete:
                sealed["failure_kind"] = FailureKind.INCONCLUSIVE.value
        if digest_json(sealed) != digest_json(_payload_fields(document)):
            msg = "validation report differs from its canonical worker payload"
            raise ValueError(msg)
        if blockers := _validation_native_result_blockers(self.artifact_bytes, self.expectation, self.evidence):
            raise ValueError("validation native evidence failed verification: " + "; ".join(blockers))
        assessment = assess_validation_evidence(self.expectation, self.evidence)
        evidence, expectation = self.evidence, self.expectation
        if assessment.blockers or (
            record.node_id,
            record.evidence_id,
            record.payload.status.value,
            record.source_state,
            record.command_digest,
            record.environment_digest,
            record.artifact_digest,
        ) != (
            evidence.node_id,
            evidence.evidence_id,
            evidence.status,
            evidence.fingerprints.after,
            expectation.command_identity_digest,
            expectation.environment_digest,
            evidence.raw_result_digest,
        ):
            msg = "validation record differs from verified dispatch or execution evidence"
            raise ValueError(msg)
        if (
            record.contract_binding is not None
            and record.source_inputs is not None
            and not record.contract_binding.contract.matches_execution(
                repository_root=Path(record.source_inputs.repository_root),
                commands=expectation.validation_unit.commands,
                working_directories=expectation.validation_unit.working_directories,
            )
        ):
            msg = "validation contract does not match its dispatched execution"
            raise ValueError(msg)
        bind_validation_payload(record.payload, expectation.validation_unit)
        object.__setattr__(self, "record", record)

    def to_document(self) -> dict[str, object]:
        """Serialize passive report data without exposing mutable trusted state."""
        return _object(json.loads(self.report_json), "validation report")

    @property
    def blocked_before_start(self) -> bool:
        """A retained blocked attempt with no started command supports only launch recovery."""
        proven = self.retained.launch_blocked if self.retained is not None else self.ordinary_launch_blocked
        return proven and self.record.payload.status is ValidationStatus.BLOCKED

    def _completed_doi(self) -> bool:
        """Preserve a verified discrepancy as negative evidence, never as a pass."""
        record = self.record
        return (
            self.expectation.validation_unit.doi_plan is not None
            and not record.payload.limitations
            and not bool(record.payload.git_dependencies)
            and (
                record.payload.status == ValidationStatus.PASSED
                or (record.payload.status == ValidationStatus.FAILED and record.payload.failure_kind == FailureKind.SOURCE)
            )
            and record.doi_lookup_complete
        )

    def _staging_blockers(self) -> list[dict[str, str]]:
        """Never infer execution against the final index from a later observation of it."""
        fingerprints = self.evidence.fingerprints
        if (
            self.retained
            and not self.retained.selection_verified
            and any(item.kind == GitDependencyKind.INPUT_SELECTION for item in self.record.payload.git_dependencies or ())
        ):
            return [{"reason_code": "validation-selection-changed", "reason": "Execution did not prove the captured tracked/nonignored membership."}]
        if fingerprints.before == fingerprints.after:
            return []
        completed_doi = self._completed_doi()
        if not fingerprints.metadata_transitions or (self.record.payload.status != ValidationStatus.PASSED and not completed_doi):
            return [{"reason_code": "validation-retry", "reason": "Staging requires a verified pass or a completed DOI discrepancy."}]
        transition = fingerprints.metadata_transitions[-1]
        record = self.record
        if (
            not isinstance(transition, ExternalMetadataTransition)
            or transition.before.source_state != fingerprints.before
            or transition.after.source_state != fingerprints.after
            or transition.before.branch != transition.after.branch
            or transition.before.capture_mode == "staged"
            # The structured DOI plan binds the complete set of inputs without a worker Git declaration.
            or (record.payload.git_dependencies is None and not completed_doi)
            or any(dependency.kind != GitDependencyKind.INPUT_SELECTION for dependency in record.payload.git_dependencies or ())
            or (record.contract_binding and record.contract_binding.contract.git_inputs)
            or record.native_ci_heads
        ):
            return [
                {
                    "reason_code": "validation-git-input-changed",
                    "reason": "Validation crossed a branch change or lacks proof of source-only Git inputs across staging.",
                }
            ]
        if bool(record.payload.git_dependencies) and transition.before.repository_selection_paths != transition.after.repository_selection_paths:
            return [{"reason_code": "validation-selection-changed", "reason": "Tracked/nonignored membership changed during validation."}]
        return []

    def _doi_applicability(
        self,
        original: ReviewSourceSnapshot,
        target: ReviewSourceSnapshot,
        unit: ValidationUnit,
        observe_artifact: Callable[[ArtifactIdentity], tuple[str, str] | None],
    ) -> list[dict[str, str]]:
        """A completed Python check reads its exact bibliography, independent of Git staging."""
        plan = unit.doi_plan
        if plan is None or original.repository_root != target.repository_root or not self._completed_doi():
            return [{"reason_code": "validation-retry", "reason": "Only a completed source-bound DOI observation can survive staging."}]
        before = dict(original.repository_path_fingerprints)
        after = dict(target.repository_path_fingerprints)
        links = (*original.repository_symlink_paths, *target.repository_symlink_paths)
        for path in plan.request.inputs.paths:
            relative = path.relative_to(original.repository_root).as_posix()
            if relative not in before or before[relative] != after.get(relative) or _unproven_inputs(((relative, before[relative]),), links):
                return [{"reason_code": "validation-inputs-changed", "reason": "The bound DOI source changed."}]
        return self._artifact_reasons(observe_artifact)

    def _artifact_reasons(self, observe_artifact: Callable[[ArtifactIdentity], tuple[str, str] | None]) -> list[dict[str, str]]:
        """Compare the current artifacts with the same immutable identities for every validator."""
        return [
            {"reason_code": "validation-artifact-changed", "path": artifact.path, "reason": "Required artifact identity changed or is unavailable."}
            for artifact in self.record.payload.artifacts
            if observe_artifact(artifact) != (artifact.digest, artifact.digest_mode)
        ]

    def applicability_reasons(  # noqa: PLR0911 - distinct source, selection, Git and artifact applicability gates.
        self, target: ReviewSourceSnapshot, *, current_unit: ValidationUnit, observe_artifact: Callable[[ArtifactIdentity], tuple[str, str] | None]
    ) -> list[dict[str, str]]:
        """Check current applicability once, without parsing or executing again."""
        record = self.record
        if blockers := self._staging_blockers():
            return blockers
        if (validation_command_identity_digest(current_unit), validation_environment_digest(current_unit)) != (
            record.command_digest,
            record.environment_digest,
        ):
            return [
                {
                    "reason_code": "validation-execution-changed",
                    "reason": "Current command, directory, environment or artifact policy differs from the original execution.",
                }
            ]
        if any(head != target.head for head in record.native_ci_heads):
            return [{"reason_code": "native-exact-commit", "reason": "Hosted CI evidence attests to another exact commit."}]
        binding = record.contract_binding
        original = record.source_inputs
        if original is not None and current_unit.doi_plan is not None:
            return self._doi_applicability(original, target, current_unit, observe_artifact)
        if original is None or binding is None:
            return [
                {"reason_code": "validation-contract-unavailable", "reason": "Reuse requires a repository-owned contract and complete original source inputs."}
            ]
        contract = binding.contract
        if record.payload.limitations or record.payload.status not in {ValidationStatus.PASSED, ValidationStatus.FAILED}:
            return [{"reason_code": "validation-policy", "reason": "Incomplete evidence follows the existing bounded retry policy."}]
        if record.payload.status == ValidationStatus.FAILED and (record.payload.failure_kind != FailureKind.SOURCE or not contract.deterministic):
            return [{"reason_code": "validation-retry", "reason": "Only deterministic contracted source failures are reusable negative evidence."}]
        original_inputs = contract.selected_inputs(original)
        target_inputs = contract.selected_inputs(target)
        if original.repository_root != target.repository_root or original_inputs != target_inputs:
            return [{"reason_code": "validation-inputs-changed", "reason": "Contracted Git input objects, modes, or selection membership changed."}]
        if _unproven_inputs(original_inputs, (*original.repository_symlink_paths, *target.repository_symlink_paths)):
            return [{"reason_code": "validation-inputs-unproven", "reason": "Selected submodule or symlink traversal inputs are not completely proved."}]
        reasons = self._git_input_reasons(original, target, set(contract.git_inputs))
        reasons.extend(self._artifact_reasons(observe_artifact))
        return reasons

    def _git_input_reasons(self, original: ReviewSourceSnapshot, target: ReviewSourceSnapshot, dependencies: set[ContractGitInput]) -> list[dict[str, str]]:
        """Evaluate the declared Git inputs after checking source applicability."""
        for dependency in self.record.payload.git_dependencies or ():
            if dependency.kind == GitDependencyKind.INPUT_SELECTION:
                if original.repository_selection_paths != target.repository_selection_paths:
                    return [{"reason_code": "validation-selection-changed", "reason": "Tracked/nonignored worktree selection changed or is unproven."}]
                continue
            if dependency.kind == GitDependencyKind.SOURCE_DISCOVERY:
                dependencies.update((ContractGitInput.INDEX, ContractGitInput.HEAD))
                continue
            dependencies.add(
                ContractGitInput.INDEX
                if dependency.kind in {GitDependencyKind.INDEX, GitDependencyKind.SOURCE_DISCOVERY}
                else ContractGitInput(dependency.kind.value)
            )
        observed = {
            ContractGitInput.INDEX: (original.index_fingerprint, target.index_fingerprint),
            ContractGitInput.HEAD: (original.head, target.head),
            ContractGitInput.HISTORY: (original.source_state, target.source_state),
            ContractGitInput.COMPARISON: ((original.base_ref, original.merge_base), (target.base_ref, target.merge_base)),
        }
        # Ref-dependent history cannot be established by an unchanged HEAD alone.
        return [
            {"reason_code": "validation-git-input-changed", "reason": f"Declared {kind.value} input changed."}
            for kind in dependencies
            if observed[kind][0] != observed[kind][1]
        ]

    def historical_source_gate(self, target: ReviewSourceSnapshot) -> bool:
        """Retain a passed scheduling gate without certifying formal metadata reuse."""
        record, origin = self.record, self.record.source_inputs
        if (
            origin is None
            or self._staging_blockers()
            or record.contract_binding is not None
            or record.payload.git_dependencies is None
            or any(dependency.kind != GitDependencyKind.INPUT_SELECTION for dependency in record.payload.git_dependencies)
            or record.payload.limitations
            or record.payload.status != ValidationStatus.PASSED
        ):
            return False
        if Path(target.repository_root, CONTRACT_PATH).exists() or record.native_ci_heads:
            return False
        fields = (
            "repository_root",
            "capture_mode",
            "head",
            "base_ref",
            "merge_base",
            "requested_paths",
            "captured_scope_paths",
            "repository_path_fingerprints",
            "repository_symlink_paths",
        )
        if record.payload.git_dependencies and (origin.repository_selection_paths != target.repository_selection_paths):
            return False
        return all(getattr(origin, key) == getattr(target, key) for key in fields) and not _unproven_inputs(
            origin.repository_path_fingerprints, origin.repository_symlink_paths
        )


def _unproven_inputs(inputs: tuple[tuple[str, str], ...], symlink_paths: tuple[str, ...]) -> bool:
    """Detect submodule identities and inputs reached through captured symlinks."""
    return any(identity.startswith("submodule:") or any(path == link or path.startswith(link + "/") for link in symlink_paths) for path, identity in inputs)


def bind_validation_payload(payload: ValidationPayload, unit: ValidationUnit) -> None:
    """Prove available dispatch constraints before any worker payload write."""
    pairs = tuple((execution.command, execution.working_directory) for execution in payload.executions)
    expected = tuple(zip(unit.execution_ids, unit.working_directories, strict=True))
    if payload.status in {ValidationStatus.PASSED, ValidationStatus.FAILED} and pairs != expected:
        msg = "validation executions require exact dispatched commands and working directories"
        raise ValueError(msg)
    if payload.status == ValidationStatus.BLOCKED and pairs != expected[: len(pairs)]:
        msg = "blocked validation executions must be an ordered dispatch prefix of exact command/directory pairs"
        raise ValueError(msg)
    if unit.dependency_policy == "stop-on-failure":
        stopping_index = next(
            (index for index, execution in enumerate(payload.executions) if isinstance(execution.outcome, (FailedExecution, BlockedExecution))), None
        )
        if stopping_index is not None and any(not isinstance(execution.outcome, NotRunExecution) for execution in payload.executions[stopping_index + 1 :]):
            msg = "stop-on-failure validation must record subsequent commands as not-run"
            raise ValueError(msg)
    if unit.dependency_policy == "continue-independent" and any(isinstance(execution.outcome, NotRunExecution) for execution in payload.executions):
        msg = "continue-independent validation cannot skip dispatched command executions"
        raise ValueError(msg)
    approved = {artifact.path: artifact for artifact in unit.allowed_artifacts}
    if any(
        artifact.path not in approved
        or (artifact.kind, artifact.repository_status) != (approved[artifact.path].kind, approved[artifact.path].repository_status)
        for artifact in payload.artifacts
    ):
        msg = "validation reported artifacts must match permitted roots, kinds and repository status"
        raise ValueError(msg)
    invalid_references = sorted({path for execution in payload.executions for path in execution.artifact_paths if path not in approved})
    if invalid_references:
        msg = f"validation execution artifact references must name permitted roots: {sorted(approved)!r}; invalid references: {invalid_references!r}"
        raise ValueError(msg)


def _require_disposition(status: ValidationStatus, executions: tuple[ValidationExecution, ...], limitations: tuple[str, ...]) -> None:
    """Require validation status to agree with the executions and any reported limitations."""
    if status == ValidationStatus.PASSED and (not executions or any(not isinstance(item.outcome, PassedExecution) for item in executions)):
        msg = "passed validation requires passed executions"
        raise ValueError(msg)
    if status == ValidationStatus.FAILED and not any(isinstance(item.outcome, FailedExecution) for item in executions):
        msg = "failed validation requires a failed execution"
        raise ValueError(msg)
    if status == ValidationStatus.BLOCKED and not limitations:
        msg = "blocked validation requires a limitation"
        raise ValueError(msg)


def _shell_arguments(words: tuple[str, ...]) -> tuple[str, ...]:
    """Remove shell-managed redirects before locating the inline program."""
    arguments: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in {";", "&&", "||", "|", "&", ")"}:
            break
        if word in {"<", ">", ">>", "<>", ">|", "<&", ">&", "&>", "&>>", "<<<"}:
            if arguments and arguments[-1].isascii() and arguments[-1].isdigit():
                arguments.pop()
            index += 1
            # A substitution may split a single redirect target into several
            # tokens, even when the first token starts with a literal path.
            if index >= len(words) or words[index] in {"(", "$"} or "`" in words[index] or words[index + 1 : index + 2] == ("(",):
                msg = "ambiguous shell redirection"
                raise ValueError(msg)
        elif word and not word.strip(";&|()<>") and set(word).intersection("<>"):
            msg = "unsupported shell redirection"
            raise ValueError(msg)
        else:
            arguments.append(word)
        index += 1
    return tuple(word.replace("\0", "") for word in arguments)


def _shell_command_string(shell: str, arguments: tuple[str, ...]) -> str | None:
    """Find the inline command among invocation options, before script arguments."""
    command_mode = False
    index = 0
    while index < len(arguments):
        option = arguments[index]
        index += 1
        if option in {"-", "--"}:
            break
        if not option.startswith(("-", "+")):
            return option if command_mode else None
        if option.startswith("--"):
            index += option in {"--rcfile", "--init-file", "--emulate"}
            continue
        flags = option[1:]
        if shell in {"ksh", "zsh"} and "o" in flags:
            # These shells allow the option name to follow 'o' in the same word.
            flags, _, attached = flags.partition("o")
            if not attached and not (shell == "ksh" and index < len(arguments) and arguments[index].startswith(("-", "+"))):
                index += 1
        else:
            # Bash processes the complete option group, consuming a separate
            # operand for each o/O even when c also occurs in that group.
            index += flags.count("o") + (flags.count("O") if shell in {"bash", "sh"} else 0)
        command_mode |= "c" in flags
    return arguments[index] if command_mode and index < len(arguments) else None


def _shell_continuation(command: str, index: int, quote: str, ignored: set[int]) -> bool:
    """Mark consumed escapes. Only a line continuation preserves the prior word boundary."""
    if command.startswith("\n", index):
        ignored.update((index - 1, index))
        return True
    # POSIX shlex retains these backslashes inside double quotes.
    if quote == '"' and command.startswith(("$", "`"), index):
        ignored.add(index - 1)
    return False


def _shell_substitutions(command: str) -> tuple[list[str], str] | None:
    """Retain executable substitutions and prepare the words passed to a nested shell."""
    bodies: list[str] = []
    ignored: set[int] = set()
    # shlex removes quotes and escapes. Mark those operands until operators
    # have been classified. NUL cannot occur in an executable argument.
    marked = list(command)
    # Restore the enclosing quote after each nested command or subshell.
    stack: list[tuple[str, str, int]] = []
    quote = ""
    index = 0
    word_start = True
    while index < len(command):
        char = command[index]
        index += 1
        if char == "#" and word_start and not quote:
            # Discard the comment in both passes. The next line can still execute.
            end = command.find("\n", index)
            end = len(command) if end < 0 else end
            ignored.update(range(index - 1, end))
            index = end
            continue
        if char == "\\" and quote != "'":
            marked[index - 1] = "\0" + char
            word_start = _shell_continuation(command, index, quote, ignored) and word_start
            index += 1
            continue
        word_start = not quote and char in " \t\n;&|<>("
        if char in {"'", '"'} and quote in {"", char}:
            marked[index - 1] = "\0" + char
            quote = "" if quote else char
        elif quote != "'":
            if not quote and stack and char == stack[-1][0]:
                _, quote, start = stack.pop()
                if not stack:
                    bodies.append(command[start : index - 1])
            elif char == "`" or (char == "$" and command.startswith("(", index)):
                index += int(char == "$")
                stack.append(("`" if char == "`" else ")", quote, index))
                quote = ""
                word_start = True
            elif stack and not quote and char == "(":
                stack.append((")", quote, index))
    return None if stack or "\0" in command else (bodies, "".join(char for i, char in enumerate(marked) if i not in ignored))


def _shell_words(command: str) -> tuple[str, ...]:
    """Tokenize the prepared command, retaining markers on quoted operands."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return tuple(lexer)


def _command_requires_git_declaration(command: str) -> bool:
    """Classify shell words, including the command supplied to a POSIX shell's -c."""
    scripts = [command]
    while scripts:
        command_text = scripts.pop()
        parsed = _shell_substitutions(command_text)
        if parsed is None:
            return True
        substitutions, prepared = parsed
        scripts.extend(substitutions)
        try:
            words = _shell_words(prepared)
        except ValueError:
            return True
        for index, token in enumerate(words):
            word = token.replace("\0", "")
            executable = word.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            if word == "HEAD" or executable == "git" or re.match(r"GIT_[A-Za-z0-9_]*=", word):
                return True
            if executable in {"sh", "bash", "dash", "ksh", "zsh"}:
                try:
                    script = _shell_command_string(executable, _shell_arguments(words[index + 1 :]))
                except ValueError:
                    return True
                if script is not None:
                    scripts.append(script)
    return False


def _require_git_dependencies(executions: tuple[ValidationExecution, ...], dependencies: tuple[GitDependency, ...] | None) -> None:
    """Check that declared Git dependencies account for the Git commands actually executed."""
    from review_graph_git import _source_discovery_command  # noqa: PLC0415 - same standard Git declaration policy as audits.

    if dependencies is None:
        return
    # The graph reserves digest-only ledger keys for structured operations.
    # They have no process invocation to classify or Git command to declare.
    commands = {execution.command for execution in executions if not SHA256_DIGEST_RE.fullmatch(execution.command)}
    declared: set[str] = set()
    for dependency in dependencies:
        if dependency.command is not None:
            if dependency.command not in commands:
                msg = f"validation Git dependency names an unknown executed command: {dependency.command!r}; copy an exact executions[].command"
                raise ValueError(msg)
            if dependency.command in declared:
                msg = (
                    f"validation Git dependency has a duplicate command binding: {dependency.command!r}; "
                    "bind one dependency to the command and omit command on additional unit-wide dependencies, "
                    "for example command-bound head plus command-less index; correct metadata without rerunning commands"
                )
                raise ValueError(msg)
            declared.add(dependency.command)
        if dependency.kind == GitDependencyKind.SOURCE_DISCOVERY and (dependency.command is None or not _source_discovery_command(dependency.command)):
            msg = "validation source discovery requires a plain local Git diff"
            raise ValueError(msg)
        if dependency.kind == GitDependencyKind.INPUT_SELECTION and dependency.command is not None and _command_requires_git_declaration(dependency.command):
            words = shlex.split(dependency.command)
            if len(words) != 6 or words[:2] != ["git", "ls-files"] or set(words[2:]) != {"--cached", "--others", "--exclude-standard", "-z"}:
                msg = (
                    "input-selection supports only plain git ls-files --cached --others --exclude-standard -z; staged blobs, HEAD and history stay conservative"
                )
                raise ValueError(msg)
    if any(_command_requires_git_declaration(command) and command not in declared for command in commands):
        msg = "source-only validation cannot execute an unclassified Git command"
        raise ValueError(msg)
