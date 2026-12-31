"""One separately retained resolver observation for each failed DOI in an immutable report."""

__lazy_modules__ = ("review_graph_citations",)

import os
import re
from dataclasses import asdict, dataclass
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any

import review_graph_citations as citations
from review_graph_control import read_control_document, read_control_file, require_run_control, verify_run_control
from review_graph_files import fsync_directory, publish_bytes_once
from review_graph_integrity import canonical_json, digest_bytes, digest_json
from review_graph_lifecycle import ControlReference, RunControlBinding
from review_graph_results import parse_json_object

if TYPE_CHECKING:
    from collections.abc import Mapping


type Occurrence = tuple[str, int]


@dataclass(frozen=True, slots=True)
class TransportExecution:
    """The coordinator owns both reservation and completion independently of the report directory."""

    control: RunControlBinding
    execution_index: int
    evidence_id: str
    binding_digest: str

    @property
    def reservation(self) -> Path:
        """Share one attempt across every journal in this review."""
        key = digest_json([self.evidence_id, self.execution_index, self.binding_digest])
        return Path(self.control.identity.path).with_name(f"doi-transport-{key[7:]}.json")

    @property
    def completion(self) -> Path:
        """Locate the result in the same coordinator-owned directory."""
        return self.reservation.with_suffix(".completed.json")

    @property
    def request(self) -> dict[str, Any]:
        """Identify this exact execution and the original failed occurrences."""
        return {
            "schema_version": 1,
            "operation": "recheck-doi-transport",
            "run": asdict(self.control.identity),
            "evidence_id": self.evidence_id,
            "execution_index": self.execution_index,
            "binding_digest": self.binding_digest,
        }

    def reserve(self, response: Path) -> int:
        """Commit the reservation only once the external response file has opened."""
        with publish_bytes_once(self.reservation, (canonical_json(self.request) + "\n").encode(), mode=0o444) as created:
            if not created or self.completion.exists(follow_symlinks=False):
                msg = "DOI transport recheck already attempted. Preserve the existing evidence."
                raise ValueError(msg)
            fsync_directory(self.reservation.parent)
            try:
                return os.open(response, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as error:
                msg = "DOI transport response already exists. Preserve the existing evidence."
                raise ValueError(msg) from error

    def complete(self, reference: dict[str, str]) -> None:
        """Publish the exact persisted response identity under coordinator control."""
        document = {**self.request, "response": reference}
        with publish_bytes_once(self.completion, (canonical_json(document) + "\n").encode(), mode=0o444) as created:
            if not created:
                msg = "DOI transport completion already exists. Preserve the existing evidence."
                raise ValueError(msg)
            fsync_directory(self.completion.parent)

    def recorded_reference(self) -> dict[str, str]:
        """Discover the response only from the verified run's completed execution."""
        saved = read_control_document(self.completion)
        reference = ControlReference.from_document(saved.pop("response", None))
        expected = canonical_json(self.request)
        if canonical_json(saved) != expected or canonical_json(read_control_document(self.reservation)) != expected:
            msg = "DOI transport execution record differs from the reserved request"
            raise ValueError(msg)
        return {"path": reference.path, "digest": reference.digest}


def _transport_failure(row: citations.DoiResult) -> bool:
    """Recognize the checker's saved exception types, never an arbitrary mention of a timeout."""
    if isinstance(row, citations.ResolvedDoi):
        return False
    kind, _, detail = row.lookup_error.partition(": ")
    if kind == "URLError":
        # Older reports retained only urllib's rendered exception.
        pattern = (
            r"<urlopen error (?:\[Errno \d+\] )?"
            r"(?:timed out|The read operation timed out|Connection timed out|Connection refused|Connection reset by peer)>"
        )
        return re.fullmatch(pattern, detail) is not None
    return kind in {
        "TimeoutError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "RemoteDisconnected",
        "IncompleteRead",
    }


@dataclass(frozen=True, slots=True)
class TransportRecheck:
    """Derive both the one-use destination and the required evidence from accepted facts."""

    operation_id: str
    report: Path
    report_digest: str
    evidence_id: str
    artifact_digest: str
    source_state: tuple[str, ...]
    occurrences: tuple[Occurrence, ...]

    @classmethod
    def for_report(
        cls, original: dict[str, Any], plan: citations.DoiPlan, artifact: dict[str, Any], rows: Mapping[Occurrence, citations.DoiResult]
    ) -> TransportRecheck | None:
        """Select transport failures only. Metadata problems stay on the ordinary evidence path."""
        failed = tuple(key for key, row in rows.items() if _transport_failure(row))
        if not failed or artifact.get("repository_status") != "outside-repository":
            return None
        return cls(
            plan.operation_id,
            Path(plan.request.report),
            artifact["artifact_digest"],
            original["evidence_id"],
            original["artifact_digest"],
            tuple(original["observed_source_state"]),
            failed,
        )

    @property
    def path(self) -> Path:
        """No caller-selected destination can start a second attempt."""
        return self.report.with_name(f"doi-transport-{self.operation_id[7:]}.json")

    @property
    def binding(self) -> dict[str, Any]:
        """The plan identity includes all source digests, input paths and the ordered inventory."""
        return {
            "format": "doi-transport-v1",
            "operation_id": self.operation_id,
            "report_digest": self.report_digest,
            "evidence_id": self.evidence_id,
            "artifact_digest": self.artifact_digest,
            "source_state": list(self.source_state),
            "policy": {"resolver": "doi.org/csl-json", "timeout_seconds": citations.LOOKUP_TIMEOUT_SECONDS, "attempts": 1},
            "occurrences": [list(key) for key in self.occurrences],
        }

    def execution(self, control: RunControlBinding | None, index: int) -> TransportExecution:
        """Derive the trusted record location from the plan, never from the submitted reference."""
        binding = require_run_control(control)
        verify_run_control(binding)
        return TransportExecution(binding, index, self.evidence_id, digest_json(self.binding))

    def execute(self, rows: Mapping[Occurrence, citations.DoiResult], execution: TransportExecution) -> dict[str, str]:
        """Reserve before network I/O. Failed or interrupted lookups consume the slot."""
        if self.path.resolve() != self.path or digest_bytes(read_control_file(self.report)) != self.report_digest:
            msg = "DOI transport recheck requires the unchanged external report"
            raise ValueError(msg)
        with os.fdopen(execution.reserve(self.path), "wb") as stream:
            observations = {}
            for key in self.occurrences:
                identity = key[0]
                if identity in observations:
                    continue
                try:
                    raw = citations.fetch_csl_json(rows[key].entry.doi, citations.LOOKUP_TIMEOUT_SECONDS)
                    observations[identity] = {"response": raw}
                except (HTTPException, OSError, TypeError, ValueError) as error:
                    observations[identity] = {"failure": type(error).__name__}
            content = (canonical_json({"binding": self.binding, "observations": observations}) + "\n").encode()
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(self.path.parent)
        reference = {"path": str(self.path), "digest": digest_bytes(content)}
        execution.complete(reference)
        return reference

    def replay(
        self,
        reference: dict[str, str],
        rows: Mapping[Occurrence, citations.DoiResult],
        citation: citations.bibliography.SoftwareCitation | None,
        execution: TransportExecution,
    ) -> dict[Occurrence, citations.DoiResult]:
        """Reassess retained observations offline against each original citation, including repeated DOI lines."""
        if reference != execution.recorded_reference() or reference.get("path") != str(self.path):
            msg = "DOI transport evidence does not belong to this report"
            raise ValueError(msg)
        data = read_control_file(self.path)
        if digest_bytes(data) != reference.get("digest"):
            msg = "DOI transport evidence digest mismatch"
            raise ValueError(msg)
        saved = parse_json_object(data)
        observations = saved.get("observations")
        if (
            set(saved) != {"binding", "observations"}
            or canonical_json(saved["binding"]) != canonical_json(self.binding)
            or not isinstance(observations, dict)
            or set(observations) != {key[0] for key in self.occurrences}
        ):
            msg = "DOI transport evidence differs from the failed occurrences or policy"
            raise ValueError(msg)

        def retained(doi: citations.bibliography.Doi, _timeout: float) -> object:
            observation = observations[doi.identity]
            if not isinstance(observation, dict) or set(observation) != {"response"}:
                msg = "No resolver response on the bounded follow-up"
                raise OSError(msg)
            return observation["response"]

        entries = (rows[key].entry for key in self.occurrences)
        results = citations.validate_entries(entries, citations.LOOKUP_TIMEOUT_SECONDS, retained, citation=citation)
        return dict(zip(self.occurrences, results, strict=True))
