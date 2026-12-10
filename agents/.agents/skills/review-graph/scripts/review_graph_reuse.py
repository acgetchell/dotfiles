"""Content-bound capture identities and immutable audit reuse transitions."""

import base64
import re
from dataclasses import InitVar, asdict, dataclass, field as dataclass_field, fields
from pathlib import PurePath, PurePosixPath
from typing import Any, Literal, override

from research_repo_tools.evidence import sha256
from review_graph_artifact_read import ArtifactRead  # noqa: TC002 - serialized dataclass annotations remain available at runtime.
from review_graph_discovery import SourceDiscovery  # noqa: TC002 - keep saved dataclass annotations available for runtime consumers.
from review_graph_git_objects import CaptureMode, GitPathIdentity, git_object_id, source_tree_id
from review_graph_integrity import canonical_json, changed_identity_keys
from review_graph_read_provenance import verify_runtime_inputs
from review_graph_results import EvaluationBoundaryError, RejectionKind

SNAPSHOT_FORMAT = "review-graph-path-snapshot-v4"
WORKTREE_SELECTION_ALGORITHM = "git-ls-files-cached-others-exclude-standard-v1"


class ReuseInputError(ValueError):
    """Concrete read blockers retained in whole-audit and partition receipts."""

    def __init__(self, rejected_inputs: list[dict[str, str]]) -> None:
        """Name every unproved input and the required owning-audit action."""
        self.rejected_inputs = rejected_inputs
        detail = "; ".join(f"{item['classification']}: {item['path']}" for item in rejected_inputs)
        super().__init__(f"audit reuse input proof failed ({detail}); the owning audit needs fresh inspection")


def regular_file_fingerprint(path: str, content: bytes, *, executable: bool = False, algorithm: str = "sha1") -> str:
    """Reconstruct the captured native Git blob identity from retained bytes."""
    if not _repository_path(path):
        msg = "regular file identity requires a portable repository path"
        raise ValueError(msg)
    return GitPathIdentity(algorithm, "100755" if executable else "100644", git_object_id("blob", content, algorithm)).serialize()


def _repository_path(path: str) -> bool:
    """Check for a normalized repository-relative POSIX path without traversal components or NUL bytes."""
    return (
        bool(path)
        and "\0" not in path
        and not path.startswith("/")
        and "\\" not in path
        and PurePosixPath(path).as_posix() == path
        and not {"..", "."} & set(path.split("/"))
    )


def repository_relative_read_path(path: str, root: PurePath | None) -> str:
    """Use the capture's spelling for absolute reads inside its repository."""
    candidate = PurePosixPath(path)
    if root is not None and candidate.is_absolute() and candidate.is_relative_to(root):
        return candidate.relative_to(root).as_posix()
    return path


def _text_tuple(value: object) -> bool:
    """Recognize immutable text inventories, including the empty tuple."""
    return isinstance(value, tuple) and all(isinstance(entry, str) for entry in value)


@dataclass(frozen=True)
class ReviewSourceSnapshot:
    """A capture whose repository fingerprint commits to its path identities."""

    repository_state_format: str
    repository_root: str
    capture_mode: CaptureMode
    head: str
    branch: str | None
    base_ref: str | None
    merge_base: str | None
    requested_paths: tuple[str, ...]
    captured_scope_paths: tuple[str, ...]
    scope_fingerprint: str
    captured_worktree_fingerprint: str
    repository_state_fingerprint: str = dataclass_field(init=False)
    index_fingerprint: str
    repository_path_fingerprints: tuple[tuple[str, str], ...]
    repository_symlink_paths: tuple[str, ...]
    repository_selection_paths: tuple[str, ...]
    expected_fingerprint: InitVar[str | None] = dataclass_field(default=None, kw_only=True)

    def __post_init__(self, expected_fingerprint: str | None) -> None:
        """Admit immutable capture facts and derive their fingerprint together."""
        object.__setattr__(self, "capture_mode", CaptureMode(self.capture_mode))
        if self.repository_state_format != SNAPSHOT_FORMAT:
            msg = "audit reuse requires a content-bound v4 source snapshot; recapture required"
            raise ValueError(msg)

        if self.capture_mode is CaptureMode.STAGED and not isinstance(self, StagedIndexSnapshot):
            msg = "staged source snapshot requires retained index bytes"
            raise ValueError(msg)
        text_fields = (
            self.repository_state_format,
            self.repository_root,
            self.head,
            self.scope_fingerprint,
            self.captured_worktree_fingerprint,
            self.index_fingerprint,
        )
        if not _text_tuple(text_fields + tuple(value for value in (self.branch, self.base_ref, self.merge_base) if value is not None)):
            msg = "source snapshot identities require text fields"
            raise ValueError(msg)
        for inventory in (self.requested_paths, self.captured_scope_paths, self.repository_selection_paths, self.repository_symlink_paths):
            if not _text_tuple(inventory):
                msg = "source snapshot requires immutable path inventories"
                raise ValueError(msg)
        if not isinstance(self.repository_path_fingerprints, tuple) or any(
            not _text_tuple(pair) or len(pair) != 2 for pair in self.repository_path_fingerprints
        ):
            msg = "source snapshot requires immutable repository path/digest pairs"
            raise ValueError(msg)
        object.__setattr__(self, "repository_state_fingerprint", snapshot_fingerprint({f.name: getattr(self, f.name) for f in fields(self) if f.init}))
        if expected_fingerprint is not None and expected_fingerprint != self.repository_state_fingerprint:
            msg = "source snapshot path identities do not match its repository fingerprint"
            raise ValueError(msg)
        self.verify()

    @property
    def source_state(self) -> tuple[str, str, str]:
        """Return the same source triple used by review evidence."""
        return self.scope_fingerprint, self.captured_worktree_fingerprint, self.repository_state_fingerprint

    @property
    def boundary(self) -> tuple[object, ...]:
        """Return identities that a source-only repair must preserve."""
        return self.repository_root, self.capture_mode, self.head, self.branch, self.base_ref, self.merge_base, self.requested_paths, self.index_fingerprint

    @property
    def git_tree_id(self) -> str | None:
        """Identify captured current source independently of branch/index metadata."""
        if any(path.startswith(link + "/") for path, _identity in self.repository_path_fingerprints for link in self.repository_symlink_paths):
            return None  # A tracked path reached through a symlink has no native Git tree representation.
        return source_tree_id(self.repository_path_fingerprints)

    def verify(self) -> None:
        """Reject unsupported or internally inconsistent capture identities."""
        paths = tuple(path for path, _ in self.repository_path_fingerprints)
        path_set = set(paths)
        if paths != tuple(sorted(path_set)) or any(not _repository_path(path) for path in paths):
            msg = "source snapshot requires unique sorted canonical repository paths"
            raise ValueError(msg)
        hashes = (*self.source_state, self.index_fingerprint)
        if any(re.fullmatch(r"[0-9a-f]{64}", digest) is None for digest in hashes):
            msg = "source snapshot requires SHA-256 identities"
            raise ValueError(msg)
        self._verify_inventories(path_set)
        for _path, identity in self.repository_path_fingerprints:
            if identity == "absent" or re.fullmatch(r"submodule:[0-9a-f]{64}", identity):
                continue
            try:
                GitPathIdentity.parse(identity)
            except ValueError as error:
                msg = "source snapshot contains an unsupported Git path identity"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg) from error

    def _verify_inventories(self, path_set: set[str]) -> None:
        """Distinguish missing scope evidence from invalid inventory declarations."""
        inventories = (("scope", self.captured_scope_paths), ("selection", self.repository_selection_paths), ("symlinks", self.repository_symlink_paths))
        for label, inventory in inventories:
            msg = f"source snapshot {label} requires unique sorted captured repository paths"
            if inventory != tuple(sorted(set(inventory))) or any(not _repository_path(path) for path in inventory):
                raise ValueError(msg)
            if not path_set.issuperset(inventory):
                if label == "scope":
                    raise EvaluationBoundaryError(RejectionKind.MISSING_EVIDENCE, msg)
                raise ValueError(msg)


@dataclass(frozen=True)
class StagedIndexSnapshot(ReviewSourceSnapshot):
    """Retain the exact stage records already bound by the capture's index digest."""

    staged_index_base64: str = ""

    @override
    def __post_init__(self, expected_fingerprint: str | None) -> None:
        """Keep retained index records bound to a staged selection across replacements."""
        if self.capture_mode != CaptureMode.STAGED or not isinstance(self.staged_index_base64, str):
            msg = "retained index requires a staged selection and base64-encoded stage records"
            raise ValueError(msg)
        super().__post_init__(expected_fingerprint)

    def retained_index(self) -> bytes:
        """Return the captured index bytes after verifying their digest."""
        entries = base64.b64decode(self.staged_index_base64, validate=True)
        if sha256(entries) != self.index_fingerprint:
            msg = "retained index differs from the staged capture"
            raise ValueError(msg)
        return entries

    @override
    def verify(self) -> None:
        """Verify the source snapshot and the digest of the retained stage records."""
        super().verify()
        self.retained_index()


def snapshot_fingerprint(raw: dict[str, Any]) -> str:
    """Hash the capture identity fields, independent of additional manifest metadata."""
    cls = StagedIndexSnapshot if "staged_index_base64" in raw else ReviewSourceSnapshot
    identity = {f.name: raw.get(f.name) for f in fields(cls) if f.init}
    pairs = raw["repository_path_fingerprints"]
    identity["repository_path_fingerprints"] = sorted(pairs.items() if isinstance(pairs, dict) else pairs)
    return sha256(canonical_json(identity).encode("utf-8"))


def source_snapshot(raw: dict[str, Any]) -> ReviewSourceSnapshot:
    """Parse a capture manifest or serialized snapshot without coercing values."""
    fingerprint = raw.get("repository_state_fingerprint")
    if not isinstance(fingerprint, str):
        msg = "source snapshot repository_state_fingerprint must be a string"
        raise ValueError(msg)  # noqa: TRY004 - malformed retained captures use the snapshot parser's error contract.
    return snapshot_from_observations(raw, expected_fingerprint=fingerprint)


def snapshot_from_observations(raw: dict[str, Any], *, expected_fingerprint: str | None = None) -> ReviewSourceSnapshot:
    """Build a fresh observation, reconciling the retained digest when restoring one."""
    values = dict(raw)
    for field in ("requested_paths", "captured_scope_paths", "repository_symlink_paths", "repository_selection_paths"):
        value = values.get(field)
        if not isinstance(value, (list, tuple)) or any(not isinstance(path, str) for path in value):
            msg = f"source snapshot {field} must contain strings; recapture required"
            raise ValueError(msg)
        values[field] = tuple(value)
    identities = values.get("repository_path_fingerprints")
    pairs = tuple(identities.items()) if isinstance(identities, dict) else identities
    if not isinstance(pairs, (list, tuple)) or any(
        not isinstance(pair, (list, tuple)) or len(pair) != 2 or any(not isinstance(value, str) for value in pair) for pair in pairs
    ):
        msg = "source snapshot repository_path_fingerprints requires path/digest pairs"
        raise ValueError(msg)
    values["repository_path_fingerprints"] = tuple(sorted(tuple(pair) for pair in pairs))
    for f in fields(ReviewSourceSnapshot):
        if not f.init or f.name in {
            "requested_paths",
            "captured_scope_paths",
            "repository_path_fingerprints",
            "repository_symlink_paths",
            "repository_selection_paths",
        }:
            continue
        value = values.get(f.name)
        if not isinstance(value, str) and not (f.name in {"base_ref", "merge_base", "branch"} and value is None):
            msg = f"source snapshot {f.name} must be a string"
            raise ValueError(msg)
        values[f.name] = value
    if values["capture_mode"] == "staged" and "staged_index_base64" not in values:
        msg = "staged source snapshot requires retained index bytes; recapture required"
        raise ValueError(msg)
    constructor = StagedIndexSnapshot if "staged_index_base64" in values else ReviewSourceSnapshot
    return constructor(expected_fingerprint=expected_fingerprint, **{f.name: values[f.name] for f in fields(constructor) if f.init})


@dataclass(frozen=True)
class AuditInputIdentity:
    """Compiler-bound ownership, inspected dependencies, and loaded instructions."""

    owned_paths: tuple[str, ...]
    inspected_paths: tuple[str, ...]
    nearby_contract_owners: tuple[str, ...]
    instruction_digests: tuple[tuple[str, str], ...]
    retained_inputs: tuple[tuple[str, str], ...] = ()
    runtime_inputs: tuple[tuple[str, str], ...] = ()
    protocol_commands: tuple[str, ...] = ()
    command_read_paths: tuple[str, ...] = ()
    inherited_paths: tuple[str, ...] = ()
    inherited_dependency_paths: tuple[str, ...] = ()
    source_discoveries: tuple[SourceDiscovery, ...] = ()
    artifact_reads: tuple[ArtifactRead, ...] = ()

    def verify_discoveries(self, origin: ReviewSourceSnapshot, target: ReviewSourceSnapshot) -> None:
        """Keep every captured selection dependency unchanged across reuse."""
        for discovery in self.source_discoveries:
            discovery.verify_reuse(origin, target)
        for proof in self.artifact_reads:
            proof.verify_source(origin)
            proof.verify_source(target)


def audit_inputs_document(inputs: AuditInputIdentity) -> dict[str, Any]:
    """Include retained text dependencies only when present."""
    document = asdict(inputs)
    if not inputs.retained_inputs:
        document.pop("retained_inputs")
    for field in (
        "runtime_inputs",
        "protocol_commands",
        "command_read_paths",
        "inherited_paths",
        "inherited_dependency_paths",
        "source_discoveries",
        "artifact_reads",
    ):
        if not getattr(inputs, field):
            document.pop(field)
    return document


@dataclass(frozen=True)
class _TransitionEndpoints:
    """Shared captures; variant-specific verification belongs to the closed sum."""

    before: ReviewSourceSnapshot
    after: ReviewSourceSnapshot


@dataclass(frozen=True)
class ExternalMetadataTransition(_TransitionEndpoints):
    """Observed external staging, retaining both complete captures unchanged."""

    def verify(self) -> None:
        """Permit branch/index metadata changes with identical source and comparison."""
        self.before.verify()
        self.after.verify()
        before, after = asdict(self.before), asdict(self.after)
        for field in ("branch", "index_fingerprint", "repository_state_fingerprint"):
            before.pop(field)
            after.pop(field)
        # These retained bytes are an observation of index_fingerprint itself.
        before.pop("staged_index_base64", None)
        after.pop("staged_index_base64", None)
        if self.before.capture_mode == "branch":
            removed = set(self.before.repository_selection_paths) - set(self.after.repository_selection_paths)
            missing = {path for path, identity in self.before.repository_path_fingerprints if identity == "absent"}
            if (
                removed
                and removed <= missing.intersection(self.before.captured_scope_paths)
                and self.before.index_fingerprint != self.after.index_fingerprint
                and self.before.branch == self.after.branch
            ):
                before["repository_selection_paths"] = tuple(path for path in self.before.repository_selection_paths if path not in removed)
        if before != after or (self.before.branch, self.before.index_fingerprint) == (self.after.branch, self.after.index_fingerprint):
            msg = "external metadata transition must change only the index or branch, preserving all content, modes, scope, instructions, HEAD, and base"
            raise ValueError(msg)


@dataclass(frozen=True)
class ScopedSourceChange(_TransitionEndpoints):
    """Two observed content states within a stable review scope."""

    def _verify_source_change(self, *, preserve_index: bool) -> tuple[str, ...]:
        """Verify both snapshots and return sorted captured changes, optionally requiring the index to match."""
        self.before.verify()
        self.after.verify()
        stable = ("repository_root", "capture_mode", "head", "branch", "base_ref", "merge_base", "requested_paths", "captured_scope_paths")
        changed_fields = [field for field in (*stable, "repository_selection_paths") if getattr(self.before, field) != getattr(self.after, field)]
        if preserve_index and self.before.index_fingerprint != self.after.index_fingerprint:
            changed_fields.append("index_fingerprint")
        if changed_fields:
            msg = "external source continuation requires unchanged Git and review selection; replan changed inputs: " + ", ".join(changed_fields)
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        before, after = dict(self.before.repository_path_fingerprints), dict(self.after.repository_path_fingerprints)
        changed = changed_identity_keys(before, after)
        if not changed or not changed <= set(self.before.captured_scope_paths):
            msg = "external source continuation requires changed content entirely inside the captured scope"
            raise ValueError(msg)
        return tuple(sorted(changed))

    def _verify_regular_changes(self, changed: tuple[str, ...]) -> None:
        """Require proven ordinary file identities on each side of a limited verification."""
        before, after = dict(self.before.repository_path_fingerprints), dict(self.after.repository_path_fingerprints)
        if (
            self.before.capture_mode not in {"baseline", "worktree", "branch"}
            or before.keys() != after.keys()
            or self.before.repository_symlink_paths != self.after.repository_symlink_paths
        ):
            msg = "staged external source continuation requires unchanged path inventory and proven non-staged selection"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        symlinks = set(self.before.repository_symlink_paths)
        for path in changed:
            candidate = PurePosixPath(path)
            if any(part.as_posix() in symlinks for part in (candidate, *candidate.parents)):
                msg = f"source verification cannot reconcile changes through symlinks: {path}"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
            if candidate.name == "AGENTS.md":
                msg = f"staged external source continuation cannot reconcile changed repository instructions: {path}"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
            identities = (before[path], after[path])
            if any(not identity.startswith("git:") for identity in identities):
                msg = "staged external source continuation requires native Git blob identities at both endpoints"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
            old, new = (GitPathIdentity.parse(identity) for identity in identities)
            if old.mode not in {"100644", "100755"} or old.mode != new.mode:
                msg = f"staged external source continuation cannot reconcile file type or mode changes: {path}"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


@dataclass(frozen=True)
class ExternalSourceTransition(ScopedSourceChange):
    """Attributed content edits within an existing review boundary, without agent repairs."""

    external_source_actor: str
    external_source_attribution: str

    def verify(self) -> None:
        """Preserve Git, selection and scope while exposing actual content deltas."""
        _external_source_text(self.external_source_actor)
        _external_source_text(self.external_source_attribution)
        self._verify_source_change(preserve_index=True)


@dataclass(frozen=True)
class StagedExternalSourceTransition(ExternalSourceTransition):
    """Attributed maintainer edits and staging between two actual captures."""

    external_staging_attribution: str

    @override
    def verify(self) -> None:
        """Derive source and index deltas without inventing an intermediate state."""
        _external_source_text(self.external_source_actor)
        _external_source_text(self.external_source_attribution)
        changed = self._verify_source_change(preserve_index=False)
        _external_source_text(self.external_staging_attribution)
        if self.before.index_fingerprint == self.after.index_fingerprint:
            msg = "external staging attribution requires an observed index change; use the source-only continuation"
            raise ValueError(msg)
        self._verify_regular_changes(changed)


@dataclass(frozen=True)
class PostHandoffVerification(ScopedSourceChange):
    """An explicit request to verify edits already made after a routine review."""

    verification_request: str
    post_handoff_changes: str
    staging_attribution: str | None = None
    maintainer_reported_ci: str | None = None

    def verify(self) -> None:
        """Prove the scope and preserve the sequence without granting a repair epoch."""
        for value in (self.verification_request, self.post_handoff_changes, self.staging_attribution, self.maintainer_reported_ci):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                msg = "post-handoff verification requires substantive descriptions"
                raise ValueError(msg)
        if not self.verification_request or not self.post_handoff_changes:
            msg = "post-handoff verification requires the explicit request and the earlier change description"
            raise ValueError(msg)
        if (self.before.index_fingerprint != self.after.index_fingerprint) != (self.staging_attribution is not None):
            msg = "post-handoff staging attribution must match the observed index change"
            raise ValueError(msg)
        self._verify_regular_changes(self._verify_source_change(preserve_index=False))


@dataclass(frozen=True)
class ObservedSourceTransition(_TransitionEndpoints):
    """Actual source-only endpoints already bound by a prior audit reuse proof."""

    observed_source_only: Literal[True] = dataclass_field(default=True, init=False)

    def verify(self) -> None:
        """Bridge saved source captures without inventing attribution or Git history."""
        self.before.verify()
        self.after.verify()
        if (
            self.before.capture_mode not in {"baseline", "worktree", "branch"}
            or self.before.boundary != self.after.boundary
            or self.before.captured_scope_paths != self.after.captured_scope_paths
            or self.before.repository_selection_paths != self.after.repository_selection_paths
        ):
            msg = "observed source bridge requires unchanged Git, scope and proven selection"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        before, after = dict(self.before.repository_path_fingerprints), dict(self.after.repository_path_fingerprints)
        changed = changed_identity_keys(before, after)
        if not changed or not changed <= set(self.before.captured_scope_paths):
            msg = "observed source bridge requires changed content entirely inside the saved scope"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


@dataclass(frozen=True)
class InterleavedRepairTransition(_TransitionEndpoints):
    """Two real captures around an attributed repair and interleaved staging."""

    repair_epoch: int
    repair_paths: tuple[str, ...]
    repair_attribution: str
    staging_attribution: str

    def verify(self) -> None:
        """Prove the bounded endpoint delta without claiming an intermediate state."""
        self.before.verify()
        self.after.verify()
        if type(self.repair_epoch) is not int or self.repair_epoch < 1:
            msg = "interleaved repair requires a positive repair_epoch"
            raise ValueError(msg)
        _repair_attribution(self.repair_attribution)
        _repair_attribution(self.staging_attribution)
        stable = ("repository_root", "capture_mode", "head", "branch", "base_ref", "merge_base", "requested_paths", "captured_scope_paths")
        if (
            self.before.capture_mode not in {"baseline", "worktree", "branch"}
            or any(getattr(self.before, field) != getattr(self.after, field) for field in stable)
            or self.before.repository_selection_paths != self.after.repository_selection_paths
        ):
            msg = "interleaved repair requires unchanged HEAD, base, branch, capture mode, scope and proven selection"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        if self.before.index_fingerprint == self.after.index_fingerprint:
            msg = "interleaved repair requires an observed index change; use the ordinary repair continuation"
            raise ValueError(msg)
        before, after = dict(self.before.repository_path_fingerprints), dict(self.after.repository_path_fingerprints)
        changed = tuple(sorted(changed_identity_keys(before, after)))
        if not changed or changed != self.repair_paths or not set(changed) <= set(self.before.captured_scope_paths):
            msg = "interleaved repair requires exact attributed repair_paths entirely inside the unchanged scope"
            raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
        for path in changed:
            if PurePosixPath(path).name == "AGENTS.md":
                msg = "interleaved repair cannot reconcile changed repository instructions"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
            raw_identities = tuple(paths.get(path, "absent") for paths in (before, after))
            if any(not identity.startswith("git:") for identity in raw_identities):
                msg = "interleaved repair requires native Git blob identities at both repair endpoints"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)
            identities = [GitPathIdentity.parse(identity) for identity in raw_identities]
            if identities[0].mode not in {"100644", "100755"} or identities[0].mode != identities[1].mode:
                msg = "interleaved repair cannot reconcile file type or mode changes"
                raise EvaluationBoundaryError(RejectionKind.UNSUPPORTED_TRANSITION, msg)


@dataclass(frozen=True)
class AuthorizedGitContextTransition(_TransitionEndpoints):
    """An authorized externally performed commit/rebase with identical source."""

    git_context_authorization: str

    def verify(self) -> None:
        """Separate source equality from changed HEAD, branch and comparison state."""
        self.before.verify()
        self.after.verify()
        if "staged" in (self.before.capture_mode, self.after.capture_mode):
            msg = "authorized Git context handoff cannot preserve staged capture scopes; replan from the new capture"
            raise ValueError(msg)
        if not isinstance(self.git_context_authorization, str) or not self.git_context_authorization.strip():
            msg = "changed Git context requires explicit user authorization"
            raise ValueError(msg)
        before, after = self.before, self.after

        def identity(snapshot: ReviewSourceSnapshot) -> tuple[object, ...]:
            """Select the snapshot fields that must stay fixed across an authorized Git context change."""
            return (
                snapshot.repository_root,
                snapshot.capture_mode,
                snapshot.requested_paths,
                snapshot.captured_scope_paths,
                snapshot.base_ref,
                snapshot.merge_base,
                snapshot.git_tree_id,
                snapshot.repository_symlink_paths,
            )

        if before.git_tree_id is None or identity(before) != identity(after) or before.source_state == after.source_state:
            msg = (
                "authorized Git context handoff requires identical complete source tree, scope and comparison boundary; "
                "changed review scope/base requires replanning"
            )
            raise ValueError(msg)


@dataclass(frozen=True)
class CommitHandoffTransition(_TransitionEndpoints):
    """An authorized commit of reviewed bytes, with immutable reconciliation proof."""

    commit_handoff: dict[str, Any]

    def verify(self) -> None:
        """Verify the separate commit contract without relaxing index-only resumes."""
        from review_graph_commit import verify_commit_transition  # noqa: PLC0415 - avoid the snapshot type import cycle.

        self.before.verify()
        self.after.verify()
        verify_commit_transition(self)


type MetadataTransition = (
    ExternalMetadataTransition
    | ExternalSourceTransition
    | StagedExternalSourceTransition
    | PostHandoffVerification
    | ObservedSourceTransition
    | InterleavedRepairTransition
    | AuthorizedGitContextTransition
    | CommitHandoffTransition
)


def _external_source_text(raw: object) -> str:
    """Require nonblank attribution for an external source change and retain its original wording."""
    if not isinstance(raw, str) or not raw.strip():
        msg = "external source changes require an actor and explicit maintainer attribution"
        raise ValueError(msg)
    return raw


def _repair_attribution(raw: object) -> str:
    """Require nonblank attribution for an interleaved repair or staging action."""
    if not isinstance(raw, str) or not raw.strip():
        msg = "interleaved repair requires explicit repair and maintainer staging attribution"
        raise ValueError(msg)
    return raw


def _observed_source_transition(raw: dict[str, Any], before: ReviewSourceSnapshot, after: ReviewSourceSnapshot) -> ObservedSourceTransition:
    """Build a source-only bridge and reject fields that would attribute it to a different kind of transition."""
    if raw["observed_source_only"] is not True or any(
        field in raw
        for field in (
            "repair_epoch",
            "repair_paths",
            "repair_attribution",
            "staging_attribution",
            "external_source_actor",
            "external_source_attribution",
            "external_staging_attribution",
            "commit_handoff",
            "git_context_authorization",
        )
    ):
        msg = "observed source bridge cannot invent or combine transition attribution"
        raise ValueError(msg)
    return ObservedSourceTransition(before, after)


def _interleaved_transition(raw: dict[str, Any], before: ReviewSourceSnapshot, after: ReviewSourceSnapshot) -> InterleavedRepairTransition:
    """Parse the repair epoch, affected paths, and separate repair and staging attributions."""
    if any(
        field in raw
        for field in ("external_source_actor", "external_source_attribution", "external_staging_attribution", "commit_handoff", "git_context_authorization")
    ):
        msg = "interleaved repair cannot be combined with another transition attribution"
        raise ValueError(msg)
    paths = raw.get("repair_paths")
    if not isinstance(paths, (tuple, list)) or any(not isinstance(path, str) for path in paths):
        msg = "interleaved repair_paths must contain repository paths"
        raise ValueError(msg)
    return InterleavedRepairTransition(
        before,
        after,
        raw["repair_epoch"],
        tuple(paths),
        _repair_attribution(raw.get("repair_attribution")),
        _repair_attribution(raw.get("staging_attribution")),
    )


def _external_source_transition(raw: dict[str, Any], before: ReviewSourceSnapshot, after: ReviewSourceSnapshot) -> ExternalSourceTransition:
    """Parse an external source change, requiring separate staging attribution when supplied by the transition."""
    if any(field in raw for field in ("commit_handoff", "git_context_authorization", "repair_paths", "repair_attribution", "staging_attribution")):
        msg = "external source attribution cannot authorize another Git or agent repair transition"
        raise ValueError(msg)
    actor = _external_source_text(raw.get("external_source_actor"))
    attribution = _external_source_text(raw.get("external_source_attribution"))
    if "external_staging_attribution" in raw:
        return StagedExternalSourceTransition(before, after, actor, attribution, _external_source_text(raw["external_staging_attribution"]))
    return ExternalSourceTransition(before, after, actor, attribution)


def metadata_transition(raw: dict[str, Any]) -> MetadataTransition:
    """Parse and verify an externally observed metadata transition."""
    if not isinstance(raw, dict) or any(not isinstance(raw.get(field), dict) for field in ("before", "after")):
        msg = "external metadata transition requires before and after snapshot objects"
        raise ValueError(msg)
    before, after = source_snapshot(raw["before"]), source_snapshot(raw["after"])
    result: MetadataTransition
    if "verification_request" in raw:
        result = PostHandoffVerification(
            before, after, raw["verification_request"], raw.get("post_handoff_changes", ""), raw.get("staging_attribution"), raw.get("maintainer_reported_ci")
        )
    elif "observed_source_only" in raw:
        result = _observed_source_transition(raw, before, after)
    elif "repair_epoch" in raw:
        result = _interleaved_transition(raw, before, after)
    elif any(field in raw for field in ("external_source_actor", "external_source_attribution", "external_staging_attribution")):
        result = _external_source_transition(raw, before, after)
    elif "commit_handoff" in raw:
        result = CommitHandoffTransition(before, after, raw["commit_handoff"])
    elif "git_context_authorization" in raw:
        authorization = raw["git_context_authorization"]
        if not isinstance(authorization, str):
            msg = "Git context authorization must be text"
            raise TypeError(msg)
        result = AuthorizedGitContextTransition(before, after, authorization)
    else:
        result = ExternalMetadataTransition(before, after)
    if set(raw) != set(result.__dataclass_fields__):
        msg = "metadata transition fields must describe exactly one complete transition variant"
        raise ValueError(msg)
    result.verify()
    return result


def metadata_states(origin: tuple[str, str, str], transitions: tuple[MetadataTransition, ...]) -> tuple[tuple[str, str, str], ...]:
    """Follow a verified chain without relabeling any historical source triple."""
    states = [origin]
    for transition in transitions:
        transition.verify()
        if transition.before.source_state != states[-1]:
            msg = "external metadata transitions do not form a chain from the reviewed source"
            raise ValueError(msg)
        states.append(transition.after.source_state)
    return tuple(states)


@dataclass(frozen=True)
class AuditReuseTransition:
    """A non-executable claim retaining the original artifact and source state."""

    evidence_id: str
    source_state: tuple[str, str, str]
    target_state: tuple[str, str, str]
    artifact_digest: str
    artifact_path: str
    metadata_path: str
    instruction_digests: tuple[tuple[str, str], ...]
    metadata_transitions: tuple[MetadataTransition, ...] = ()


def verify_reuse_inputs(  # noqa: C901 - fail-closed source, metadata, instruction and dependency proof.
    origin: ReviewSourceSnapshot,
    target: ReviewSourceSnapshot,
    inputs: AuditInputIdentity,
    transition: AuditReuseTransition,
    *,
    instruction_delta_paths: frozenset[str] = frozenset(),
) -> None:
    """Prove unchanged review inputs across two independently bound captures."""
    origin.verify()
    target.verify()
    metadata_states(origin.source_state, transition.metadata_transitions)
    boundary = transition.metadata_transitions[-1].after.boundary if transition.metadata_transitions else origin.boundary
    if origin.source_state != transition.source_state or target.source_state != transition.target_state or boundary != target.boundary:
        msg = "audit reuse changes source identity, capture boundary, or Git state"
        raise ValueError(msg)
    inputs.verify_discoveries(origin, target)
    if (
        not inputs.owned_paths
        or set(inputs.inspected_paths) | set(inputs.inherited_paths) != set(inputs.owned_paths)
        or set(inputs.inspected_paths) & set(inputs.inherited_paths)
    ):
        msg = "audit reuse requires complete inspection of the owned surface"
        raise ValueError(msg)
    root = PurePosixPath(origin.repository_root)
    old_instructions, new_instructions = dict(inputs.instruction_digests), dict(transition.instruction_digests)
    if instruction_delta_paths.intersection(inputs.owned_paths):
        msg = "instruction reconciliation cannot waive changed owned source"
        raise ValueError(msg)
    changed_instructions = changed_identity_keys(old_instructions, new_instructions)
    allowed_instructions = {str(root / path) for path in instruction_delta_paths}
    paths = {*inputs.owned_paths, *inputs.inspected_paths, *inputs.nearby_contract_owners, *inputs.command_read_paths, *inputs.inherited_dependency_paths}
    for binding in inputs.runtime_inputs:
        try:
            verify_runtime_inputs((binding,), origin.repository_root)
        except (OSError, ValueError) as error:
            raise ReuseInputError([{"path": binding[0], "classification": "invalid-frozen-runtime-binding"}]) from error
    paths.difference_update(path for path, _digest in inputs.runtime_inputs)
    paths = {repository_relative_read_path(path, root) for path in paths}
    for path, _digest_value in inputs.instruction_digests:
        instruction = PurePosixPath(path)
        if instruction.is_relative_to(root):
            paths.add(instruction.relative_to(root).as_posix())
    rejected = [
        {
            "path": path,
            "classification": "missing-frozen-runtime-binding"
            if path in old_instructions
            else "unbound-external-source"
            if PurePosixPath(path).is_absolute()
            else "invalid-repository-path",
        }
        for path in sorted(paths)
        if not _repository_path(path)
    ]
    if rejected:
        raise ReuseInputError(rejected)
    if list(old_instructions) != list(new_instructions) or changed_instructions - allowed_instructions:
        msg = "audit reuse instruction identities changed"
        raise ValueError(msg)
    before = dict(origin.repository_path_fingerprints)
    after = dict(target.repository_path_fingerprints)
    if any(path not in before or path not in after or (before[path] != after[path] and path not in instruction_delta_paths) for path in paths):
        msg = "audit reuse inspected paths or dependencies changed or are not captured"
        raise ValueError(msg)
    if any(paths.intersection(snapshot.repository_symlink_paths) for snapshot in (origin, target)):
        msg = "audit reuse requires captured proof that inspected paths do not traverse symlinks"
        raise ValueError(msg)
    changed_instructions = (path for path in before.keys() | after.keys() if PurePosixPath(path).name == "AGENTS.md" and before.get(path) != after.get(path))
    if any(
        path not in instruction_delta_paths and any(PurePosixPath(owned).is_relative_to(PurePosixPath(path).parent) for owned in inputs.owned_paths)
        for path in changed_instructions
    ):
        msg = "audit reuse applicable repository instructions changed"
        raise ValueError(msg)
