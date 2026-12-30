"""Readiness reconciliation for immutable scholarly and software DOI reports."""

__lazy_modules__ = ("review_graph_citations",)

import base64
import html
import re
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from enum import StrEnum
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Never, NotRequired, TypedDict
from unicodedata import normalize
from urllib.parse import urlsplit

from review_graph_artifact_read import staged_path_identity
from review_graph_citations import (
    AuditStatus,
    DoiPlan,
    DoiResult,
    ParsedBibliography,
    ResolvedDoi,
    YearDisagreement,
    bibliography,
    require_fresh_doi_report,
    verify_report_result,
)
from review_graph_doi_transport import TransportExecution, TransportRecheck
from review_graph_git_objects import GitPathIdentity
from review_graph_integrity import digest_bytes
from review_graph_results import EvaluationBoundaryError, parse_json_value
from review_graph_reuse import ReviewSourceSnapshot, StagedIndexSnapshot, regular_file_fingerprint
from review_graph_schema import require_schema_definition
from review_graph_validation_outputs import declared_outputs

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Set as AbstractSet

    from review_graph_lifecycle import RunControlBinding
    from review_graph_plan import ValidationRequirement, ValidationUnit


SYNTHESIS_SCHEMA = Path(__file__).resolve().parents[1] / "references/schemas/synthesis-payload.schema.json"
_SOFTWARE_PREFIX = "software DOI reconciliation: "


class _EvidenceError(ValueError):
    """A verification diagnostic intended for the review summary."""


class _RecordRole(StrEnum):
    """The submitted file whose identity the reviewer must restore."""

    PRIMARY = "Primary"
    REGISTRATION = "Registration"
    EDITION = "Edition"


class _RecordDigestError(_EvidenceError):
    """A fixed diagnostic identifying the changed record without disclosing its path."""

    def __init__(self, role: _RecordRole) -> None:
        """Preserve the primary reconciliation error while identifying each supplemental source."""
        self.role = role
        super().__init__(_SOFTWARE_PREFIX + "primary evidence bytes changed" if role is _RecordRole.PRIMARY else self.diagnostic)

    @property
    def diagnostic(self) -> str:
        """Give the reviewer a source-specific action without the validator prefix."""
        return f"{self.role} record digest mismatch."


def _reject(detail: str, cause: Exception | None = None) -> Never:
    """Give DOI reconciliation failures a consistent diagnostic prefix."""
    raise _EvidenceError(_SOFTWARE_PREFIX + detail) from cause


def _execution(record: dict[str, Any], index: int, result: str | None) -> dict[str, Any]:
    """Select an accepted execution by index and check that its outcome agrees with its exit code."""
    executions = record.get("executions", [])
    if type(index) is not int or not 0 <= index < len(executions):
        _reject("execution index is outside the accepted validator")
    execution = executions[index]
    outcome = execution["result"]
    if (
        (result is not None and outcome != result)
        or type(execution.get("exit_code")) is not int
        or (outcome, execution["exit_code"]) not in {("failed", 1), ("passed", 0)}
    ):
        _reject("requires an exit-1 DOI check and an exit-0 canonical check")
    return execution


def _bound_plan(record: dict[str, Any], execution: dict[str, Any]) -> DoiPlan:
    """Bind the execution receipt to the exact source, inventory and output."""
    plans = record.get("doi_plans", {})
    if not isinstance(plans, dict) or execution.get("command") not in plans:
        _reject("missing bound DOI plan for execution")
    plan = DoiPlan.from_document(plans[execution["command"]])
    if execution.get("command") != plan.operation_id:
        _reject("DOI execution differs from its bound plan")
    return plan


type _ReportRows = Mapping[tuple[str, int], DoiResult]


@dataclass(frozen=True, slots=True)
class _Report:
    """Admitted occurrences bound to the original execution plan."""

    plan: DoiPlan
    rows: _ReportRows
    recheck: TransportRecheck | None = None
    citation: bibliography.SoftwareCitation | None = None

    def with_recheck(self, reference: dict[str, str], execution: TransportExecution) -> _Report:
        """Substitute only independently verified matches. Never disposition a second failure."""
        if self.recheck is None:
            _reject("no eligible DOI transport failures")
        results = self.recheck.replay(reference, self.rows, self.citation, execution)
        if any(row.status is not AuditStatus.OK or not row.complete_lookup for row in results.values()):
            _reject("DOI transport follow-up did not verify every failed occurrence")
        return _Report(self.plan, MappingProxyType({**self.rows, **results}), self.recheck, self.citation)


def _decode_captures(captures: dict[str, Any]) -> dict[str, bytes]:
    """Check every capture against its key, including any unused input."""
    decoded = {}
    for digest, encoded in captures.items():
        try:
            content = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else None
        except ValueError as exc:
            _reject("invalid base64 for retained capture", exc)
        if content is None or digest != digest_bytes(content):
            _reject("capture digest mismatch")
        decoded[digest] = content
    return decoded


def _report_root(record: dict[str, Any]) -> Path | None:
    """Only the captured checkout can anchor a repository-relative artifact."""
    root = record.get("source_inputs", {}).get("repository_root")
    return Path(root) if isinstance(root, str) and Path(root).is_absolute() else None


def _artifact_location(path: str, root: Path | None) -> Path | None:
    """Keep the declared spelling for file checks, without falling back to the process directory."""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    if root is None or not (root / candidate).resolve().is_relative_to(root.resolve()):
        return None
    return root / candidate


def _report(record: dict[str, Any], execution: dict[str, Any], plan: DoiPlan, path: str) -> _ReportRows:
    """Require the submitted path to name the one report bound to this execution."""
    artifact = _bound_report(record, execution, plan)
    if artifact is None or artifact["path"] != path:
        _reject("report does not match the bound report destination of the accepted execution")
    return _replay(record, plan, artifact)


def _replay(record: dict[str, Any], plan: DoiPlan, artifact: dict[str, Any]) -> _ReportRows:
    """Bind a retained report to the inputs established at acceptance."""
    return _admit_report(record, plan, artifact).rows


def _admit_report(record: dict[str, Any], plan: DoiPlan, artifact: dict[str, Any]) -> _Report:
    """Verify the original before deriving any recovery options from its observations."""
    rows, captures = _read_report(record, plan, artifact)
    if record.get("captured_doi_inputs", {}).get(plan.request.markdown) != plan.markdown_digest:
        _reject("compact report differs from captured Markdown source")
    if plan.request.citation_cff is not None and record.get("captured_software_inputs", {}).get(plan.request.citation_cff) != plan.citation_digest:
        _reject("canonical metadata digest does not match captured CFF bytes")
    recheck = TransportRecheck.for_report(record, plan, artifact, rows)
    citation = None
    if recheck is not None and plan.request.citation_cff is not None and plan.citation_digest is not None:
        citation = bibliography.SoftwareCitation(plan.request.citation_cff, captures[plan.citation_digest])
    return _Report(plan, rows, recheck, citation)


def replay_doi_lookup_complete(record: dict[str, Any], plan: DoiPlan) -> bool:
    """Recompute lookup completeness from the report bound to the sealed execution."""
    (execution,) = record["executions"]
    artifact = _bound_report(record, execution, plan)
    if artifact is None or execution["command"] != plan.operation_id:
        _reject("DOI failure requires a bound report")
    return all(row.complete_lookup for row in _replay(record, plan, artifact).values())


def _read_report(record: dict[str, Any], plan: DoiPlan, artifact: dict[str, Any]) -> tuple[_ReportRows, dict[str, bytes]]:
    """Verify the bound artifact and replay its judgments from the retained inputs."""
    path = artifact["path"]
    location = _artifact_location(path, _report_root(record) if artifact.get("repository_status") == "ignored" else None)
    if artifact.get("artifact_digest_mode") != "content-sha256-v1" or location is None or location.is_symlink() or not location.is_file():
        _reject("report requires an absolute regular file with a content digest")
    try:
        content = location.read_bytes()
        if digest_bytes(content) != artifact["artifact_digest"]:
            _reject("normalized record report bytes changed after validation")
        document = parse_json_value(content)
    except (OSError, EvaluationBoundaryError) as exc:
        _reject(f"cannot verify report: {exc}", exc)
    if not isinstance(document, dict) or document.get("format") != "doi-report-v2":
        _reject("unknown report format")
    raw, rows = document.get("captures"), document.get("results")
    if not isinstance(raw, dict) or not isinstance(rows, list) or not rows:
        _reject("compact report requires captures and results")
    captures = _decode_captures(raw)
    return _inventory(rows, plan, captures), captures


def _inventory(rows: list[dict[str, Any]], plan: DoiPlan, captures: dict[str, bytes]) -> _ReportRows:
    """Admit only the planned sequence. No raw report fields survive replay."""
    source = {"path": plan.request.markdown, "digest": plan.markdown_digest}
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("doi"), str) or type(row.get("line")) is not int:
            _reject("report has an invalid DOI occurrence")
        key = (bibliography.Doi(row["doi"]).identity, row["line"])
        if key in indexed:
            _reject("report repeats a DOI occurrence")
        indexed[key] = row
    try:
        cff = captures[plan.citation_digest] if plan.citation_digest is not None else None
        parsed = ParsedBibliography.from_bytes(plan.request.inputs, captures[plan.markdown_digest], cff)
    except KeyError as error:
        _reject(
            "DOI occurrence is absent from the planned bibliography capture" if plan.markdown_digest not in captures else "missing captured CFF bytes", error
        )
    except ValueError as error:
        _reject(f"invalid DOI result: {error}", error)
    if tuple(indexed) != plan.occurrences or parsed.occurrences != plan.occurrences:
        _reject("DOI check does not cover the captured bibliography. A DOI occurrence is absent or unexpected")
    if any(row.get("source") != source for row in rows):
        _reject("compact report differs from captured Markdown source")
    try:
        return MappingProxyType(
            {
                key: verify_report_result(entry, {**row, "doi": entry.doi.value}, parsed.citation)
                for (key, row), entry in zip(indexed.items(), parsed.entries, strict=True)
            }
        )
    except (TypeError, ValueError) as error:
        _reject(f"invalid DOI result: {error}", error)


def _failed_report(record: dict[str, Any], index: int, report_path: str | None = None) -> _Report:
    if record.get("record_type") != "validation" or record.get("status") != "failed":
        _reject("original evidence must remain a failed validator")
    execution = _execution(record, index, "failed")
    plan = _bound_plan(record, execution)
    artifact = _bound_report(record, execution, plan)
    if artifact is None or (report_path is not None and artifact["path"] != report_path):
        _reject("report does not match the bound report destination of the accepted execution")
    return _admit_report(record, plan, artifact)


def recheck_transport(record: dict[str, Any], index: int, snapshot: ReviewSourceSnapshot, control: RunControlBinding | None) -> dict[str, Any]:
    """Record one explicit attempt against a current, journal-accepted failed check."""
    report = _failed_report(record, index)
    retry = report.recheck
    if retry is None or retry.path.is_relative_to(snapshot.repository_root) or tuple(snapshot.source_state) != retry.source_state:
        _reject("transport recheck requires the original source and an external report with eligible failures")
    require_captured_doi_inputs([report.plan], snapshot)
    execution = retry.execution(control, index)
    reference = retry.execute(report.rows, execution)
    observed = retry.replay(reference, report.rows, report.citation, execution)
    return {
        "status": "recorded",
        "transport_recheck": reference,
        "evidence_id": retry.evidence_id,
        "execution_index": index,
        "outcomes": [{"doi": row.doi, "line": row.line, "status": row.status.value} for row in observed.values()],
    }


def inspect_manual_doi_check(
    record: dict[str, Any], index: int, report_path: str, *, transport: dict[str, str] | None = None, control: RunControlBinding | None = None
) -> _Report:
    """Establish eligibility for a new canonical check without declaring readiness."""
    report = _failed_report(record, index, report_path)
    if transport is not None:
        if report.recheck is None:
            _reject("no eligible DOI transport failures")
        report = report.with_recheck(transport, report.recheck.execution(control, index))
    statuses = {row.status for row in report.rows.values()}
    if AuditStatus.FAIL in statuses or (statuses == {AuditStatus.OK} and transport is None):
        _reject("original report is not a completed DOI metadata check")
    return report


def inspect_canonical_recheck(record: dict[str, Any], request: dict[str, Any], plan: DoiPlan | None) -> None:
    """Limit source-preserving expansion to a canonical check of the same input."""
    original = inspect_manual_doi_check(record, request["execution_index"], request["original_report"]).plan
    if (
        plan is None
        or plan.request.markdown != original.request.markdown
        or plan.request.citation_cff is None
        or plan.markdown_digest != original.markdown_digest
        or plan.occurrences != original.occurrences
    ):
        _reject("recheck must name the original Markdown input and explicit CITATION.cff")


def require_captured_doi_inputs(plans: Iterable[DoiPlan], snapshot: ReviewSourceSnapshot) -> None:
    """Bind each planned digest to the corresponding file in the captured worktree or index."""
    for plan in plans:
        for path in plan.request.inputs.paths:
            digest = plan.markdown_digest if str(path) == plan.request.markdown else plan.citation_digest
            if path.resolve(strict=True) != path or not path.is_file():
                msg = f"DOI input is no longer a regular file: {path}"
                raise ValueError(msg)
            content = path.read_bytes()
            if digest_bytes(content) != digest:
                msg = f"DOI input changed since planning: {path}"
                raise ValueError(msg)
            _verify_captured_input(content, path, snapshot)


def _verify_captured_input(content: bytes, path: Path, capture: ReviewSourceSnapshot) -> None:
    """Prove the verified report bytes against the captured checkout."""
    relative = path.relative_to(capture.repository_root).as_posix()
    captured = dict(capture.repository_path_fingerprints).get(relative)
    if isinstance(capture, StagedIndexSnapshot) and (captured == "absent" or staged_path_identity(capture, relative, live_index=False) != captured):
        msg = f"DOI input differs from the staged capture: {relative}"
        raise ValueError(msg)
    if captured is None:
        _reject("checker input is absent from the captured source")
    algorithm = GitPathIdentity.parse(captured).algorithm
    if captured not in {regular_file_fingerprint(relative, content, executable=executable, algorithm=algorithm) for executable in (False, True)}:
        _reject("retained input bytes do not match the captured source")


def matches_report_output(path: str, root: Path | None, output: str) -> bool:
    """Compare filesystem destinations without changing the keys of accepted evidence."""
    location = _artifact_location(path, root)
    return location is not None and not location.is_symlink() and location.resolve() == Path(output)


def report_path_key(path: Path) -> str:
    """Reserve portable names for new files even before samefile can identify aliases."""
    return normalize("NFC", str(path).casefold())


type _EvidenceKey = str | tuple[int, int]


def _file_keys(path: Path) -> Iterator[_EvidenceKey]:
    """Compare aliases of existing files and portable names of future files."""
    yield report_path_key(path)
    try:
        info = path.stat()
    except FileNotFoundError, NotADirectoryError:
        return
    yield info.st_dev, info.st_ino


class ReviewInputs:
    """Reserve every path, enclosing directory and existing file identity in one index."""

    def __init__(self, paths: Iterable[Path]) -> None:
        """Index each captured source and its ancestors once per plan."""
        self._leaves: dict[str, set[Path]] = {}
        self._index: dict[_EvidenceKey, set[Path]] = {}
        for source in paths:
            resolved = source.resolve()
            self._leaves.setdefault(report_path_key(resolved), set()).add(source)
            for key in (*_file_keys(resolved), *map(report_path_key, resolved.parents)):
                self._index.setdefault(key, set()).add(source)

    def __bool__(self) -> bool:
        """Whether this plan owns any evidence."""
        return bool(self._index)

    def overlaps(self, output: Path) -> set[Path]:
        """Identify all reserved inputs or reports that a write could displace."""
        if not self:
            return set()
        resolved = output.resolve()
        matches = {path for key in _file_keys(resolved) for path in self._index.get(key, ())}
        for parent in resolved.parents:
            matches.update(self._leaves.get(report_path_key(parent), ()))
        return matches

    def require_distinct(self, output: Path) -> None:
        """Reject overwrites through path aliases or hard links."""
        if self.overlaps(output):
            msg = f"Output {output} would overwrite retained review evidence. Choose a distinct path."
            raise ValueError(msg)


def doi_report_writers(destinations: Iterable[Path], declared: Iterable[tuple[str, Path]]) -> dict[Path, set[str]]:
    """Preserve each reserved spelling when two names designate the same file."""
    paths = set(destinations)
    reports = ReviewInputs(paths)
    writers = {path: set[str]() for path in sorted(paths)}
    for owner, path in declared:
        for report in reports.overlaps(path):
            writers[report].add(owner)
    return writers


def _declared_outputs(unit: ValidationRequirement | ValidationUnit, root: Path) -> dict[Path, str]:
    return declared_outputs(
        root,
        ((item.path, item.kind) for item in unit.allowed_artifacts),
        unit.expected_workspace_effects,
        requires_isolation=unit.requires_isolation,
        isolation_root=unit.isolation_root,
    )


@dataclass(frozen=True)
class ValidationOutputs:
    """Keep write grants together with the ownership checks on those exact paths."""

    grants: dict[str, dict[str, str]]
    blockers: dict[str, list[str]]


def plan_validation_outputs(
    units: Mapping[str, ValidationRequirement | ValidationUnit], repository_root: Path, *, fresh: AbstractSet[str] = frozenset(), retained: Iterable[str] = ()
) -> ValidationOutputs:
    """Resolve grants once and bind each report to one writer across all validation units."""
    reports: dict[str, Path] = {}
    paths = {repository_root / name for name in retained}
    for unit in units.values():
        if plan := unit.doi_plan:
            paths.update(plan.request.inputs.paths)
    inputs = ReviewInputs(paths)
    grants: dict[str, dict[str, str]] = {}
    blockers: dict[str, list[str]] = {node: [] for node in units}
    for node, unit in units.items():
        try:
            outputs = _declared_outputs(unit, repository_root)
            grants[node] = {str(path): kind for path, kind in outputs.items()}
            for path in outputs:
                inputs.require_distinct(path)
        except (OSError, ValueError) as error:
            blockers[node].append(str(error))
        if unit.doi_plan is None:
            continue
        output = unit.doi_plan.request.report
        matching = [a.kind for a in unit.allowed_artifacts if matches_report_output(a.path, repository_root, output)]
        if matching != ["report"]:
            blockers[node].append(f"DOI JSON output {output} requires one allowed artifact with kind: report.")
        reports[node] = Path(output)
        if node in fresh:
            try:
                require_fresh_doi_report(reports[node])
            except ValueError as error:
                blockers[node].append(str(error))
    _check_report_ownership(grants, reports, blockers)
    return ValidationOutputs(grants, blockers)


def _check_report_ownership(grants: dict[str, dict[str, str]], reports: dict[str, Path], blockers: dict[str, list[str]]) -> None:
    """Protect outputs from other jobs, including unrelated validators."""
    if not reports:
        return
    declared = ((node, Path(path)) for node, paths in grants.items() for path in paths)
    # Emit one diagnostic per portable destination, using its first spelling.
    distinct = {report_path_key(path): path for path in reversed(reports.values())}
    writers = doi_report_writers(distinct.values(), chain(reports.items(), declared))
    for path, nodes in writers.items():
        if len(nodes) > 1:
            owners = sorted(nodes)
            message = f"DOI JSON output {path} is shared by {', '.join(owners)}. Give each check a distinct path with kind: report."
            for node in owners:
                blockers[node].append(message)


def _bound_report(record: dict[str, Any], execution: dict[str, Any], plan: DoiPlan) -> dict[str, Any] | None:
    """Select the unique report artifact named by both the execution and its plan."""
    root = _report_root(record)
    artifacts = record["artifacts"]
    matches = [
        item
        for item in artifacts
        if item["kind"] == "report" and item["path"] in execution.get("artifact_paths", []) and matches_report_output(item["path"], root, plan.request.report)
    ]
    if len(matches) != 1 or sum(item["path"] == matches[0]["path"] for item in artifacts) != 1:
        return None
    return matches[0]


class AcceptedDoiInputs(TypedDict):
    """Source identities and lookup completeness established by replaying every row."""

    captured_doi_inputs: dict[str, str]
    captured_software_inputs: NotRequired[dict[str, str]]
    doi_lookup_complete: bool
    failure_kind: NotRequired[Literal["inconclusive"]]


def accepted_doi_inputs(record: dict[str, Any], snapshot: ReviewSourceSnapshot, plan: DoiPlan, timed_digest: str) -> AcceptedDoiInputs:
    """Verify a completed execution against one immutable report and one source snapshot."""
    if list(snapshot.source_state) != record["observed_source_state"]:
        _reject("DOI capture differs from observed source state")
    (execution,) = record["executions"]
    artifact = _bound_report(record, execution, plan)
    if artifact is None or execution["command"] != plan.operation_id:
        _reject(f"{record['status']} DOI validation requires a bound report")
    if artifact["artifact_digest"] != timed_digest:
        _reject("normalized record DOI report differs from the timed execution")
    rows, captures = _read_report(record, plan, artifact)
    passed = record["status"] == "passed"
    if passed != all(row.status is AuditStatus.OK for row in rows.values()):
        _reject("DOI report results disagree with the timed outcome")
    markdown = Path(plan.request.markdown)
    _verify_captured_input(captures[plan.markdown_digest], markdown, snapshot)
    inputs: AcceptedDoiInputs = {
        "captured_doi_inputs": {str(markdown): plan.markdown_digest},
        "doi_lookup_complete": all(row.complete_lookup for row in rows.values()),
    }
    if not inputs["doi_lookup_complete"] and record.get("failure_kind") == "source":
        inputs["failure_kind"] = "inconclusive"
    if plan.request.citation_cff is not None and plan.citation_digest is not None:
        cff = Path(plan.request.citation_cff)
        try:
            _verify_captured_input(captures[plan.citation_digest], cff, snapshot)
        except ValueError as error:
            _reject("CFF bytes do not match the captured source", error)
        inputs["captured_software_inputs"] = {str(cff): plan.citation_digest}
    return inputs


def _compare_reports(rows: _ReportRows, followup: _ReportRows, *, scholarly: AbstractSet[tuple[str, int]] = frozenset()) -> None:
    """Only a previously inconclusive software pointer may change on a canonical recheck."""
    if rows.keys() != followup.keys():
        _reject("canonical check must cover exactly the original DOI occurrences")
    for key, old in rows.items():
        new = followup[key]
        if old.metadata != new.metadata:
            _reject("resolved metadata changed between checks; inspect the new identity")
        if key in scholarly or old.status is AuditStatus.OK:
            if (old.status, old.mismatched_fields) != (new.status, new.mismatched_fields):
                _reject("software follow-up changed scholarly validation history")
        elif (
            old.status is not AuditStatus.INSUFFICIENT_CONTEXT
            or old.mismatched_fields
            or new.status is not AuditStatus.OK
            or new.local_status is not AuditStatus.INSUFFICIENT_CONTEXT
            or new.mismatched_fields
            or new.canonical_software is None
        ):
            _reject("contradictory local bibliographic claims cannot be reconciled as a canonical software pointer")


def _followup(initial: DoiPlan, verified: dict[str, Any], index: int, path: str) -> _ReportRows:
    """A recheck uses the identical captured bibliography with an explicit software citation."""
    execution = _execution(verified, index, "passed" if verified["status"] == "passed" else None)
    plan = _bound_plan(verified, execution)
    if initial.request.markdown != plan.request.markdown or plan.request.citation_cff is None:
        _reject("canonical check must use the original Markdown input and explicit CITATION.cff")
    if initial.markdown_digest != plan.markdown_digest:
        _reject("Markdown source changed between checks")
    return _report(verified, execution, plan, path)


def validate_software_doi_resolution(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    """Bind every failed command to independent passing canonical evidence."""
    _require_complete_executions(resolution, original)
    for check in resolution["checks"]:
        verified = records.get(check["verification_evidence_id"])
        if verified is None or verified.get("record_type") != "validation" or verified["status"] != "passed":
            _reject("verification must reference a passing predecessor validator")
        source = original.get("observed_source_state")
        if not source or verified.get("observed_source_state") != source:
            _reject("verification must use the same captured source state")
        report = inspect_manual_doi_check(original, check["execution_index"], check["original_report"])
        followup = _followup(report.plan, verified, check["verification_execution_index"], check["verification_report"])
        _compare_reports(report.rows, followup)


def _verify_primary(row: DoiResult, occurrence: dict[str, Any]) -> None:
    """Only a resolved occurrence can support a primary disposition."""
    if not isinstance(row, ResolvedDoi):
        _reject("primary evidence requires a recorded resolver identity")
    primary = occurrence["primary_record"]
    authorities = {
        "year": {"publisher", "journal-archive"},
        "edition": {"publisher"},
        "family-name": {"publisher", "author"},
        "issuer-year": {"standards-body"},
        "title": {"publisher"},
        "venue": {"publisher"},
    }
    require_schema_definition(primary["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    if primary["authority"] not in authorities.get(occurrence["field"], set()):
        _reject("primary evidence requires an authority appropriate to the disputed field")
    date.fromisoformat(primary["retrieved_on"])
    reported = row.entry.doi
    # Retained primary records can contain the exact resolver spelling copied from the report.
    primary_name = reported.name if primary["doi"] == reported.value else primary["doi"]
    if bibliography.Doi.parse(primary_name).identity != reported.identity or (
        occurrence["field"] != "title" and bibliography.title_identity(primary["title"]) != bibliography.title_identity(row.metadata.full_title)
    ):
        _reject("primary evidence identifies a different DOI or title")
    if not occurrence["reviewer"].strip() or not occurrence["reason"].strip():
        _reject("scholarly disagreement requires an explicit reviewer disposition")
    if primary.get("kind") and ("venue" in primary or primary["kind"] != "publisher-metadata"):
        _verify_structured_record(row, occurrence)
        return
    if "registration" in primary or occurrence["field"] == "edition":
        _reject("supplemental evidence requires a structured publication record")
    if "venue" in primary or occurrence["field"] == "venue":
        _verify_publisher_variant(row, occurrence)
        return
    if occurrence["field"] != "year":
        _primary_excerpt(primary, row=row, field=occurrence["field"])
        _verify_primary_author(row, occurrence)
        return
    _verify_year(row, occurrence)


def _verify_year(row: ResolvedDoi, occurrence: dict[str, Any]) -> None:
    primary = occurrence["primary_record"]
    disagreement = row.year_disagreement
    if disagreement is None:
        _reject("year-only disposition requires verified publication dates and complete identity")
    _primary_excerpt(primary, row=row, field="year", online=disagreement.expected_online_year)
    # Repeated surnames are valid, but a permutation identifies a different byline.
    if occurrence["disposition"] != "retain-local-publication-year" or tuple(map(bibliography.contributor_identity, primary["authors"])) != tuple(
        map(bibliography.contributor_identity, row.metadata.author_families)
    ):
        _reject("primary evidence identifies different authors or disposition")
    if not disagreement.explains(
        field=occurrence.get("resolver_field", "resolved_year"), value=occurrence["resolver_value"], printed=primary["publication_year"]
    ):
        _reject("publication-year disposition differs from the exact local/resolver disagreement")


def _verify_structured_record(row: ResolvedDoi, occurrence: dict[str, Any]) -> None:
    """Decode reviewer transport and bind external sources before comparing the publication."""
    import review_graph_publisher as publisher  # noqa: PLC0415 - optional primary evidence readers

    primary = occurrence["primary_record"]
    kind = publisher.RecordKind(primary["kind"])
    if primary["authority"] != "publisher" or "excerpt" in primary or "edition_record" in primary:
        _reject("structured evidence requires one publisher source")
    record = publisher.PrintRecord.parse(row, primary["title"], tuple(primary["authors"]), primary["publication_year"], primary.get("venue", ""))
    dispute = publisher.Dispute(occurrence["field"])
    dispute.check(row, record, value=occurrence["resolver_value"], resolver=occurrence.get("resolver_field"), decision=occurrence["disposition"])
    content = _retained_record(primary, _RecordRole.PRIMARY)
    source: publisher.PublisherSource
    if kind in (publisher.RecordKind.PAGE, publisher.RecordKind.XML):
        if dispute is not publisher.Dispute.TITLE or not (
            _missing_final_word(row.metadata.full_title, primary["title"])
            or (len(record.identity.authors) == 1 and _deposited_typo(row.metadata.full_title, primary["title"]))
        ):
            _reject("partial article evidence requires one typo or one missing final word")
        issue = publisher.registered_issue(record, _registration(primary, record.doi), row.metadata.full_title)
        source = publisher.OriginalPage(content, issue) if kind is publisher.RecordKind.PAGE else publisher.parse_article_xml(content, issue)
    elif "registration" in primary:
        _reject("only partial articles require separate registration evidence")
    elif kind is publisher.RecordKind.BOOK and "\f" in content:
        source = publisher.FrontMatter(content)
    else:
        source = bibliography.PublisherListing.parse(content)
        if (kind is publisher.RecordKind.CHAPTER) != ("citation_inbook_title" in source.values):
            _reject("publisher record kind differs from the retained listing")
    publisher.check_publication(row, record, kind, source)


def _registration(primary: dict[str, Any], doi: bibliography.Doi) -> str:
    from review_graph_publisher import PublicationError  # noqa: PLC0415 - optional primary evidence readers

    if (registration := primary.get("registration")) is None:
        msg = "A partial article needs a separate digest-bound DOI registration."
        raise PublicationError(msg)
    require_schema_definition(registration["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    url = urlsplit(registration["url"])
    if (
        url.scheme != "https"
        or url.netloc.lower() != "api.crossref.org"
        or not url.path.startswith("/works/10.")
        or bibliography.Doi(url.path.removeprefix("/works/")).identity != doi.identity
        or url.fragment
    ):
        msg = "Registration must identify this DOI's Crossref work."
        raise PublicationError(msg)
    if registration["url"] == primary["url"] or registration["digest"] == primary["digest"]:
        _reject("registration must be independent of the primary article")
    return _retained_record(registration, _RecordRole.REGISTRATION)


def _missing_final_word(deposited: str, title: str) -> bool:
    before, after = (bibliography.title_identity(value).split() for value in (deposited, title))
    return len(before) >= 5 and after[:-1] == before and after[-1].isalpha()


def _verify_publisher_variant(row: ResolvedDoi, occurrence: dict[str, Any]) -> None:
    """Require one publisher listing for the precise disputed field and every contributor."""
    primary, field = occurrence["primary_record"], occurrence["field"]
    metadata = row.metadata
    if primary["authority"] != "publisher" or not primary.get("excerpt") or "venue" not in primary or metadata.year is None:
        _reject("publisher variant requires a listing, venue and publication year")
    selected, year = occurrence["resolver_value"], primary["publication_year"]
    online = None
    if field == "year":
        disagreement = YearDisagreement(local=year, preferred=metadata.year, dates=metadata.publication_dates)
        supported = (
            occurrence["disposition"] == "retain-local-publication-year"
            and set(row.mismatched_fields) == {"year", "venue"}
            and disagreement.explains(field=occurrence.get("resolver_field", "resolved_year"), value=selected, printed=year)
        )
        online = disagreement.expected_online_year
    elif field == "venue":
        supported = occurrence["disposition"] == "retain-local-venue" and selected == metadata.container and row.mismatched_fields == ("venue",)
    elif field == "title":
        supported = (
            occurrence["disposition"] == "retain-local-title"
            and selected == metadata.full_title
            and primary["venue"] == metadata.container
            and row.status is AuditStatus.INSUFFICIENT_CONTEXT
            and not row.mismatched_fields
            and _missing_final_word(metadata.full_title, primary["title"])
        )
    else:
        _reject("unexpected publisher variant")
    if not supported or (field != "year" and ("resolver_field" in occurrence or {value for _, value in metadata.publication_dates} != {year})):
        _reject("publisher disposition differs from the disputed venue, title or date")
    _primary_excerpt(primary, row=row, field=field, online=online)


def _deposited_typo(deposited: str, title: str) -> bool:
    """Limit a manual correction to one similar word in an otherwise matching title."""

    def words(value: str) -> list[str]:
        compact = re.sub(r"\b(?:[A-Za-z]\.){2,}", lambda match: match[0].replace(".", ""), value)
        return bibliography.title_identity(compact).split()

    before, after = words(deposited), words(title)
    if len(before) != len(after) or len(before) < 5:
        return False
    differences = [(a, b) for a, b in zip(before, after, strict=True) if a != b]
    if len(differences) != 1:
        return False
    old, new = differences[0]
    return max(len(old), len(new)) <= 128 and new.isalpha() and SequenceMatcher(None, old, new).ratio() >= 0.75


def _title_disposition(row: ResolvedDoi, occurrence: dict[str, Any], author: str) -> bool:
    """Require a single explicit family-first author, matching publisher byline and unambiguous date."""
    primary = occurrence["primary_record"]
    year = primary["publication_year"]
    byline = re.fullmatch(r"([^\W\d_]+(?:[ \t]+[^\W\d_]+)*),\s*([^\W\d_]+)", author)
    if byline is None:
        return False
    local_family = bibliography.identity_text(byline[1])
    if re.search(r"\b(?:and|et al)\b", local_family) or list(map(bibliography.identity_text, row.metadata.author_families)) != [local_family]:
        return False
    given, _, family = bibliography.identity_text(primary["authors"][0]).partition(" ")
    local = bibliography.identity_text(byline[2])
    return bool(
        len(given) > 1
        and given.isalpha()
        and family == local_family
        and (local == given or (len(local) == 1 and given.startswith(local)))
        and (not row.metadata.given_names or bibliography.given_matches(given, row.metadata.given_names[0]))
        and occurrence["disposition"] == "retain-local-title"
        and occurrence["resolver_value"] == row.metadata.full_title
        and row.status is AuditStatus.INSUFFICIENT_CONTEXT
        and not row.mismatched_fields
        and (row.author_score is None or (row.metadata.authors_complete and row.author_score == 1.0))
        and row.metadata.year == year
        and row.local_years == (year,)
        and _deposited_typo(row.metadata.full_title, primary["title"])
    )


def _display_byline_disposition(row: ResolvedDoi, occurrence: dict[str, Any], author: str) -> bool:
    """Bind an abbreviated first given name only with a complete independent byline."""
    primary = occurrence["primary_record"]
    names = primary["authors"]
    return bool(
        occurrence["field"] == "family-name"
        and occurrence["disposition"] == "retain-local-family-name"
        and row.status is AuditStatus.MISMATCH
        and row.mismatched_fields == ("authors",)
        and row.metadata.authors_complete
        and row.metadata.display_names
        and not any(row.metadata.given_names)
        and row.author_score == (len(names) - 1) / len(names)
        and row.metadata.year == primary["publication_year"]
        and row.local_years == (primary["publication_year"],)
        and tuple(map(bibliography.contributor_identity, names)) == tuple(map(bibliography.contributor_identity, row.metadata.author_families))
        and occurrence["resolver_value"] == row.metadata.author_families[0]
        and bibliography.display_byline_matches(author, names, allow_initials=True)
    )


def _verify_primary_author(row: ResolvedDoi, occurrence: dict[str, Any]) -> None:
    """Corroborate the author position and title against the captured bibliography."""
    primary = occurrence["primary_record"]
    citation = bibliography.parse_citation(row.entry.bibliographic_claims, title_hint=primary["title"])
    years = bibliography.CitationYears.parse(row.entry.bibliographic_claims, citation, primary["title"], row.metadata.container)
    year = primary["publication_year"]
    if (
        citation is None
        or not citation.quoted
        or not primary["authors"]
        or citation.title_problem(primary["title"], container=row.metadata.container) is not None
        or years.clause_year != year
        or (citation.author_date is not None and citation.author_date != year)
        or row.title_score is None
        or row.title_score < (0.6 if occurrence["field"] == "title" else 0.8)
        or year not in row.local_years
        or "resolver_field" in occurrence
    ):
        _reject("primary author disposition requires the same local title and publication year")
    author, name = citation.byline, primary["authors"][0]
    if len(primary["authors"]) > 1:
        supported = _display_byline_disposition(row, occurrence, author)
    elif occurrence["field"] == "title":
        supported = _title_disposition(row, occurrence, author)
    elif occurrence["field"] == "family-name":
        family, separator, given = author.partition(",")
        deposited = row.metadata.author_families
        supported = (
            occurrence["disposition"] == "retain-local-family-name"
            and row.status is AuditStatus.MISMATCH
            and row.mismatched_fields == ("authors",)
            and row.author_score == 0
            and row.metadata.year == year
            and separator
            and given.strip()
            and family.strip()
            and bibliography.contributor_identity(given + " " + family) == bibliography.contributor_identity(name)
            and deposited == (occurrence["resolver_value"],)
            and row.metadata.authors_complete
            and bibliography.family_split_matches(name, deposited[0], row.metadata.given_names)
            and bibliography.identity_text(deposited[0]).endswith(" " + bibliography.identity_text(family))
        )
    else:
        supported = (
            occurrence["disposition"] == "retain-local-issuer-year"
            and occurrence["resolver_value"] is None
            and row.status is AuditStatus.INSUFFICIENT_CONTEXT
            and not row.mismatched_fields
            and row.metadata.year is None
            and not row.metadata.author_families
            and row.author_score is None
            and bibliography.contributor_identity(author) == bibliography.contributor_identity(name)
        )
    if not supported:
        _reject("primary author disposition differs from the captured citation or resolver defect")


def _retained_record(record: dict[str, Any], role: _RecordRole) -> str:
    """Bind each source to its own file bytes and preserve its role on failure."""
    path = Path(record["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        _reject(f"{role.lower()} evidence must be an absolute regular file")
    content = path.read_bytes()
    if digest_bytes(content) != record["digest"]:
        raise _RecordDigestError(role)
    return content.decode("utf-8")


def _primary_identity(primary: dict[str, Any], row: ResolvedDoi, field: str) -> bibliography.PublicationIdentity:
    """Bind the same contributor slots and title for every form of primary evidence."""
    use_resolver = field == "year" or "venue" in primary
    return bibliography.PublicationIdentity(
        title=primary["title"],
        authors=row.metadata.author_families if "venue" in primary else tuple(primary["authors"]),
        year=primary["publication_year"],
        container=primary.get("venue", row.metadata.container),
        editions=row.metadata.editions,
        given_names=row.metadata.given_names if use_resolver else (),
        display_names=not use_resolver or row.metadata.display_names,
    )


def _standard_editions(text: str, *, require_std: bool = False) -> set[str]:
    """Retain each complete IEEE designation, including dotted substandard numbers."""
    normalized = text.replace("\u2010", "-").replace("\u2011", "-")
    editions = re.finditer(r"\bIEEE\s+(?:(Std\.?)\s+)?(\d+(?:\.\d+)*-\d{4})(?![\w-]|\.\d)", normalized, re.IGNORECASE)
    return {edition[2] for edition in editions if not require_std or edition[1]}


def _issuer_anchor(claims: str, primary: dict[str, Any], excerpt: str, printed: AbstractSet[str], expected: str) -> bool:
    """Bind the cited edition to a primary designation and independently to the cited DOI."""
    year = primary["publication_year"]
    local = {edition for edition in _standard_editions(claims, require_std=True) if edition.endswith("-" + year)}
    editions = _standard_editions(excerpt)
    if len(local) != 1 or local != editions:
        return False
    if printed:
        return printed == {expected}
    crossref = primary.get("edition_record")
    if not crossref or crossref.get("authority") not in {"standards-body", "publisher"}:
        return False
    require_schema_definition(crossref["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    document = bibliography.PrimaryDocument.parse(_retained_record(crossref, _RecordRole.EDITION))
    citation = document.select(crossref["excerpt"])
    if document.head and document.head.doi != expected:
        return False
    return citation.printed == {expected} and _standard_editions(citation.text) == local


def _primary_identity_anchor(row: ResolvedDoi, primary: dict[str, Any], field: str, listing: bibliography.PublicationPassage) -> bool:
    """Link the retained primary listing to the resolved identifier."""
    printed, excerpt = listing.printed, listing.text
    expected = row.entry.doi.identity
    if field == "issuer-year":
        return _issuer_anchor(row.entry.bibliographic_claims, primary, excerpt, printed, expected)
    if printed:
        return printed == {expected}
    if field == "family-name" and (venue := row.metadata.container) is not None:
        anchor = f" {bibliography.identity_text(html.unescape(venue))} "
        return anchor in f" {bibliography.identity_text(excerpt)} " and anchor in f" {bibliography.identity_text(row.entry.bibliographic_claims)} "
    return False


def _primary_publication_year(excerpt: str, primary: dict[str, Any], venue: str | None, *, require_label: bool = False, online: str | None = None) -> bool:
    """Apply the disposition's evidence policy to independently parsed print, online and labelled dates."""
    dates = bibliography.parse_publication_dates(
        excerpt, title=primary["title"], authors=primary["authors"], venue=venue, archive=primary.get("authority") == "journal-archive"
    )
    if dates is None:
        return False
    year = primary["publication_year"]
    if require_label:
        return year in dates.labelled_print and dates.consistent_with(printed=year, online=year)
    if online is not None:
        return year in dates.printed and dates.consistent_with(printed=year, online=online)
    observed = dates.printed | dates.online
    return len(dates.printed) <= 1 and len(dates.online) <= 1 and year in observed and dates.unlabelled <= observed


def _primary_excerpt(primary: dict[str, Any], *, row: ResolvedDoi, field: str, online: str | None = None) -> None:
    """Bind every disposition to the complete printed identity in the retained source."""
    identity = _primary_identity(primary, row, field)
    content = _retained_record(primary, _RecordRole.PRIMARY)
    expected = row.entry.doi.identity
    metadata = primary.get("kind") == "publisher-metadata"
    if metadata and (field != "year" or primary["authority"] != "publisher" or "excerpt" in primary or "edition_record" in primary or identity.editions):
        _reject("publisher metadata supports only publisher year dispositions")
    try:
        document = bibliography.PrimaryDocument.parse(content)
        listing = None if metadata else document.select(primary["excerpt"])
        document.corroborate(identity, expected, online, listing)
    except ValueError as error:
        _reject(str(error), error)
    if listing is None:
        return
    excerpt = listing.text
    if "venue" in primary and (not row.matches_publisher(identity) or not identity.primary_byline_matches(primary["authors"])):
        _reject("publisher variant requires a matching citation, DOI and complete ordered authors")
    if not _primary_identity_anchor(row, primary, field, listing):
        missing = "DOI"
    elif not _primary_publication_year(excerpt, primary, identity.container, require_label=field == "issuer-year", online=online):
        missing = "publication year"
    else:
        missing = identity.primary_problem(excerpt, archive=primary.get("authority") == "journal-archive", venue=primary.get("venue"))
        if missing is None:
            return
    _reject(f"primary excerpt does not support {missing} for {row.doi}")


def _scholarly_occurrences(check: dict[str, Any], rows: _ReportRows) -> dict[tuple[str, int], dict[str, Any]]:
    """Require an issuer disposition for each incomplete lookup before checking its primary evidence."""
    occurrences = {(bibliography.Doi(item["doi"]).identity, item["line"]): item for item in check["occurrences"]}
    if len(occurrences) != len(check["occurrences"]):
        _reject("scholarly resolution repeats an occurrence")
    for key, row in rows.items():
        if row.complete_lookup:
            continue
        if isinstance(row, ResolvedDoi) and row.metadata.ambiguous_publication_date:
            _reject("ambiguous resolver publication date requires complete resolver metadata")
        if key not in occurrences or occurrences[key]["field"] != "issuer-year":
            _reject("DOI check lacks complete resolver metadata or an issuer-year disposition")
    return occurrences


def _require_complete_executions(resolution: dict[str, Any], original: dict[str, Any]) -> None:
    """A classification correction or reconciliation must account for the same complete execution set."""
    failed = {index for index, execution in enumerate(original["executions"]) if execution["result"] == "failed"}
    covered = [check["execution_index"] for check in resolution["checks"]]
    if original["status"] != "failed" or not failed or len(covered) != len(set(covered)) or set(covered) != failed:
        _reject("scholarly resolution must cover every failed execution exactly once")
    if any(execution["result"] not in {"passed", "failed"} for execution in original["executions"]):
        _reject("unexecuted commands still block scholarly readiness")


def validate_scholarly_doi_resolution(
    resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]], *, control: RunControlBinding | None = None
) -> None:
    """Resolve primary-supported scholarly discrepancies alongside optional software rows."""
    reports = _require_scholarly_lookup(resolution, original, control)
    _verify_dispositions(resolution, original, records, reports)


def _require_scholarly_lookup(resolution: dict[str, Any], original: dict[str, Any], control: RunControlBinding | None) -> list[_Report]:
    """Apply the same sealed-report eligibility rules in delivery and final proof."""
    kind = original.get("failure_kind", "source")
    if kind not in {"source", "inconclusive"} or not resolution["reason"].strip():
        _reject("requires a completed source check and a reviewer rationale")
    _require_complete_executions(resolution, original)
    return [
        inspect_manual_doi_check(original, check["execution_index"], check["original_report"], transport=check.get("transport_recheck"), control=control)
        for check in resolution["checks"]
    ]


def _verify_dispositions(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]], reports: list[_Report]) -> None:
    """Check occurrence coverage and primary evidence after classifying the lookup."""
    for check, report in zip(resolution["checks"], reports, strict=True):
        rows = report.rows
        occurrences = _scholarly_occurrences(check, rows)
        scholarly = set(occurrences)
        if (not scholarly and "transport_recheck" not in check) or any(key not in rows or rows[key].status is AuditStatus.OK for key in scholarly):
            _reject("supply scholarly DOI and line occurrences present in the original report")
        if any(row.mismatched_fields == ("year",) and key not in scholarly for key, row in rows.items()):
            _reject("missing a required year-only DOI occurrence from the original report")
        for key, row in rows.items():
            if key in scholarly:
                _verify_primary(row, occurrences[key])
        software = {key for key, row in rows.items() if row.status is not AuditStatus.OK} - scholarly
        verification = check.get("software_verification")
        if not software and verification is None:
            continue
        if verification is None:
            _reject("unresolved non-scholarly DOI occurrences still block readiness")
        verified = records.get(verification["evidence_id"])
        if verified is None or verified.get("record_type") != "validation" or verified.get("observed_source_state") != original["observed_source_state"]:
            _reject("software follow-up requires accepted evidence from the same captured source")
        followup = _followup(report.plan, verified, verification["execution_index"], verification["report"])
        _compare_reports(rows, followup, scholarly=scholarly)


def _disposition_error(row: DoiResult, occurrence: dict[str, Any] | None) -> str | None:
    """Expose the failing verification step without echoing file paths or evidence."""
    from review_graph_publisher import PublicationError  # noqa: PLC0415 - optional primary evidence readers

    if occurrence is None:
        return "No disposition submitted."
    try:
        _verify_primary(row, occurrence)
    except _RecordDigestError as error:
        return error.diagnostic
    except PublicationError as error:
        return str(error)
    except OSError:
        return "The retained primary record could not be read."
    except KeyError, TypeError, ValueError:
        return "Primary evidence did not verify the submitted disposition."
    return None


def _partial_dispositions(rows: _ReportRows, check: dict[str, Any] | None) -> dict[str, Any]:
    """Diagnose individual occurrences without granting validator-wide reconciliation."""
    occurrences: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for item in check["occurrences"] if check is not None else ():
        identity = (bibliography.Doi(item["doi"]).identity, item["line"])
        occurrences.setdefault(identity, []).append(item)
    accepted, unresolved = [], []
    for key, row in rows.items():
        if row.status is AuditStatus.OK:
            continue
        submitted = occurrences.pop(key, [])
        diagnostic = (
            "Multiple dispositions submitted for this occurrence." if len(submitted) > 1 else _disposition_error(row, submitted[0] if submitted else None)
        )
        if diagnostic is None:
            accepted.append(submitted[0])
        else:
            unresolved.append(
                {"doi": row.doi, "line": row.line, "status": row.status.value, "mismatched_fields": list(row.mismatched_fields), "diagnostic": diagnostic}
            )
    for key, submitted in occurrences.items():
        diagnostic = "This occurrence already passed." if key in rows else "No occurrence matches this DOI and line."
        unresolved.extend(
            {"doi": item["doi"], "line": item["line"], "status": "OK" if key in rows else "unknown", "mismatched_fields": [], "diagnostic": diagnostic}
            for item in submitted
        )
    return {"accepted_dispositions": accepted, "unresolved_occurrences": unresolved}


def _delivery_error(error: Exception) -> str:
    """Do not propagate paths or source text from I/O, decoder or schema errors."""
    if isinstance(error, OSError) or isinstance(error.__cause__, OSError):
        return "The retained DOI evidence could not be read."
    if isinstance(error, _EvidenceError) and error.__cause__ is None:
        return str(error).removeprefix(_SOFTWARE_PREFIX)
    return "The retained DOI evidence could not be verified."


def _delivery_doi_checks(
    original: dict[str, Any], checks: list[dict[str, Any]], control: RunControlBinding | None, *, reconciled: bool
) -> list[dict[str, Any]]:
    """Discover failed DOI reports from the execution, independently of the submitted coverage."""
    results = []
    for index, execution in enumerate(original["executions"]):
        if execution["result"] != "failed" or not original.get("doi_plans"):
            continue
        result = {"execution_index": index, "exit_code": execution["exit_code"]}
        try:
            _execution(original, index, "failed")
            plan = _bound_plan(original, execution)
            artifact = _bound_report(original, execution, plan)
            if artifact is None:
                msg = "no unambiguous DOI report for the failed execution"
                raise ValueError(msg)
            path = artifact["path"]
            result["original_report"] = path
            result["report_digest"] = artifact["artifact_digest"]
            matches = [check for check in checks if check["execution_index"] == index]
            check = matches[0] if len(matches) == 1 and matches[0]["original_report"] == path else None
            report = _admit_report(original, plan, artifact)
            if control is not None and (retry := report.recheck):
                result["transport_recheck"], report = _transport_status(retry, retry.execution(control, index), report, check)
            if reconciled:
                if check is None:
                    msg = "scholarly resolution must name the executed DOI report"
                    raise ValueError(msg)
                result.update(accepted_dispositions=check["occurrences"], unresolved_occurrences=[])
                if "software_verification" in check:
                    result["software_verification"] = check["software_verification"]
            else:
                result.update(_partial_dispositions(report.rows, check))
        except (KeyError, OSError, TypeError, ValueError) as error:
            if reconciled:
                raise
            result["error"] = _delivery_error(error)
        results.append(result)
    return results


def _transport_status(retry: TransportRecheck, execution: TransportExecution, report: _Report, check: dict[str, Any] | None) -> tuple[dict[str, Any], _Report]:
    """Expose the single next action or retained attempt without triggering any lookup."""
    result: dict[str, Any] = {"occurrences": retry.binding["occurrences"]}
    if not any(path.exists(follow_symlinks=False) for path in (retry.path, execution.reservation, execution.completion)):
        return {**result, "operation": "recheck-doi-transport", "status": "available"}, report
    try:
        reference = (check or {}).get("transport_recheck") or execution.recorded_reference()
        verified = report.with_recheck(reference, execution)
    except OSError, TypeError, ValueError:
        return {**result, "status": "unresolved"}, report
    return {**result, "status": "verified", "reference": reference}, verified


def delivery_doi_review(
    original: dict[str, Any], resolution: dict[str, Any] | None, records: dict[str, dict[str, Any]], *, control: RunControlBinding | None = None
) -> dict[str, Any]:
    """Only the full synthesis verifier can discharge a failed local DOI check."""
    review = {"evidence_id": original["evidence_id"], "artifact_digest": original["artifact_digest"], "reconciled": False}
    checks = []
    if resolution is not None:
        checks = resolution["checks"]
        review["reason"] = resolution["reason"]
        try:
            reports = _require_scholarly_lookup(resolution, original, control)
            # Independent issuer evidence reconciles readiness without
            # reclassifying a genuinely incomplete resolver observation.
            if original.get("failure_kind") == "inconclusive" and all(
                report.recheck is None and all(row.complete_lookup for row in report.rows.values()) for report in reports
            ):
                review["verified_failure_kind"] = "source"
            _verify_dispositions(resolution, original, records, reports)
            return {**review, "reconciled": True, "checks": _delivery_doi_checks(original, checks, control, reconciled=True)}
        except (KeyError, OSError, TypeError, ValueError) as error:
            review["error"] = _delivery_error(error)
    return {**review, "checks": _delivery_doi_checks(original, checks, control, reconciled=False)}
