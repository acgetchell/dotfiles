#!/usr/bin/env python3
"""Validate DOI metadata against Markdown bibliography entries.

The default checker is dependency-free; --citation-cff additionally uses PyYAML.
It verifies that DOI labels resolve
through DOI content negotiation and compares resolved titles, authors, and years
with the local bibliography text, catching the common trust failure where a live
DOI points to an unrelated paper.
"""

import argparse
import base64
import json
import math
import re
import ssl
import sys
import urllib.request
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unicodedata import normalize
from urllib.parse import quote, unquote

from bibliography_context import (
    DOI_CASE,
    DOI_URL,
    Doi,
    SoftwareCitation,
    collect_claims,
    collect_entry,
    doi_occurrences,
    identity_text,
    mask_images,
    publication_years,
    reference_definition,
    reference_definitions,
    replace_html_breaks,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from typing import Never


STOPWORDS = {"a", "an", "and", "are", "as", "by", "for", "from", "in", "into", "is", "it", "of", "on", "or", "the", "to", "using", "with"}
_CONTRIBUTOR_ROLE = re.compile(
    r"\b(?:translated|edited|compiled|illustrated|adapted|annotated|revised|translation|foreword|introduction|preface)\W+by\b"
    r"|\(\s*(?:translators?|editors?|compilers?|illustrators?|trans\.?|eds?\.?)\s*\)",
    re.IGNORECASE,
)
_ABBREVIATED_AUTHORS = re.compile(r"\bet\W+al\b|\band\s+others\b|\u2026|\.{3}", re.IGNORECASE)
_MAX_NAME_BACKTRACK_STEPS = 50_000


class AuditStatus(StrEnum):
    """Finite set of validation outcomes emitted by the audit."""

    OK = "OK"
    MISMATCH = "MISMATCH"
    INSUFFICIENT_CONTEXT = "INSUFFICIENT_CONTEXT"
    FAIL = "FAIL"


@dataclass(frozen=True, slots=True)
class DoiEntry:
    """A DOI occurrence and the bibliography entry that claims it."""

    doi: Doi
    line: int
    entry: str
    badge_only: bool = False
    claims: str | None = None
    label_conflicts: tuple[str, ...] = ()

    @property
    def bibliographic_claims(self) -> str:
        """Use parsed visible claims while retaining raw entries for provenance."""
        return self.entry if self.claims is None else self.claims

    @property
    def context_only(self) -> bool:
        """Recognize links and citation pointers without discarding unknown prose."""
        return self._context_only(self.bibliographic_claims, ())

    def _context_only(self, entry: str, pointer_extensions: tuple[str, ...]) -> bool:
        """Strip link syntax while retaining words that can assert an identity."""
        definition = reference_definition(self.entry)
        if definition is not None:
            # Parsed titles are literal text. Keep a caller's extracted pointer
            # suffix instead of restoring the complete citation instructions.
            text = entry if self.claims is not None else definition[2]
        elif self.claims is None:
            text = mask_images(entry, include_links=True)
            text = re.sub(r"\[([^\]]*)\]\([^\s]+\)", r"\1", text)
            text = replace_html_breaks(text)
        else:
            text = entry
        if definition is None:
            text = re.sub(
                r"^If you use this library in academic work, please cite it using\s+CITATION\.cff"
                r"(?:\s+\(or GitHub's \"Cite this repository\" feature\))?\.\s*",
                "",
                text,
                flags=re.IGNORECASE,
            )
        text = DOI_URL.sub(lambda match: unquote(match[1], errors="surrogateescape"), text)
        text = text.translate(DOI_CASE).replace(self.doi.identity, "")
        text = re.sub(r"CITATION\.cff", "", text, flags=re.IGNORECASE)
        # A deliberately small vocabulary: unknown names, dates, and titles must
        # go through the ordinary bibliography checks, never a canonical bypass.
        pointer_words = {
            "doi",
            "see",
            "for",
            "the",
            "this",
            "software",
            "project",
            "citation",
            "citations",
            "canonical",
            "metadata",
            "in",
            "of",
            "to",
            "and",
            "version",
            "concept",
            "citing",
            "cite",
            "please",
            "use",
            "repository",
            "below",
            "above",
            "tagged",
            "release",
            "releases",
            "archive",
            "archived",
            "on",
            "zenodo",
            "under",
            "all",
            "versions",
            "are",
        }
        return set(re.findall(r"\w+", text.casefold())) <= pointer_words.union(pointer_extensions)

    def canonical_pointer_context(self, citation: SoftwareCitation) -> bool:
        """Recognize citation instructions only when their named software agrees."""
        claims = self.bibliographic_claims
        request = re.match(r"If you use (.+?) in your work, cite the software using\s+", claims, flags=re.IGNORECASE)
        if request is None or identity_text(request[1]) not in {identity_text(citation.title), identity_text(citation.title.partition(":")[0])}:
            return False
        return self._context_only(
            claims[request.end() :],
            ("include", "used", "so", "others", "can", "identify", "same", "covers", "specific", "from", "corresponding", "record", "when", "an", "exact"),
        )


def _reported_doi(raw: dict[str, Any]) -> str | None:
    """Return None for an absent CSL DOI field and raise TypeError for a present non-string value."""
    if "DOI" not in raw:
        return None
    value = raw["DOI"]
    if not isinstance(value, str):
        msg = "DOI metadata field DOI must be a string"
        raise TypeError(msg)
    return value


@dataclass(frozen=True, slots=True)
class CslMetadata:
    """Parsed DOI metadata needed for citation relevance checks."""

    title: str
    year: str | None
    container: str | None
    author_families: tuple[str, ...]
    date_provenance: tuple[tuple[str, str], ...] = ()
    authors_complete: bool = False
    reported_doi: str | None = None

    def contradicts_doi(self, expected: Doi) -> bool:
        """A present resolver claim must identify the linked DOI."""
        if self.reported_doi is None:
            return False
        try:
            resolved = Doi.parse(self.reported_doi)
        except ValueError:
            return True
        return resolved.identity != expected.identity

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> CslMetadata:
        """Parse CSL JSON from DOI content negotiation."""
        title = plain_text(raw.get("title"))
        if not title:
            msg = "DOI metadata did not contain a title"
            raise ValueError(msg)

        container = plain_text(raw.get("container-title")) or None
        dates = tuple((field, year) for field in DATE_FIELDS if (year := date_year(raw.get(field))) is not None)
        year = next((year for field, year in dates if field in PUBLICATION_DATE_FIELDS), None)
        raw_authors = raw.get("author")
        authors = author_families(raw_authors)
        authors_complete = isinstance(raw_authors, list) and bool(authors) and len(authors) == len(raw_authors)
        return cls(
            title=title,
            year=year,
            container=container,
            author_families=authors,
            date_provenance=dates,
            authors_complete=authors_complete,
            reported_doi=_reported_doi(raw),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class _DoiReport:
    """Report one occurrence, deriving all resolver fields from its observation."""

    doi: str
    line: int
    status: AuditStatus
    title_score: float | None
    author_score: float | None
    metadata: CslMetadata | None
    message: str
    local_status: AuditStatus | None = None
    canonical_software: SoftwareCitation | None = None
    mismatched_fields: tuple[str, ...] = ()
    local_years: tuple[str, ...] = ()

    def _require_typed_statuses(self) -> None:
        """Require serializable audit outcomes for both the report and any local judgment."""
        if not isinstance(self.status, AuditStatus) or (self.local_status is not None and not isinstance(self.local_status, AuditStatus)):
            msg = "DOI result status and any local status must be AuditStatus values"
            raise ValueError(msg)

    @property
    def resolved_title(self) -> str | None:
        """Return the resolver's title, or None when unavailable."""
        return self.metadata.title if self.metadata is not None else None

    @property
    def resolved_year(self) -> str | None:
        """Return the chosen publication year, or None when unavailable."""
        return self.metadata.year if self.metadata is not None else None

    @property
    def resolved_container(self) -> str | None:
        """Return the resolver's venue, or None when unavailable."""
        return self.metadata.container if self.metadata is not None else None

    @property
    def resolved_authors(self) -> tuple[str, ...]:
        """Return resolver author names in citation order, or an empty tuple."""
        return self.metadata.author_families if self.metadata is not None else ()

    @property
    def date_provenance(self) -> tuple[tuple[str, str], ...]:
        """Return the observed CSL date fields and their years, or an empty tuple."""
        return self.metadata.date_provenance if self.metadata is not None else ()

    def to_json_object(self) -> dict[str, object]:
        """Return a JSON-serializable report object."""
        result: dict[str, object] = {
            "doi": self.doi,
            "line": self.line,
            "status": self.status.value,
            "title_score": self.title_score,
            "author_score": self.author_score,
            "resolved_title": self.resolved_title,
            "resolved_year": self.resolved_year,
            "resolved_container": self.resolved_container,
            "resolved_authors": list(self.resolved_authors),
            "message": self.message,
            "date_provenance": dict(self.date_provenance),
            "mismatched_fields": list(self.mismatched_fields),
            "local_years": list(self.local_years),
        }
        if self.local_status is not None:
            result["local_status"] = self.local_status.value
        if self.canonical_software is not None:
            result["canonical_software"] = self.canonical_software.to_json_object()
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class _ResolutionFailure(_DoiReport):
    """A failed lookup has no resolver observation to reconcile."""

    metadata: None = None

    def __post_init__(self) -> None:
        self._require_typed_statuses()
        if self.metadata is not None or self.status != AuditStatus.FAIL:
            msg = "failed DOI lookup requires FAIL and no resolver metadata"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class _ResolvedDoi(_DoiReport):
    """A bibliographic judgment bound to the metadata actually observed."""

    metadata: CslMetadata

    def __post_init__(self) -> None:
        self._require_typed_statuses()
        if not isinstance(self.metadata, CslMetadata) or self.status == AuditStatus.FAIL:
            msg = "resolved DOI requires its observed metadata and a bibliographic judgment"
            raise ValueError(msg)


type DoiResult = _ResolutionFailure | _ResolvedDoi


def _positive_timeout(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        msg = f"timeout must be a positive finite number, got {value!r}"
        raise ValueError(msg)
    return value


def _unit_interval(value: float) -> float:
    if isinstance(value, bool) or not 0.0 <= value <= 1.0:
        msg = f"threshold must be a finite value in [0, 1], got {value!r}"
        raise ValueError(msg)
    return value


def parse_positive_timeout(raw: str) -> float:
    """Parse a positive finite request timeout."""
    value = float(raw)
    try:
        return _positive_timeout(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def parse_unit_interval(raw: str) -> float:
    """Parse a finite threshold in the closed unit interval."""
    value = float(raw)
    try:
        return _unit_interval(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def extract_entries(markdown: str) -> list[DoiEntry]:
    """Return bibliography occurrences in source-line order, with one-based line numbers.

    Collapse case-insensitive repeats of a DOI on the same line. Keep occurrences
    on different lines so each can be checked against its own citation context.
    """
    lines = markdown.splitlines()
    entries: list[DoiEntry] = []
    parsed = reference_definitions(lines)
    for idx, occurrences in doi_occurrences(lines, parsed):
        paragraph = collect_entry(lines, idx, parsed)
        without_badges = mask_images(paragraph, parsed, include_links=True)
        badge_only = without_badges != paragraph and not re.search(r"\w", without_badges)
        claims = collect_claims(lines, idx, parsed, masked_entry=without_badges)
        entries.extend(
            DoiEntry(doi=doi, line=idx + 1, entry=paragraph, badge_only=badge_only, claims=claims, label_conflicts=conflicts)
            for doi, conflicts in occurrences.items()
        )

    return entries


def fetch_csl_json(doi: Doi, timeout: float) -> dict[str, Any]:
    """Fetch a CSL JSON object from doi.org using a socket timeout in seconds."""
    _positive_timeout(timeout)
    request = urllib.request.Request(
        f"https://doi.org/{quote(doi.name, safe='/', errors='surrogateescape')}",
        headers={"Accept": "application/vnd.citationstyles.csl+json", "User-Agent": "scientific-citation-audit/1.0"},
    )
    context = ssl.create_default_context()
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:  # noqa: S310
        payload = response.read().decode("utf-8")
    parsed = json.loads(payload, object_pairs_hook=_unique_csl_fields, parse_constant=_reject_csl_constant)
    if not isinstance(parsed, dict):
        msg = f"DOI metadata response was not a JSON object for {doi.value}"
        raise TypeError(msg)
    return parsed


def _reject_csl_constant(token: str) -> Never:
    """Reject nonstandard numeric tokens in the resolver's JSON response."""
    msg = f"DOI metadata contains an invalid JSON number: {token}"
    raise ValueError(msg)


def _unique_csl_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous resolver fields, including within authors and dates."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        msg = "DOI metadata contains duplicate JSON fields"
        raise ValueError(msg)
    return fields


def plain_text(value: object) -> str:
    """Normalize CSL JSON title/container fields."""
    if isinstance(value, list):
        value = value[0] if value else ""
    if not isinstance(value, str):
        return ""
    # Preserve compact mathematical symbols even when the deposited XML
    # puts italic elements on separate lines. Never collapse adjacent words.
    text = re.sub(r"(?<!\w)(?:<i>)?([A-Za-z])(?:</i>)?\s*<sub>\s*(?:<i>)?([A-Za-z0-9])(?:</i>)?\s*</sub>(?!\w)", r"\1\2", value, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


PUBLICATION_DATE_FIELDS = ("published-print", "published", "published-online", "issued")
DATE_FIELDS = (*PUBLICATION_DATE_FIELDS, "created", "deposited", "indexed", "updated")


def date_year(issued: object) -> str | None:
    """Return the four-digit year from the first CSL date part, or None if unusable."""
    if not isinstance(issued, dict):
        return None
    parts = issued.get("date-parts")
    if not isinstance(parts, list) or not parts:
        return None
    first_part = parts[0]
    if not isinstance(first_part, list) or not first_part:
        return None
    year = first_part[0]
    if type(year) in {int, str} and re.fullmatch(r"[1-9][0-9]{3}", str(year)):
        return str(year)
    return None


def issued_year(data: dict[str, Any]) -> str | None:
    """Return the CSL issued year, or None when it is absent or malformed."""
    return date_year(data.get("issued"))


def author_families(value: object) -> tuple[str, ...]:
    """Extract normalized author family names from CSL metadata."""
    if not isinstance(value, list):
        return ()
    families: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        family = item.get("family") or item.get("literal") or item.get("name")
        normalized = plain_text(family) if isinstance(family, str) else ""
        if identity_text(normalized):
            families.append(normalized)
    return tuple(families)


def tokens(text: str) -> set[str]:
    """Tokenize text for a conservative metadata-overlap check."""
    words = identity_text(text).replace("_", " ").split()
    return {word for word in words if len(word) > 2 and word not in STOPWORDS}


def title_score(title: str, entry: str) -> float:
    """Return fraction of resolved title tokens present in local entry text."""
    title_tokens = tokens(title)
    if not title_tokens:
        return 0.0
    entry_tokens = tokens(entry)
    return len(title_tokens & entry_tokens) / len(title_tokens)


def _name_coverage(names: list[str], author_text: str) -> float | None:
    """Maximize non-overlapping name matches, deferring ambiguous searches that exceed the work budget."""
    text = identity_text(author_text)
    remaining = Counter(names)
    # Look ahead so overlapping occurrences of the same name remain available.
    spans = sorted(
        (match.start(), match.start() + len(name), name) for name in remaining for match in re.finditer(rf"(?<!\w)(?={re.escape(name)}(?!\w))", text)
    )
    starts = [start for start, _, _ in spans]
    after = [bisect_left(starts, end) for _, end, _ in spans]
    # Bound each suffix by the most disjoint spans it can supply, ignoring name limits.
    capacity = [0] * (len(spans) + 1)
    for i in reversed(range(len(spans))):
        capacity[i] = max(capacity[i + 1], 1 + capacity[after[i]])

    # Missing or underrepresented names also cap the best possible score.
    upper = min(capacity[0], (remaining & Counter(name for _, _, name in spans)).total())
    budget = len(spans) + _MAX_NAME_BACKTRACK_STEPS
    best = 0
    chosen: list[str] = []
    pending = [(0, 0)]
    while pending and best < upper:
        i, prefix = pending.pop()
        # Undo only choices after the fork instead of copying a counter for every conflict.
        while len(chosen) > prefix:
            remaining[chosen.pop()] += 1
        while len(chosen) + capacity[i] > best:
            if not budget:
                return None
            budget -= 1
            name = spans[i][2]
            if not remaining[name]:
                i += 1
                continue
            # A disjoint occurrence can always be taken now. Only conflicts need alternatives.
            if after[i] > i + 1:
                pending.append((i + 1, len(chosen)))
            remaining[name] -= 1
            chosen.append(name)
            best = max(best, len(chosen))
            i = after[i]
    return best / len(names)


def author_score(author_names: Iterable[str], entry: str, title: str) -> float | None:
    """Return the fraction of resolver authors found in the author text before the title.

    A score of 0.0 means no names matched. Return None when there are no usable names
    or the author prefix or overlapping name assignments cannot be resolved.
    """
    names = [identity_text(name) for name in author_names]
    title_pattern = r"\W+".join(re.escape(word) for word in re.findall(r"\w+", normalize("NFC", title)))
    if not names or not all(names) or not title_pattern:
        return None
    entry = normalize("NFC", entry)
    for match in re.finditer(rf"(?<!\w){title_pattern}(?!\w)", entry, flags=re.IGNORECASE):
        author_text = entry[: match.start()].rstrip(" \t*_`\"'\u201c\u2018[")
        if not any(character.isalpha() for character in author_text):
            continue
        # A title fragment inside a longer local title does not identify where
        # the authors end. Retain initials and author-date punctuation.
        if not author_text.endswith((".", ")")):
            return None
        if _CONTRIBUTOR_ROLE.search(author_text) or _ABBREVIATED_AUTHORS.search(author_text):
            return None
        return _name_coverage(names, author_text)
    return None


def validate_entry(
    entry: DoiEntry,
    timeout: float,
    min_title_score: float,
    fetcher: Callable[[Doi, float], dict[str, Any]] = fetch_csl_json,
    *,
    citation: SoftwareCitation | None = None,
) -> DoiResult:
    """Audit one entry. Invalid timeouts or title thresholds raise ValueError before fetching."""
    _positive_timeout(timeout)
    _unit_interval(min_title_score)
    return _audit_entry(entry, timeout, min_title_score, fetcher, citation)


def _audit_entry(
    entry: DoiEntry, timeout: float, min_title_score: float, fetcher: Callable[[Doi, float], dict[str, Any]], citation: SoftwareCitation | None
) -> DoiResult:
    """Include any disagreement between a DOI link and its label in the result."""
    result = _validate_destination(entry, timeout, min_title_score, fetcher, citation)
    if not entry.label_conflicts:
        return result
    details = (*entry.label_conflicts, result.message) if result.status != AuditStatus.OK else entry.label_conflicts
    return replace(
        result,
        status=AuditStatus.FAIL if result.status == AuditStatus.FAIL else AuditStatus.MISMATCH,
        message="; ".join(details),
        mismatched_fields=tuple(dict.fromkeys((*result.mismatched_fields, "doi"))),
    )


def _incomplete_context(metadata: CslMetadata, score: float | None, local_years: tuple[str, ...]) -> list[str]:
    """Distinguish missing resolver fields from ambiguous local citation boundaries."""
    missing = []
    if not metadata.authors_complete:
        missing.append("incomplete resolver authors")
    elif score is None:
        missing.append("ambiguous local author/title boundary or author assignment")
    if metadata.year is None:
        missing.append("missing resolver publication year")
    if not local_years:
        missing.append("missing local publication year")
    return missing


def _validate_destination(
    entry: DoiEntry, timeout: float, min_title_score: float, fetcher: Callable[[Doi, float], dict[str, Any]], citation: SoftwareCitation | None
) -> DoiResult:
    """Resolve the destination independently of the displayed link identifier."""
    try:
        raw = fetcher(entry.doi, timeout)
        metadata = CslMetadata.parse(raw)
    except (HTTPException, OSError, TypeError, ValueError) as exc:
        return _ResolutionFailure(
            doi=entry.doi.value,
            line=entry.line,
            status=AuditStatus.FAIL,
            title_score=None,
            author_score=None,
            metadata=None,
            message=f"{type(exc).__name__}: {exc}",
        )

    publication_dates = {year for field, year in metadata.date_provenance if field in PUBLICATION_DATE_FIELDS}
    conflicts: dict[str, str] = {}
    if len(publication_dates) > 1:
        conflicts["year"] = "resolver publication date fields disagree; inspect primary publication records"
    if metadata.contradicts_doi(entry.doi):
        conflicts["doi"] = "resolved DOI differs from linked DOI"
    if entry.context_only or (citation is not None and entry.canonical_pointer_context(citation)):
        result = _ResolvedDoi(
            doi=entry.doi.value,
            line=entry.line,
            status=AuditStatus.MISMATCH if conflicts else AuditStatus.INSUFFICIENT_CONTEXT,
            title_score=None,
            author_score=None,
            metadata=metadata,
            message="; ".join(conflicts.values())
            or "DOI resolves, but this link supplies no bibliographic context; compare its identity with CITATION.cff or primary metadata",
            mismatched_fields=tuple(conflicts),
        )
        return _reconcile_software(result, citation) if citation is not None else result

    claims = entry.bibliographic_claims
    resolved_title_score = title_score(metadata.title, claims)
    resolved_author_score = author_score(metadata.author_families, claims, metadata.title)
    problems: list[str] = []
    fields: list[str] = []
    local_years = publication_years(claims, entry.doi.value)
    eligible_years = publication_years(claims, entry.doi.value, exclude_title=metadata.title) if local_years else ()
    if resolved_title_score < min_title_score:
        problems.append("resolved title has low overlap with local entry")
        fields.append("title")
    if resolved_author_score is not None and resolved_author_score < 1.0:
        problems.append("one or more resolved authors are missing from the local author list")
        fields.append("authors")
    if metadata.year is not None and eligible_years and metadata.year not in eligible_years:
        problems.append("resolved year does not appear in local entry; reconcile the cited edition or print issue with primary publication records")
        fields.append("year")
    problems.extend(conflicts.values())

    status = AuditStatus.OK if not problems else AuditStatus.MISMATCH
    message = "metadata matches local entry" if not problems else "; ".join(problems)
    if not problems and (missing := _incomplete_context(metadata, resolved_author_score, eligible_years)):
        status = AuditStatus.INSUFFICIENT_CONTEXT
        message = "; ".join([*missing, "manual verification required"])
    return _ResolvedDoi(
        doi=entry.doi.value,
        line=entry.line,
        status=status,
        title_score=resolved_title_score,
        author_score=resolved_author_score,
        metadata=metadata,
        message=message,
        mismatched_fields=tuple(dict.fromkeys((*fields, *conflicts))),
        local_years=local_years,
    )


def reconcile_software(result: DoiResult, metadata: CslMetadata, raw: dict[str, Any], citation: SoftwareCitation) -> DoiResult:
    """Reconcile pre-parsed bibliographic metadata with the DOI claim from its CSL response."""
    if isinstance(result, _ResolutionFailure):
        return result
    if metadata != result.metadata:
        msg = "software reconciliation metadata differs from the resolved DOI observation"
        raise ValueError(msg)
    return _reconcile_software(result, citation, additional_claims=(replace(metadata, reported_doi=_reported_doi(raw)),))


def _reconcile_software(result: _ResolvedDoi, citation: SoftwareCitation, *, additional_claims: tuple[CslMetadata, ...] = ()) -> _ResolvedDoi:
    """Check canonical identity only for entries without bibliographic claims."""
    metadata = result.metadata
    doi_claims = (metadata, *additional_claims)
    problems = [result.message] if result.status == AuditStatus.MISMATCH else []
    if Doi(result.doi).identity != citation.doi.identity:
        problems.append("linked DOI differs from canonical software DOI")
    if any(claim.contradicts_doi(citation.doi) for claim in doi_claims):
        problems.append("resolved DOI differs from canonical software DOI")
    if identity_text(metadata.title) != identity_text(citation.title):
        problems.append("resolved title differs from canonical software title")
    if metadata.author_families and not citation.matches_authors(metadata.author_families):
        problems.append("resolved authors differ from canonical software authors")
    if metadata.year is not None and metadata.year != citation.year:
        problems.append("resolved year differs from canonical software year")
    if problems:
        status, message = AuditStatus.MISMATCH, "; ".join(problems)
    elif any(claim.reported_doi is None for claim in doi_claims) or not metadata.authors_complete or metadata.year is None:
        status, message = AuditStatus.INSUFFICIENT_CONTEXT, "resolved software metadata lacks DOI, authors, or year"
    else:
        status, message = AuditStatus.OK, "software identity matches explicit CITATION.cff metadata"
    return replace(result, status=status, message=message, local_status=result.status, canonical_software=citation)


def validate_entries(
    entries: Iterable[DoiEntry],
    timeout: float,
    min_title_score: float,
    fetcher: Callable[[Doi, float], dict[str, Any]] = fetch_csl_json,
    *,
    citation: SoftwareCitation | None = None,
) -> list[DoiResult]:
    """Return one audit result per entry in input order.

    By default, resolve metadata at doi.org with a request timeout in seconds.
    Reuse a fetcher's returned metadata for the same DOI spelling within this
    call. A fetch that raises leaves the next occurrence free to try again.
    Invalid timeouts or title thresholds raise ValueError before consuming entries.
    """
    _positive_timeout(timeout)
    _unit_interval(min_title_score)
    cache: dict[str, dict[str, Any]] = {}

    def cached_fetcher(doi: Doi, request_timeout: float) -> dict[str, Any]:
        """Reuse successful responses for the same DOI spelling within this audit and let failed fetches be retried."""
        if doi.value not in cache:
            cache[doi.value] = fetcher(doi, request_timeout)
        return cache[doi.value]

    return [_audit_entry(entry, timeout, min_title_score, cached_fetcher, citation) for entry in entries]


def print_text_report(results: Sequence[DoiResult]) -> None:
    """Emit a human-readable TSV-like report."""
    print(f"DOIs checked: {len(results)}")
    for result in results:
        title_score_text = "-" if result.title_score is None else f"{result.title_score:.2f}"
        author_score_text = "-" if result.author_score is None else f"{result.author_score:.2f}"
        print(
            f"{result.status.value}\tline={result.line}\t"
            f"title_score={title_score_text}\tauthor_score={author_score_text}\t"
            f"{result.doi}\t{result.resolved_year or '-'}\t"
            f"{result.resolved_title or '-'}\t{result.message}"
        )


def json_report(markdown: Path, content: bytes, citation: SoftwareCitation | None, results: Sequence[DoiResult]) -> dict[str, object]:
    """Reference exact input bytes by SHA-256 from every occurrence in the report."""
    digest = "sha256:" + sha256(content).hexdigest()
    inputs = {digest: content}
    if citation is not None:
        inputs[citation.digest] = citation.content
    source = {"path": str(markdown.resolve()), "digest": digest}
    return {
        "format": "doi-report-v2",
        "captures": {key: base64.b64encode(data).decode("ascii") for key, data in inputs.items()},
        "results": [{**result.to_json_object(), "source": source.copy()} for result in results],
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("markdown", type=Path, help="Markdown bibliography file to audit")
    parser.add_argument("--timeout", type=parse_positive_timeout, default=20.0, help="per-DOI request timeout in seconds")
    parser.add_argument("--min-title-score", type=parse_unit_interval, default=0.45, help="minimum resolved-title token overlap for OK")
    parser.add_argument("--allow-empty", action="store_true", help="exit successfully when no DOI references are found")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    parser.add_argument("--citation-cff", type=Path, help="explicit canonical software metadata for DOI badges and bare links (requires PyYAML)")
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    """Print the audit report and return 1 if any DOI result needs attention.

    Return 2 for unreadable or invalid audit inputs or an empty bibliography.
    With --allow-empty, an empty bibliography produces an empty report and exits 0.
    """
    args = build_parser().parse_args(argv)

    try:
        markdown_bytes = args.markdown.read_bytes()
        markdown = markdown_bytes.decode("utf-8")
        citation = SoftwareCitation.load(args.citation_cff) if args.citation_cff else None
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"failed to read audit input: {exc}", file=sys.stderr)
        return 2

    entries = extract_entries(markdown)
    if not entries and not args.allow_empty:
        message = f"no DOI references found in {args.markdown}"
        print(message, file=sys.stderr)
        return 2

    results = validate_entries(entries, args.timeout, args.min_title_score, citation=citation)

    if args.json:
        json.dump(json_report(args.markdown, markdown_bytes, citation, results), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print_text_report(results)

    return 1 if any(result.status != AuditStatus.OK for result in results) else 0


def main() -> int:
    """Audit the bibliography named on the command line and return its exit status."""
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
