"""Typed bibliography inputs, immutable validation plans and file-based execution."""

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from bibliography_context import Doi, SoftwareCitation
from validate_reference_dois import AuditStatus, DoiEntry, extract_entries, fetch_csl_json, json_report, validate_entries

LOOKUP_TIMEOUT_SECONDS = 20.0

if TYPE_CHECKING:
    from collections.abc import Callable


def _digest(content: bytes) -> str:
    return "sha256:" + sha256(content).hexdigest()


def _path(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\x00\r\n"):
        msg = "DOI inputs and output require literal single-line paths"
        raise ValueError(msg)
    return value


@dataclass(frozen=True, slots=True)
class DoiInputs:
    """The parser receives only resolved input names, with no destination or execution policy."""

    markdown: str
    citation_cff: str | None

    def __post_init__(self) -> None:
        """Disallow relative and overlapping input files even on a direct construction."""
        object.__setattr__(self, "markdown", str(Path(_path(self.markdown))))
        if self.citation_cff is not None:
            object.__setattr__(self, "citation_cff", str(Path(_path(self.citation_cff))))
        paths = self.paths
        if any(".." in path.parts for path in paths):
            msg = "DOI inputs cannot contain parent traversal"
            raise ValueError(msg)
        if not all(path.is_absolute() for path in paths) or len(set(paths)) != len(paths):
            msg = "DOI inputs must have distinct absolute paths"
            raise ValueError(msg)

    @property
    def paths(self) -> tuple[Path, ...]:
        """All source files reserved by this check."""
        markdown = Path(self.markdown)
        return (markdown,) if self.citation_cff is None else (markdown, Path(self.citation_cff))

    @classmethod
    def parse(cls, inputs: object, directory: Path, *, repository_root: Path | None = None) -> DoiInputs:
        """Bind literal requests to their declared working directory."""
        if not directory.is_dir() or directory.resolve() != directory:
            msg = "DOI working directory must be an existing absolute directory at its captured path"
            raise ValueError(msg)
        return cls.resolve(inputs, directory, repository_root=repository_root)

    @classmethod
    def resolve(cls, inputs: object, directory: Path, *, repository_root: Path | None = None) -> DoiInputs:
        """Resolve a recorded spelling without consulting live files during historical replay."""
        if not directory.is_absolute() or not isinstance(inputs, dict) or set(inputs) not in ({"markdown"}, {"markdown", "citation_cff"}):
            msg = "doi_check requires markdown, optional citation_cff and an absolute working directory"
            raise ValueError(msg)
        # Never collapse a parent component before checking the path traversed by the OS.
        paths = {key: str(directory / _path(value)) for key, value in inputs.items()}
        resolved = cls(paths["markdown"], paths.get("citation_cff"))
        if repository_root is not None and any(not path.is_relative_to(repository_root) for path in resolved.paths):
            msg = "DOI inputs must be inside the reviewed repository"
            raise ValueError(msg)
        return resolved


@dataclass(frozen=True, slots=True)
class DoiRequest:
    """Resolved input paths and a reserved output, independent of mutable file contents."""

    markdown: str
    citation_cff: str | None
    report: str

    def __post_init__(self) -> None:
        """Validate serialized paths without following a link or reopening a historical file."""
        inputs = self.inputs
        report = Path(_path(self.report))
        object.__setattr__(self, "markdown", inputs.markdown)
        object.__setattr__(self, "citation_cff", inputs.citation_cff)
        object.__setattr__(self, "report", str(report))
        if not report.is_absolute() or ".." in report.parts or report in inputs.paths:
            msg = "DOI inputs and report must have distinct absolute paths"
            raise ValueError(msg)

    @property
    def inputs(self) -> DoiInputs:
        """Project just the input side of a persisted job."""
        return DoiInputs(self.markdown, self.citation_cff)

    @classmethod
    def reserve(cls, inputs: DoiInputs, *, store: Path, node_id: str, requirement_id: str) -> DoiRequest:
        """Only the planner selects the output. Identical discoveries replay deterministically."""
        key = sha256(json.dumps([node_id, requirement_id, asdict(inputs)], sort_keys=True).encode()).hexdigest()
        return cls(inputs.markdown, inputs.citation_cff, str(store / f"doi-{key}.json"))

    @classmethod
    def from_document(cls, raw: object) -> DoiRequest:
        """Accept exactly one reserved request."""
        if not isinstance(raw, dict) or set(raw) != {"markdown", "citation_cff", "report"}:
            msg = "invalid DOI request"
            raise ValueError(msg)
        request = cls(**raw)
        if asdict(request) != raw:
            msg = "serialized DOI request requires canonical paths"
            raise ValueError(msg)
        return request


@dataclass(frozen=True, slots=True)
class DoiSnapshot:
    """The evidence that can be bound before a requirement ID or report exists."""

    inputs: DoiInputs
    markdown_digest: str
    citation_digest: str | None
    occurrences: tuple[tuple[str, int], ...]

    def to_document(self) -> dict[str, Any]:
        """Persist the source identity independently of a correctable requirement envelope."""
        return {**asdict(self), "occurrences": [list(item) for item in self.occurrences]}


@dataclass(frozen=True, slots=True)
class ParsedBibliography:
    """The source snapshot used by both the manifest builder and the executor."""

    inputs: DoiInputs
    content: bytes
    citation: SoftwareCitation | None
    entries: tuple[DoiEntry, ...]

    @classmethod
    def read(cls, inputs: DoiInputs) -> ParsedBibliography:
        """Read each input once before any lookup or creation of output."""
        markdown = Path(inputs.markdown)
        cff = Path(inputs.citation_cff) if inputs.citation_cff is not None else None
        if any(path.resolve(strict=True) != path or not path.is_file() for path in inputs.paths):
            msg = "DOI inputs require regular files at their captured paths"
            raise ValueError(msg)
        if cff is not None and markdown.samefile(cff):
            msg = "DOI inputs require distinct files"
            raise ValueError(msg)
        return cls.from_bytes(inputs, markdown.read_bytes(), cff.read_bytes() if cff else None)

    @classmethod
    def from_bytes(cls, inputs: DoiInputs, content: bytes, cff: bytes | None) -> ParsedBibliography:
        """Interpret the same source bytes at planning, execution and report replay."""
        if (inputs.citation_cff is None) != (cff is None):
            msg = "missing or unexpected captured CFF bytes"
            raise ValueError(msg)
        citation = SoftwareCitation(inputs.citation_cff, cff) if inputs.citation_cff is not None and cff is not None else None
        entries = tuple(extract_entries(content.decode("utf-8")))
        if not entries:
            msg = "no DOI references in bibliography"
            raise ValueError(msg)
        return cls(inputs, content, citation, entries)

    @property
    def snapshot(self) -> DoiSnapshot:
        """Derive the exact same source binding for retries, plans and execution."""
        return DoiSnapshot(self.inputs, _digest(self.content), self.citation.digest if self.citation else None, self.occurrences)

    @property
    def occurrences(self) -> tuple[tuple[str, int], ...]:
        """Preserve source order and physical line numbers across execution and review."""
        return tuple((entry.doi.identity, entry.line) for entry in self.entries)


def _immutable_occurrence(value: object) -> bool:
    """Exclude mutable pairs before a plan can be hashed or compared."""
    return isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int


@dataclass(frozen=True, slots=True)
class DoiPlan:
    """The whole serializable execution contract. No executable text or resolver results."""

    request: DoiRequest
    markdown_digest: str
    citation_digest: str | None
    occurrences: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        """Reject incomplete plans before publication, restoration or execution."""
        if not isinstance(self.request, DoiRequest):
            msg = "DOI plan requires a reserved request"
            raise TypeError(msg)
        digests = [self.markdown_digest]
        if self.request.citation_cff is not None:
            digests.append(self.citation_digest)
        if (self.request.citation_cff is None) != (self.citation_digest is None) or any(
            not isinstance(item, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", item) for item in digests
        ):
            msg = "DOI plan requires exact source digests"
            raise ValueError(msg)
        if (
            not isinstance(self.occurrences, tuple)
            or not self.occurrences
            or any(not _immutable_occurrence(item) for item in self.occurrences)
            or any(line < 1 or Doi(quote(doi, safe="/", errors="surrogateescape")).identity != doi for doi, line in self.occurrences)
            or len(set(self.occurrences)) != len(self.occurrences)
        ):
            msg = "DOI plan requires unique bibliography occurrences"
            raise ValueError(msg)

    @classmethod
    def build(cls, request: DoiRequest, parsed: ParsedBibliography) -> DoiPlan:
        """Bind the complete ordered inventory independently of resolver outcomes."""
        if request.inputs != parsed.inputs:
            msg = "parsed bibliography does not match the reserved input paths"
            raise ValueError(msg)
        snapshot = parsed.snapshot
        return cls(request, snapshot.markdown_digest, snapshot.citation_digest, snapshot.occurrences)

    @property
    def snapshot(self) -> DoiSnapshot:
        """Return the source identity originally approved for this job."""
        return DoiSnapshot(self.request.inputs, self.markdown_digest, self.citation_digest, self.occurrences)

    def verify_snapshot(self, parsed: ParsedBibliography) -> None:
        """Reject drift using the complete source and occurrence inventory."""
        if self.snapshot != parsed.snapshot:
            msg = "bibliography changed since planning"
            raise ValueError(msg)

    @classmethod
    def from_document(cls, raw: object) -> DoiPlan:
        """Reconstruct a persisted plan without consulting the live checkout."""
        if not isinstance(raw, dict) or set(raw) != {"request", "markdown_digest", "citation_digest", "occurrences"}:
            msg = "invalid DOI plan"
            raise ValueError(msg)
        rows = raw["occurrences"]
        if not isinstance(rows, (list, tuple)) or any(not isinstance(row, (list, tuple)) or len(row) != 2 or not isinstance(row[0], str) for row in rows):
            msg = "invalid DOI occurrence inventory"
            raise ValueError(msg)
        return cls(DoiRequest.from_document(raw["request"]), raw["markdown_digest"], raw["citation_digest"], tuple((row[0], row[1]) for row in rows))

    def to_document(self) -> dict[str, Any]:
        """Serialize the inventory as JSON arrays, including before a persistence round trip."""
        return {**asdict(self), "occurrences": [list(item) for item in self.occurrences]}

    @property
    def operation_id(self) -> str:
        """Opaque receipt key for the graph's common execution ledger."""
        return _digest(json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode())


@dataclass(frozen=True, slots=True)
class DoiEvidence:
    """The observed result and digest of exactly the bytes written by this attempt."""

    exit_code: int
    report_digest: str


def require_fresh_doi_report(path: Path) -> None:
    """Reject any existing destination, including aliases of retained inputs, before a new check can truncate it."""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        msg = f"Cannot verify a fresh DOI report path at {path}. Replan with a fresh report directory."
        raise ValueError(msg) from error
    msg = f"DOI JSON output {path} already exists. Preserve it and replan with a fresh report directory."
    raise ValueError(msg)


def execute_doi(plan: DoiPlan, *, fetcher: Callable[[Doi, float], object] = fetch_csl_json) -> DoiEvidence:
    """Verify the snapshot before contacting a resolver. Never replace an existing artifact."""
    parsed = ParsedBibliography.read(plan.request.inputs)
    plan.verify_snapshot(parsed)
    output = Path(plan.request.report)
    if output.parent.resolve() != output.parent:
        msg = "DOI report directory changed since planning"
        raise ValueError(msg)
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if output.parent.resolve(strict=True) != output.parent:
        msg = "DOI report directory changed during creation"
        raise ValueError(msg)
    require_fresh_doi_report(output)
    # Keep interrupted lookups and partial writes out of the immutable report slot.
    with tempfile.NamedTemporaryFile(dir=output.parent, delete_on_close=False) as stream:
        results = validate_entries(parsed.entries, LOOKUP_TIMEOUT_SECONDS, fetcher, citation=parsed.citation)
        report = json_report(Path(plan.request.markdown), parsed.content, parsed.citation, results)
        content = json.dumps(report, sort_keys=True, allow_nan=False).encode() + b"\n"
        stream.write(content)
        stream.close()
        os.link(stream.name, output)
    return DoiEvidence(int(any(result.status != AuditStatus.OK for result in results)), _digest(content))
