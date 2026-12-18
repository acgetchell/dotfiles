"""Readiness reconciliation for immutable scholarly and software DOI reports."""

__lazy_modules__ = ("review_graph_citations",)

import base64
import html
import re
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict
from unicodedata import normalize

from review_graph_artifact_read import staged_path_identity
from review_graph_citations import DoiPlan, bibliography, extract_entries, require_fresh_doi_report, verify_report_result
from review_graph_git_objects import GitPathIdentity
from review_graph_integrity import SHA256_DIGEST_RE, digest_bytes
from review_graph_results import EvaluationBoundaryError, parse_json_value
from review_graph_reuse import ReviewSourceSnapshot, StagedIndexSnapshot, regular_file_fingerprint, source_snapshot
from review_graph_schema import require_schema_definition
from review_graph_validation_outputs import declared_outputs

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Set as AbstractSet

    from review_graph_plan import ValidationRequirement, ValidationUnit

    from validate_reference_dois import DoiEntry

SYNTHESIS_SCHEMA = Path(__file__).resolve().parents[1] / "references/schemas/synthesis-payload.schema.json"
_SOFTWARE_PREFIX = "software DOI reconciliation: "


class _EvidenceError(ValueError):
    """A verification diagnostic intended for the review summary."""


class _PrimaryDigestError(ValueError):
    """The retained primary record no longer matches the submission."""


def _reject(detail: str) -> ValueError:
    """Give DOI reconciliation failures a consistent diagnostic prefix."""
    return _EvidenceError(_SOFTWARE_PREFIX + detail)


def _execution(record: dict[str, Any], index: int, result: str) -> dict[str, Any]:
    """Select an accepted execution by index and check that its outcome agrees with its exit code."""
    executions = record.get("executions", [])
    if type(index) is not int or not 0 <= index < len(executions):
        msg = "execution index is outside the accepted validator"
        raise _reject(msg)
    execution = executions[index]
    expected_code = 1 if result == "failed" else 0
    if execution["result"] != result or type(execution.get("exit_code")) is not int or execution["exit_code"] != expected_code:
        msg = "requires an exit-1 DOI check and an exit-0 canonical check"
        raise _reject(msg)
    return execution


def _bound_plan(record: dict[str, Any], execution: dict[str, Any]) -> DoiPlan:
    """Bind the execution receipt to the exact source, inventory and output."""
    plans = record.get("doi_plans", {})
    if not isinstance(plans, dict) or execution.get("command") not in plans:
        msg = "missing bound DOI plan for execution"
        raise _reject(msg)
    plan = DoiPlan.from_document(plans[execution["command"]])
    if execution.get("command") != plan.operation_id:
        msg = "DOI execution differs from its bound plan"
        raise _reject(msg)
    return plan


def _input_paths(record: dict[str, Any], execution: dict[str, Any]) -> tuple[Path, Path | None]:
    request = _bound_plan(record, execution).request
    return Path(request.markdown), Path(request.citation_cff) if request.citation_cff is not None else None


def _report_rows(document: object, expected_source: dict[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    """Resolve source references in the versioned DOI report."""
    if not isinstance(document, dict) or document.get("format") != "doi-report-v2":
        msg = "unknown report format"
        raise _reject(msg)
    captures, rows = document.get("captures"), document.get("results")
    if not isinstance(captures, dict) or not isinstance(rows, list):
        msg = "compact report requires captures and results"
        raise _reject(msg)
    decoded = _decode_captures(captures)
    for row in rows:
        if not isinstance(row, dict):
            msg = "invalid compact result"
            raise _reject(msg)
        source = row.get("source")
        if expected_source is not None and source != expected_source:
            msg = "compact report differs from captured Markdown source"
            raise _reject(msg)
        _resolve_capture(source, captures)
        if "canonical_software" in row:
            _resolve_capture(row["canonical_software"], captures)
    return rows, decoded


def _decode_captures(captures: dict[str, Any]) -> dict[str, bytes]:
    """Check every capture against its key, including any unused input."""
    decoded = {}
    for digest, encoded in captures.items():
        try:
            content = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else None
        except ValueError as exc:
            msg = "invalid base64 for retained capture"
            raise _reject(msg) from exc
        if content is None or digest != digest_bytes(content):
            msg = "capture digest mismatch"
            raise _reject(msg)
        decoded[digest] = content
    return decoded


def _resolve_capture(reference: Any, captures: dict[str, str]) -> None:
    """Keep the original encoded capture available to callers inspecting a verified row."""
    if not isinstance(reference, dict) or not isinstance(reference.get("digest"), str) or reference["digest"] not in captures or "content_base64" in reference:
        msg = "missing or invalid compact capture reference"
        raise _reject(msg)
    reference["content_base64"] = captures[reference["digest"]]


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


def _report(record: dict[str, Any], execution: dict[str, Any], path: str, *, markdown: Path | None = None) -> _ReportRows:
    """Require the submitted path to name the one report bound to this execution."""
    plan, artifact = _bound_report(record, execution)
    if artifact is None or artifact["path"] != path:
        msg = "report does not match the bound report destination of the accepted execution"
        raise _reject(msg)
    return _read_report(record, plan, artifact, markdown=markdown)[0]


def _read_report(record: dict[str, Any], plan: DoiPlan, artifact: dict[str, Any], *, markdown: Path | None = None) -> tuple[_ReportRows, dict[str, bytes]]:
    """Verify the bound artifact and replay its judgments from the retained inputs."""
    path = artifact["path"]
    location = _artifact_location(path, _report_root(record) if artifact.get("repository_status") == "ignored" else None)
    if artifact.get("artifact_digest_mode") != "content-sha256-v1" or location is None or location.is_symlink() or not location.is_file():
        msg = "report requires an absolute regular file with a content digest"
        raise _reject(msg)
    try:
        content = location.read_bytes()
        if digest_bytes(content) != artifact["artifact_digest"]:
            msg = "normalized record report bytes changed after validation"
            raise _reject(msg)
        expected = {"path": str(markdown), "digest": record.get("captured_doi_inputs", {}).get(str(markdown))} if markdown is not None else None
        document = parse_json_value(content)
        rows, captures = _report_rows(document, expected)
    except (OSError, EvaluationBoundaryError) as exc:
        raise _reject(f"cannot verify report: {exc}") from exc
    indexed, claims = _inventory(rows, plan, captures)
    _check_assessments(indexed, claims, plan, captures)
    return indexed, captures


type _Inventory = dict[tuple[str, int], DoiEntry]


def _inventory(rows: list[dict[str, Any]], plan: DoiPlan, captures: dict[str, bytes]) -> tuple[_ReportRows, _Inventory]:
    """Require the planned inventory, retained bibliography and actual rows to agree exactly."""
    if not rows:
        msg = "report must contain DOI results"
        raise _reject(msg)
    indexed = {}
    for row in rows:
        if not isinstance(row.get("doi"), str) or type(row.get("line")) is not int or row["line"] < 1:
            msg = "report has an invalid DOI occurrence"
            raise _reject(msg)
        key = (bibliography.Doi(row["doi"]).identity, row["line"])
        if key in indexed:
            msg = "report repeats a DOI occurrence"
            raise _reject(msg)
        indexed[key] = row
    entries = extract_entries(captures[rows[0]["source"]["digest"]].decode("utf-8"))
    claims = {(e.doi.identity, e.line): e for e in entries}
    if tuple(indexed) != plan.occurrences or tuple(claims) != plan.occurrences:
        msg = "DOI check does not cover the captured bibliography. A DOI occurrence is absent or unexpected"
        raise _reject(msg)
    for key, row in indexed.items():
        row["local_claims"] = claims[key].bibliographic_claims
        source = row["source"]
        if source.get("path") != plan.request.markdown or source.get("digest") != plan.markdown_digest:
            msg = "compact report differs from captured Markdown source"
            raise _EvidenceError(msg)
        if (canonical := row.get("canonical_software")) is not None and (
            canonical.get("path") != plan.request.citation_cff or canonical.get("digest") != plan.citation_digest
        ):
            msg = "canonical metadata differs from the captured CFF bytes"
            raise _EvidenceError(msg)
    return indexed, claims


def _check_assessments(indexed: _ReportRows, claims: _Inventory, plan: DoiPlan, captures: dict[str, bytes]) -> None:
    """Reproduce every assessment. No serialized field can grant a primary disposition."""
    citation = None
    try:
        if plan.citation_digest is not None and plan.request.citation_cff is not None:
            if plan.citation_digest not in captures:
                msg = "missing captured CFF bytes"
                raise ValueError(msg)
            citation = bibliography.SoftwareCitation.from_bytes(Path(plan.request.citation_cff), captures[plan.citation_digest])
        for key, row in indexed.items():
            row["assessment"] = verify_report_result(claims[key], row, citation)
    except (KeyError, TypeError, ValueError) as error:
        raise _reject(f"invalid DOI result: {error}") from error


def inspect_manual_doi_check(record: dict[str, Any], index: int, report_path: str, *, markdown: Path | None = None) -> _ReportRows:
    """Establish eligibility for a new canonical check without declaring readiness."""
    if record.get("record_type") != "validation" or record.get("status") != "failed":
        msg = "original evidence must remain a failed validator"
        raise _reject(msg)
    execution = _execution(record, index, "failed")
    rows = _report(record, execution, report_path, markdown=markdown)
    statuses = [row.get("status") for row in rows.values()]
    if any(status not in ("OK", "INSUFFICIENT_CONTEXT", "MISMATCH") for status in statuses) or all(status == "OK" for status in statuses):
        msg = "original report is not a completed DOI metadata check"
        raise _reject(msg)
    return rows


def inspect_canonical_recheck(record: dict[str, Any], request: dict[str, Any], plan: DoiPlan | None) -> None:
    """Limit source-preserving expansion to a canonical check of the same input."""
    inspect_manual_doi_check(record, request["execution_index"], request["original_report"])
    original = _bound_plan(record, _execution(record, request["execution_index"], "failed"))
    if (
        plan is None
        or plan.request.markdown != original.request.markdown
        or plan.request.citation_cff is None
        or plan.markdown_digest != original.markdown_digest
        or plan.occurrences != original.occurrences
    ):
        msg = "recheck must name the original Markdown input and explicit CITATION.cff"
        raise _reject(msg)


def require_staged_doi_inputs(plans: Iterable[DoiPlan], snapshot: ReviewSourceSnapshot) -> None:
    """A worktree lookup can represent a staged review only for matching index inputs."""
    if not isinstance(snapshot, StagedIndexSnapshot):
        return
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
        msg = "checker input is absent from the captured source"
        raise _reject(msg)
    algorithm = GitPathIdentity.parse(captured).algorithm
    if captured not in {regular_file_fingerprint(relative, content, executable=executable, algorithm=algorithm) for executable in (False, True)}:
        msg = "retained input bytes do not match the captured source"
        raise _reject(msg)


def _matches_output(path: str, root: Path | None, output: str) -> bool:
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
        matching = [a.kind for a in unit.allowed_artifacts if _matches_output(a.path, repository_root, output)]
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


def _bound_report(record: dict[str, Any], execution: dict[str, Any]) -> tuple[DoiPlan, dict[str, Any] | None]:
    """Select the unique report artifact named by both the execution and its plan."""
    plan = _bound_plan(record, execution)
    root = _report_root(record)
    artifacts = record["artifacts"]
    matches = [
        item
        for item in artifacts
        if item["kind"] == "report" and item["path"] in execution.get("artifact_paths", []) and _matches_output(item["path"], root, plan.request.report)
    ]
    if len(matches) != 1 or sum(item["path"] == matches[0]["path"] for item in artifacts) != 1:
        return plan, None
    return plan, matches[0]


class AcceptedDoiInputs(TypedDict):
    """Source identities and lookup completeness established by replaying every row."""

    captured_doi_inputs: dict[str, str]
    captured_software_inputs: NotRequired[dict[str, str]]
    doi_lookup_complete: bool


def accepted_doi_inputs(record: dict[str, Any], capture: dict[str, Any], plan: DoiPlan, timed_digest: str) -> AcceptedDoiInputs:
    """Verify a completed execution against one immutable report and one source snapshot."""
    snapshot = source_snapshot(capture)
    snapshot.verify()
    if list(snapshot.source_state) != record["observed_source_state"]:
        msg = "DOI capture differs from observed source state"
        raise _reject(msg)
    (execution,) = record["executions"]
    bound, artifact = _bound_report(record, execution)
    if artifact is None or bound != plan:
        msg = f"{record['status']} DOI validation requires a bound report"
        raise _reject(msg)
    if artifact["artifact_digest"] != timed_digest:
        msg = "normalized record DOI report differs from the timed execution"
        raise _reject(msg)
    rows, captures = _read_report(record, plan, artifact)
    passed = record["status"] == "passed"
    if passed != all(row.get("status") == "OK" for row in rows.values()):
        msg = "DOI report results disagree with the timed outcome"
        raise _reject(msg)
    markdown = Path(plan.request.markdown)
    _verify_captured_input(captures[plan.markdown_digest], markdown, snapshot)
    inputs: AcceptedDoiInputs = {
        "captured_doi_inputs": {str(markdown): plan.markdown_digest},
        "doi_lookup_complete": all(row["assessment"].complete_lookup for row in rows.values()),
    }
    if plan.request.citation_cff is not None and plan.citation_digest is not None:
        cff = Path(plan.request.citation_cff)
        try:
            _verify_captured_input(captures[plan.citation_digest], cff, snapshot)
        except ValueError as error:
            msg = "CFF bytes do not match the captured source"
            raise _reject(msg) from error
        inputs["captured_software_inputs"] = {str(cff): plan.citation_digest}
    return inputs


def _canonical_match(row: dict[str, Any], cff: Path, captured_inputs: dict[str, str]) -> None:
    """Require the already-replayed software judgment to name the same captured file."""
    canonical = row.get("canonical_software")
    if not isinstance(canonical, dict) or canonical.get("path") != str(cff):
        msg = "canonical identity does not name the executed CITATION.cff"
        raise _reject(msg)
    digest = canonical.get("digest")
    if not isinstance(digest, str) or SHA256_DIGEST_RE.fullmatch(digest) is None:
        msg = "canonical metadata has no content digest"
        raise _reject(msg)
    if digest != captured_inputs.get(str(cff)):
        msg = "canonical metadata digest does not match captured CFF bytes"
        raise _reject(msg)


def _verify_pointer_transition(old: dict[str, Any], new: dict[str, Any]) -> None:
    """Canonical metadata can supply missing context only for an otherwise unchanged pointer."""
    if (
        old.get("status") != "INSUFFICIENT_CONTEXT"
        or old.get("mismatched_fields")
        or new.get("status") != "OK"
        or new.get("local_status") != "INSUFFICIENT_CONTEXT"
        or new.get("mismatched_fields")
    ):
        msg = "contradictory local bibliographic claims cannot be reconciled as a canonical software pointer"
        raise _reject(msg)


def _require_same_evidence(old: dict[str, Any], new: dict[str, Any]) -> None:
    """Every recheck must retain the complete parsed observation and its exact source."""
    if old["assessment"].metadata != new["assessment"].metadata:
        msg = "resolved metadata changed between checks; inspect the new identity"
        raise _reject(msg)
    if any(old["source"][key] != new["source"][key] for key in ("path", "digest")):
        msg = "Markdown source changed between checks"
        raise _reject(msg)


def _reconcile_reports(original: dict[str, Any], verified: dict[str, Any], check: dict[str, Any]) -> None:
    """Compare the failed report with its canonical recheck and reject changes in source or resolved identity."""
    old_execution = _execution(original, check["execution_index"], "failed")
    new_execution = _execution(verified, check["verification_execution_index"], "passed")
    old_input, _old_cff = _input_paths(original, old_execution)
    new_input, cff = _input_paths(verified, new_execution)
    if old_input != new_input or cff is None:
        msg = "canonical check must use the original Markdown input and explicit CITATION.cff"
        raise _reject(msg)
    old_rows = inspect_manual_doi_check(original, check["execution_index"], check["original_report"], markdown=old_input)
    new_rows = _report(verified, new_execution, check["verification_report"], markdown=new_input)
    if old_rows.keys() != new_rows.keys():
        msg = "canonical check must cover exactly the original DOI occurrences"
        raise _reject(msg)
    for key, old in old_rows.items():
        new = new_rows[key]
        if new.get("status") != "OK":
            msg = "canonical check has unresolved DOI results"
            raise _reject(msg)
        _require_same_evidence(old, new)
        if old.get("status") == "OK":
            continue
        _verify_pointer_transition(old, new)
        _canonical_match(new, cff, verified.get("captured_software_inputs", {}))


def validate_software_doi_resolution(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    """Bind every failed command to independent passing canonical evidence."""
    if original["status"] != "failed":
        msg = "only a failed validator can carry this resolution"
        raise _reject(msg)
    _require_complete_executions(resolution, original)
    checks = resolution["checks"]
    for check in checks:
        verified = records.get(check["verification_evidence_id"])
        if verified is None or verified.get("record_type") != "validation" or verified["status"] != "passed":
            msg = "verification must reference a passing predecessor validator"
            raise _reject(msg)
        source = original.get("observed_source_state")
        if not source or verified.get("observed_source_state") != source:
            msg = "verification must use the same captured source state"
            raise _reject(msg)
        _reconcile_reports(original, verified, check)


def _match_score(row: dict[str, Any], field: str) -> float:
    """Read a numeric match score in the closed unit interval and reject booleans or missing values."""
    score = row.get(field)
    if not isinstance(score, int | float) or isinstance(score, bool) or not 0 <= score <= 1:
        msg = f"{field} must be a number between 0 and 1"
        raise _reject(msg)
    return float(score)


def _verify_primary(row: dict[str, Any], occurrence: dict[str, Any]) -> None:
    """Verify the primary record and apply the disposition for this resolver defect."""
    authors = row.get("resolved_authors")
    if (
        not isinstance(row.get("resolved_title"), str)
        or not isinstance(authors, list)
        or any(not isinstance(name, str) or not name.strip() for name in authors)
        or not isinstance(row.get("resolved_container"), str | None)
    ):
        msg = "primary evidence requires a recorded resolver identity"
        raise _reject(msg)
    given = row.get("resolved_given_names", [])
    if not isinstance(given, list) or ("resolved_given_names" in row and len(given) != len(authors)) or any(not isinstance(name, str) for name in given):
        msg = "primary evidence requires given names aligned with the recorded authors"
        raise _reject(msg)
    primary = occurrence["primary_record"]
    authorities = {"year": {"publisher", "journal-archive"}, "family-name": {"publisher", "author"}, "issuer-year": {"standards-body"}, "title": {"publisher"}}
    require_schema_definition(primary["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    if primary["authority"] not in authorities.get(occurrence["field"], set()):
        msg = "primary evidence requires an authority appropriate to the disputed field"
        raise _reject(msg)
    date.fromisoformat(primary["retrieved_on"])
    doi = bibliography.Doi
    reported = doi(row["doi"])
    # Retained primary records can contain the exact resolver spelling copied from the report.
    primary_name = reported.name if primary["doi"] == reported.value else primary["doi"]
    if doi.parse(primary_name).identity != reported.identity or (
        occurrence["field"] != "title" and bibliography.title_identity(primary["title"]) != bibliography.title_identity(row["resolved_title"])
    ):
        msg = "primary evidence identifies a different DOI or title"
        raise _reject(msg)
    if occurrence["field"] == "year" and row["assessment"].year_disagreement is None:
        msg = "year-only disposition requires verified publication dates and complete identity"
        raise _reject(msg)
    _primary_excerpt(primary, row=row, field=occurrence["field"], require_print=occurrence["field"] == "year")
    if not occurrence["reviewer"].strip() or not occurrence["reason"].strip():
        msg = "scholarly disagreement requires an explicit reviewer disposition"
        raise _reject(msg)
    if occurrence["field"] != "year":
        _verify_primary_author(row, occurrence)
        return
    _verify_print_year(row, occurrence, authors)


def _verify_print_year(row: dict[str, Any], occurrence: dict[str, Any], authors: list[str]) -> None:
    """Bind the independent primary record to the checker's exact year disagreement."""
    primary = occurrence["primary_record"]
    # Repeated surnames are valid, but a permutation identifies a different byline.
    if occurrence["disposition"] != "retain-local-publication-year" or tuple(map(bibliography.contributor_identity, primary["authors"])) != tuple(
        map(bibliography.contributor_identity, authors)
    ):
        msg = "primary evidence identifies different authors or disposition"
        raise _reject(msg)
    disagreement = row["assessment"].year_disagreement
    if disagreement is None or not disagreement.explains(
        field=occurrence.get("resolver_field", "resolved_year"), value=occurrence["resolver_value"], printed=primary["publication_year"]
    ):
        msg = "publication-year disposition differs from the exact local/resolver disagreement"
        raise _reject(msg)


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


def _title_disposition(row: dict[str, Any], occurrence: dict[str, Any], author: str) -> bool:
    """Require a single explicit family-first author, matching publisher byline and unambiguous date."""
    primary = occurrence["primary_record"]
    year = primary["publication_year"]
    byline = re.fullmatch(r"([^\W\d_]+(?:[ \t]+[^\W\d_]+)*),\s*([^\W\d_]+)", author)
    if byline is None:
        return False
    local_family = bibliography.identity_text(byline[1])
    if re.search(r"\b(?:and|et al)\b", local_family) or list(map(bibliography.identity_text, row["resolved_authors"])) != [local_family]:
        return False
    given, _, family = bibliography.identity_text(primary["authors"][0]).partition(" ")
    local = bibliography.identity_text(byline[2])
    return bool(
        len(given) > 1
        and given.isalpha()
        and family == local_family
        and (local == given or (len(local) == 1 and given.startswith(local)))
        and (not row.get("resolved_given_names") or bibliography.given_matches(given, row["resolved_given_names"][0]))
        and occurrence["disposition"] == "retain-local-title"
        and occurrence["resolver_value"] == row["resolved_title"]
        and row["status"] == "INSUFFICIENT_CONTEXT"
        and row.get("mismatched_fields") == []
        and (row.get("author_score", False) is None or (row.get("authors_complete") is True and _match_score(row, "author_score") == 1.0))
        and row.get("resolved_year") == year
        and row["local_years"] == [year]
        and _deposited_typo(row["resolved_title"], primary["title"])
    )


def _display_byline_disposition(row: dict[str, Any], occurrence: dict[str, Any], author: str) -> bool:
    """Bind an abbreviated first given name only with a complete independent byline."""
    primary = occurrence["primary_record"]
    names = primary["authors"]
    return bool(
        occurrence["field"] == "family-name"
        and occurrence["disposition"] == "retain-local-family-name"
        and row["status"] == "MISMATCH"
        and row.get("mismatched_fields") == ["authors"]
        and row.get("authors_complete") is True
        and row.get("resolved_display_names") is True
        and not any(row.get("resolved_given_names", ()))
        and _match_score(row, "author_score") == (len(names) - 1) / len(names)
        and row["resolved_year"] == primary["publication_year"]
        and row["local_years"] == [primary["publication_year"]]
        and tuple(map(bibliography.contributor_identity, names)) == tuple(map(bibliography.contributor_identity, row["resolved_authors"]))
        and occurrence["resolver_value"] == row["resolved_authors"][0]
        and bibliography.display_byline_matches(author, names, allow_initials=True)
    )


def _verify_primary_author(row: dict[str, Any], occurrence: dict[str, Any]) -> None:
    """Corroborate the author position and title against the captured bibliography."""
    primary = occurrence["primary_record"]
    citation = bibliography.parse_citation(row["local_claims"], title_hint=primary["title"])
    years = bibliography.CitationYears.parse(row["local_claims"], citation, primary["title"], row.get("resolved_container"))
    year = primary["publication_year"]
    if (
        citation is None
        or not citation.quoted
        or not primary["authors"]
        or citation.title_problem(primary["title"], container=row.get("resolved_container")) is not None
        or years.clause_year != year
        or (citation.author_date is not None and citation.author_date != year)
        or _match_score(row, "title_score") < (0.6 if occurrence["field"] == "title" else 0.8)
        or year not in row["local_years"]
        or "resolver_field" in occurrence
    ):
        msg = "primary author disposition requires the same local title and publication year"
        raise _reject(msg)
    author, name = citation.byline, primary["authors"][0]
    if len(primary["authors"]) > 1:
        supported = _display_byline_disposition(row, occurrence, author)
    elif occurrence["field"] == "title":
        supported = _title_disposition(row, occurrence, author)
    elif occurrence["field"] == "family-name":
        family, separator, given = author.partition(",")
        deposited = row.get("resolved_authors")
        supported = (
            occurrence["disposition"] == "retain-local-family-name"
            and row["status"] == "MISMATCH"
            and row.get("mismatched_fields") == ["authors"]
            and _match_score(row, "author_score") == 0
            and row["resolved_year"] == year
            and separator
            and given.strip()
            and family.strip()
            and bibliography.contributor_identity(given + " " + family) == bibliography.contributor_identity(name)
            and deposited == [occurrence["resolver_value"]]
            and row.get("authors_complete") is True
            and bibliography.family_split_matches(name, deposited[0], row.get("resolved_given_names", []))
            and bibliography.identity_text(deposited[0]).endswith(" " + bibliography.identity_text(family))
        )
    else:
        supported = (
            occurrence["disposition"] == "retain-local-issuer-year"
            and occurrence["resolver_value"] is None
            and row["status"] == "INSUFFICIENT_CONTEXT"
            and row.get("mismatched_fields") == []
            and row.get("resolved_year", False) is None
            and row.get("resolved_authors") == []
            and row.get("author_score", False) is None
            and bibliography.contributor_identity(author) == bibliography.contributor_identity(name)
        )
    if not supported:
        msg = "primary author disposition differs from the captured citation or resolver defect"
        raise _reject(msg)


def _retained_primary(record: dict[str, Any]) -> str:
    """Bind either form of primary evidence to the original file bytes."""
    path = Path(record["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        msg = "primary evidence must be an absolute regular file"
        raise _reject(msg)
    content = path.read_bytes()
    if digest_bytes(content) != record["digest"]:
        msg = "primary evidence bytes changed"
        raise _PrimaryDigestError(_SOFTWARE_PREFIX + msg)
    return content.decode("utf-8")


def _primary_identity(primary: dict[str, Any], row: dict[str, Any], field: str) -> bibliography.PublicationIdentity:
    """Bind the same contributor slots and title for every form of primary evidence."""
    return bibliography.PublicationIdentity(
        title=primary["title"],
        authors=tuple(primary["authors"]),
        year=primary["publication_year"],
        container=row.get("resolved_container"),
        given_names=tuple(row.get("resolved_given_names", ())) if field == "year" else (),
        display_names=field != "year" or row.get("resolved_display_names") is True,
    )


def _standard_editions(text: str, *, require_std: bool = False) -> set[str]:
    """Retain each complete IEEE designation, including dotted substandard numbers."""
    normalized = text.replace("\u2010", "-").replace("\u2011", "-")
    editions = re.finditer(r"\bIEEE\s+(?:(Std\.?)\s+)?(\d+(?:\.\d+)*-\d{4})(?![\w-]|\.\d)", normalized, re.IGNORECASE)
    return {edition[2] for edition in editions if not require_std or edition[1]}


def _issuer_anchor(row: dict[str, Any], primary: dict[str, Any], excerpt: str, printed: AbstractSet[str], expected: str) -> bool:
    """Bind the cited edition to a primary designation and independently to the cited DOI."""
    year = primary["publication_year"]
    local = {edition for edition in _standard_editions(row["local_claims"], require_std=True) if edition.endswith("-" + year)}
    editions = _standard_editions(excerpt)
    if len(local) != 1 or local != editions:
        return False
    if printed:
        return printed == {expected}
    crossref = primary.get("edition_record")
    if not crossref or crossref.get("authority") not in {"standards-body", "publisher"}:
        return False
    require_schema_definition(crossref["url"], SYNTHESIS_SCHEMA, "primarySourceUrl")
    document = bibliography.PrimaryDocument.parse(_retained_primary(crossref))
    citation = document.select(crossref["excerpt"])
    if document.head and document.head.doi != expected:
        return False
    return citation.printed == {expected} and _standard_editions(citation.text) == local


def _primary_identity_anchor(row: dict[str, Any], primary: dict[str, Any], field: str, listing: bibliography.PublicationPassage) -> bool:
    """Link the retained primary listing to the resolved identifier."""
    printed, excerpt = listing.printed, listing.text
    expected = bibliography.Doi(row["doi"]).identity
    if field == "issuer-year":
        return _issuer_anchor(row, primary, excerpt, printed, expected)
    if printed:
        return printed == {expected}
    if field == "family-name" and (venue := row.get("resolved_container")):
        anchor = f" {bibliography.identity_text(html.unescape(venue))} "
        return anchor in f" {bibliography.identity_text(excerpt)} " and anchor in f" {bibliography.identity_text(row['local_claims'])} "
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


def _primary_excerpt(primary: dict[str, Any], *, row: dict[str, Any], field: str, require_print: bool = False) -> None:
    """Bind every disposition to the complete printed identity in the retained source."""
    identity = _primary_identity(primary, row, field)
    content = _retained_primary(primary)
    expected = bibliography.Doi(row["doi"]).identity
    online = row["assessment"].year_disagreement.required_online_year if require_print else None
    metadata = primary.get("kind") == "publisher-metadata"
    if metadata and (field != "year" or primary["authority"] != "publisher" or "excerpt" in primary or "edition_record" in primary):
        msg = "publisher metadata supports only publisher year dispositions"
        raise _reject(msg)
    try:
        document = bibliography.PrimaryDocument.parse(content)
        listing = None if metadata else document.select(primary["excerpt"])
        document.corroborate(identity, expected, online, listing)
    except ValueError as error:
        raise _reject(str(error)) from error
    if listing is None:
        return
    excerpt = listing.text
    if not _primary_identity_anchor(row, primary, field, listing):
        missing = "DOI"
    elif not _primary_publication_year(excerpt, primary, row.get("resolved_container"), require_label=field == "issuer-year", online=online):
        missing = "publication year"
    else:
        missing = identity.primary_problem(excerpt, archive=primary.get("authority") == "journal-archive")
        if missing is None:
            return
    msg = f"primary excerpt does not support {missing} for {row['doi']}"
    raise _reject(msg)


def _source_row(row: dict[str, Any], markdown: Path, original: dict[str, Any]) -> dict[str, Any]:
    """Bind the replayed assessment to the accepted bibliography digest."""
    source = row.get("source", {})
    if not isinstance(source, dict):
        msg = "scholarly report has an invalid bibliography source"
        raise _reject(msg)
    if source.get("path") != str(markdown) or source.get("digest") != original.get("captured_doi_inputs", {}).get(str(markdown)):
        msg = "scholarly report is not bound to captured bibliography bytes"
        raise _reject(msg)
    return row


def _year_only(row: dict[str, Any]) -> bool:
    """Identify year-only discrepancies from the checker's structured fields."""
    return bool(row.get("status") == "MISMATCH" and row.get("mismatched_fields") == ["year"])


def _scholarly_occurrences(check: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    """Index dispositions by the same DOI identity and source line as the report."""
    occurrences = {(bibliography.Doi(item["doi"]).identity, item["line"]): item for item in check["occurrences"]}
    if len(occurrences) != len(check["occurrences"]):
        msg = "scholarly resolution repeats an occurrence"
        raise _reject(msg)
    return occurrences


def _require_complete_executions(resolution: dict[str, Any], original: dict[str, Any]) -> None:
    """A classification correction or reconciliation must account for the same complete execution set."""
    failed = {index for index, execution in enumerate(original["executions"]) if execution["result"] == "failed"}
    covered = [check["execution_index"] for check in resolution["checks"]]
    if original["status"] != "failed" or not failed or len(covered) != len(set(covered)) or set(covered) != failed:
        msg = "scholarly resolution must cover every failed execution exactly once"
        raise _reject(msg)
    if any(execution["result"] not in {"passed", "failed"} for execution in original["executions"]):
        msg = "unexecuted commands still block scholarly readiness"
        raise _reject(msg)


def validate_scholarly_doi_resolution(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]]) -> None:
    """Resolve primary-supported scholarly discrepancies alongside optional software rows."""
    reports = _require_scholarly_lookup(resolution, original)
    _verify_dispositions(resolution, original, records, reports)


type _ReportRows = dict[tuple[str, int], dict[str, Any]]


def _require_scholarly_lookup(resolution: dict[str, Any], original: dict[str, Any]) -> list[_ReportRows]:
    """Apply the same sealed-report eligibility rules in delivery and final proof."""
    kind = original.get("failure_kind", "source")
    if kind not in {"source", "inconclusive"} or not resolution["reason"].strip():
        msg = "requires a completed source check and a reviewer rationale"
        raise _reject(msg)
    _require_complete_executions(resolution, original)
    reports = [inspect_manual_doi_check(original, check["execution_index"], check["original_report"]) for check in resolution["checks"]]
    if kind == "inconclusive":
        for rows in reports:
            _verify_completed_lookup(rows)
    return reports


def _verify_dispositions(resolution: dict[str, Any], original: dict[str, Any], records: dict[str, dict[str, Any]], reports: list[_ReportRows]) -> None:
    """Check occurrence coverage and primary evidence after classifying the lookup."""
    for check, rows in zip(resolution["checks"], reports, strict=True):
        execution = _execution(original, check["execution_index"], "failed")
        markdown, _cff = _input_paths(original, execution)
        occurrences = _scholarly_occurrences(check)
        scholarly = set(occurrences)
        if not scholarly or not scholarly <= rows.keys():
            msg = "supply scholarly DOI and line occurrences present in the original report"
            raise _reject(msg)
        if any(_year_only(row) and key not in scholarly for key, row in rows.items()):
            msg = "missing a required year-only DOI occurrence from the original report"
            raise _reject(msg)
        for key, row in rows.items():
            if key in scholarly:
                _verify_primary(_source_row(row, markdown, original), occurrences[key])
        software = {key for key, row in rows.items() if row.get("status") != "OK"} - scholarly
        verification = check.get("software_verification")
        if not software and verification is None:
            continue
        if verification is None:
            msg = "unresolved non-scholarly DOI occurrences still block readiness"
            raise _reject(msg)
        _scholarly_software_followup(verification, original, records.get(verification["evidence_id"]), markdown, rows, occurrences=occurrences)


def _disposition_error(row: dict[str, Any], markdown: Path, original: dict[str, Any], occurrence: dict[str, Any] | None) -> str | None:
    """Expose the failing verification step without echoing file paths or evidence."""
    if occurrence is None:
        return "No disposition submitted."
    try:
        source = _source_row(row, markdown, original)
    except KeyError, OSError, TypeError, ValueError:
        return "The citation could not be verified against the captured bibliography."
    try:
        _verify_primary(source, occurrence)
    except _PrimaryDigestError:
        return "Primary record digest mismatch."
    except OSError:
        return "The retained primary record could not be read."
    except KeyError, TypeError, ValueError:
        return "Primary evidence did not verify the submitted disposition."
    return None


def _partial_dispositions(original: dict[str, Any], index: int, path: str, check: dict[str, Any] | None) -> dict[str, Any]:
    """Diagnose individual occurrences without granting validator-wide reconciliation."""
    execution = _execution(original, index, "failed")
    markdown, _cff = _input_paths(original, execution)
    rows = _report(original, execution, path, markdown=markdown)
    occurrences: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for item in check["occurrences"] if check is not None else ():
        identity = (bibliography.Doi(item["doi"]).identity, item["line"])
        occurrences.setdefault(identity, []).append(item)
    accepted, unresolved = [], []
    for key, row in rows.items():
        if row.get("status") == "OK":
            continue
        submitted = occurrences.get(key, [])
        diagnostic = (
            "Multiple dispositions submitted for this occurrence."
            if len(submitted) > 1
            else _disposition_error(row, markdown, original, submitted[0] if submitted else None)
        )
        if diagnostic is None:
            accepted.append(submitted[0])
        else:
            unresolved.append({field: row.get(field) for field in ("doi", "line", "status", "mismatched_fields")} | {"diagnostic": diagnostic})
    return {"accepted_dispositions": accepted, "unresolved_occurrences": unresolved}


def _delivery_error(error: Exception) -> str:
    """Do not propagate paths or source text from I/O, decoder or schema errors."""
    if isinstance(error, OSError) or isinstance(error.__cause__, OSError):
        return "The retained DOI evidence could not be read."
    if isinstance(error, (_EvidenceError, _PrimaryDigestError)) and error.__cause__ is None:
        return str(error).removeprefix(_SOFTWARE_PREFIX)
    return "The retained DOI evidence could not be verified."


def _delivery_doi_checks(original: dict[str, Any], checks: list[dict[str, Any]], *, reconciled: bool) -> list[dict[str, Any]]:
    """Discover failed DOI reports from the execution, independently of the submitted coverage."""
    results = []
    for index, execution in enumerate(original["executions"]):
        if execution["result"] != "failed" or not original.get("doi_plans"):
            continue
        result = {"execution_index": index, "exit_code": execution["exit_code"]}
        try:
            _, artifact = _bound_report(original, execution)
            if artifact is None:
                msg = "no unambiguous DOI report for the failed execution"
                raise ValueError(msg)
            path = artifact["path"]
            result["original_report"] = path
            result["report_digest"] = artifact["artifact_digest"]
            matches = [check for check in checks if check["execution_index"] == index]
            check = matches[0] if len(matches) == 1 and matches[0]["original_report"] == path else None
            if reconciled:
                if check is None:
                    msg = "scholarly resolution must name the executed DOI report"
                    raise ValueError(msg)
                result.update(accepted_dispositions=check["occurrences"], unresolved_occurrences=[])
                if "software_verification" in check:
                    result["software_verification"] = check["software_verification"]
            else:
                result.update(_partial_dispositions(original, index, path, check))
        except (KeyError, OSError, TypeError, ValueError) as error:
            if reconciled:
                raise
            result["error"] = _delivery_error(error)
        results.append(result)
    return results


def _verify_completed_lookup(rows: _ReportRows) -> None:
    """An inconclusive lookup can be reclassified only with complete metadata."""
    if not all(row["assessment"].complete_lookup for row in rows.values()):
        msg = "inconclusive DOI check lacks complete resolver metadata"
        raise _reject(msg)


def delivery_doi_review(original: dict[str, Any], resolution: dict[str, Any] | None, records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Only the full synthesis verifier can discharge a failed local DOI check."""
    review = {"evidence_id": original["evidence_id"], "artifact_digest": original["artifact_digest"], "reconciled": False}
    checks = []
    if resolution is not None:
        checks = resolution["checks"]
        review["reason"] = resolution["reason"]
        try:
            reports = _require_scholarly_lookup(resolution, original)
            if original.get("failure_kind") == "inconclusive":
                review["verified_failure_kind"] = "source"
            _verify_dispositions(resolution, original, records, reports)
            return {**review, "reconciled": True, "checks": _delivery_doi_checks(original, checks, reconciled=True)}
        except (KeyError, OSError, TypeError, ValueError) as error:
            review["error"] = _delivery_error(error)
    return {**review, "checks": _delivery_doi_checks(original, checks, reconciled=False)}


def _scholarly_software_followup(  # noqa: PLR0913 - bind both source reports and the verified scholarly partition.
    verification: dict[str, Any],
    original: dict[str, Any],
    verified: dict[str, Any] | None,
    markdown: Path,
    rows: dict[tuple[str, int], dict[str, Any]],
    *,
    occurrences: dict[tuple[str, int], dict[str, Any]],
) -> None:
    """Prove only canonical software rows changed in an accepted mixed report."""
    if verified is None or verified.get("record_type") != "validation" or verified.get("observed_source_state") != original["observed_source_state"]:
        msg = "software follow-up requires accepted evidence from the same captured source"
        raise _reject(msg)
    index = verification["execution_index"]
    if type(index) is not int or not 0 <= index < len(verified["executions"]):
        msg = "software follow-up execution index is outside accepted evidence"
        raise _reject(msg)
    new_execution = _execution(verified, index, "passed" if verified["executions"][index]["result"] == "passed" else "failed")
    new_markdown, cff = _input_paths(verified, new_execution)
    new_rows = _report(verified, new_execution, verification["report"], markdown=new_markdown)
    if markdown != new_markdown or cff is None or rows.keys() != new_rows.keys():
        msg = "software follow-up must cover the original input and every occurrence"
        raise _reject(msg)
    for key, old in rows.items():
        new = new_rows[key]
        _require_same_evidence(old, new)
        if key not in occurrences and old.get("status") != "OK":
            _verify_pointer_transition(old, new)
            _canonical_match(new, cff, verified.get("captured_software_inputs", {}))
        elif _scholarly_discrepancy(new) != _scholarly_discrepancy(old):
            msg = "software follow-up changed scholarly validation history"
            raise _reject(msg)


def _scholarly_discrepancy(row: dict[str, Any]) -> tuple[object, object]:
    """Compare outcomes after establishing an identical source and resolver observation."""
    return row["status"], row["mismatched_fields"]
