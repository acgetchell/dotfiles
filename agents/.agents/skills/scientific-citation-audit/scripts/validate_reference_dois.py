#!/usr/bin/env python3
"""Validate DOI metadata against Markdown bibliography entries.

Compare DOI resolver observations with local claims. Explicit software
citations use PyYAML to parse the captured CITATION.cff document.
"""

import base64
import json
import math
import re
import ssl
import urllib.request
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field, replace
from enum import StrEnum
from hashlib import sha256
from http.client import HTTPException
from typing import TYPE_CHECKING, Any, override
from urllib.parse import quote, unquote

from bibliography_context import (
    DOI_CASE,
    DOI_URL,
    BylineMatch,
    CitationYears,
    Doi,
    ParsedCitation,
    PublicationIdentity,
    PublicationMatch,
    SoftwareCitation,
    collect_claims,
    collect_entry,
    display_byline_matches,
    doi_occurrences,
    identity_text,
    mask_images,
    name_coverage_text,
    parse_citation,
    reference_definition,
    reference_definitions,
    replace_html_breaks,
    single_publication_year,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path
    from typing import Never


MIN_TITLE_SCORE = 0.45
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
        if request is None or not citation.matches_title(request[1], allow_short_name=True):
            return False
        return self._context_only(
            claims[request.end() :],
            ("include", "used", "so", "others", "can", "identify", "same", "covers", "specific", "from", "corresponding", "record", "when", "an", "exact"),
        )


def _doi_conflict(reported: object, expected: Doi) -> bool:
    """Keep malformed and contradictory reported identities blocking during audit and replay."""
    if not isinstance(reported, str):
        return True
    try:
        return Doi.parse(reported).identity != expected.identity
    except ValueError:
        return True


def _reported_doi(raw: dict[str, Any]) -> str | None:
    """Return None for an absent CSL DOI field and raise TypeError for a present non-string value."""
    if "DOI" not in raw:
        return None
    value = raw["DOI"]
    if not isinstance(value, str):
        msg = "DOI metadata field DOI must be a string"
        raise TypeError(msg)
    return value


def _date_provenance(raw: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((field, year) for field in DATE_FIELDS if (year := date_year(raw.get(field))) is not None)


def _preferred_year(dates: tuple[tuple[str, str], ...]) -> str | None:
    return next((year for field, year in dates if field in PUBLICATION_DATE_FIELDS), None)


@dataclass(frozen=True, slots=True)
class CslMetadata:
    """Parsed DOI metadata needed for citation relevance checks."""

    title: str
    year: str | None = field(init=False)
    container: str | None
    author_families: tuple[str, ...]
    date_provenance: tuple[tuple[str, str], ...] = field(init=False)
    authors_complete: bool = False
    reported_doi: str | None = None
    display_names: bool = False
    ambiguous_publication_date: bool = field(init=False)
    raw_dates_json: str = "{}"
    given_names: tuple[str, ...] = ()
    has_edition: bool = False

    def __post_init__(self) -> None:
        """Neither live nor retained data can choose dates independently of the observations."""
        raw = json.loads(self.raw_dates_json)
        dates = _date_provenance(raw)
        ambiguous = any(single_publication_year(raw[key]) is None for key in PUBLICATION_DATE_FIELDS if key in raw)
        object.__setattr__(self, "date_provenance", dates)
        object.__setattr__(self, "year", _preferred_year(dates))
        object.__setattr__(self, "ambiguous_publication_date", ambiguous)

    def contradicts_doi(self, expected: Doi) -> bool:
        """A present resolver claim must identify the linked DOI."""
        return self.reported_doi is not None and _doi_conflict(self.reported_doi, expected)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> CslMetadata:
        """Parse CSL JSON from DOI content negotiation."""
        title = plain_text(raw.get("title"))
        if not title:
            msg = "DOI metadata did not contain a title"
            raise ValueError(msg)

        container = plain_text(raw.get("container-title")) or None
        raw_authors = raw.get("author")
        authors = author_families(raw_authors)
        authors_complete = isinstance(raw_authors, list) and bool(authors) and len(authors) == len(raw_authors)
        given = tuple(plain_text(author.get("given")) for author in raw["author"]) if authors_complete else ()
        return cls(
            title=title,
            container=container,
            author_families=authors,
            given_names=given if any(given) else (),
            authors_complete=authors_complete,
            reported_doi=_reported_doi(raw),
            has_edition=bool({"edition", "edition-number", "version"} & raw.keys()),
            display_names=authors_complete and all(not author.get("family") and not author.get("given") for author in raw["author"]),
            raw_dates_json=json.dumps({key: raw[key] for key in DATE_FIELDS if key in raw}, sort_keys=True, allow_nan=False),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class YearDisagreement:
    """One identified publication, with the exact date claims that a reviewer may explain."""

    local: str
    preferred: str
    dates: tuple[tuple[str, str], ...]

    @property
    def required_online_year(self) -> str:
        """An online date must explain the disputed year unless the resolver explicitly identifies it."""
        return dict(self.dates).get("published-online", self.preferred)

    def explains(self, *, field: str, value: str, printed: str) -> bool:
        """A single selected difference must explain all competing resolver dates."""
        dates = dict(self.dates)
        resolver = self.preferred if field == "resolved_year" else dates.get(field)
        if resolver is None or printed != self.local or value != resolver or resolver == printed or dates.get("published-print", printed) != printed:
            return False
        if any(year not in (printed, resolver) for year in dates.values()):
            return False
        return dates.get("published-online") != resolver or all(dates.get(key, printed) == printed for key in ("published", "issued"))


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
    # Derived at comparison time, never accepted from serialized results.
    year_disagreement: YearDisagreement | None = None

    def _require_typed_statuses(self) -> None:
        """Require serializable audit outcomes for both the report and any local judgment."""
        if not isinstance(self.status, AuditStatus) or (self.local_status is not None and not isinstance(self.local_status, AuditStatus)):
            msg = "DOI result status and any local status must be AuditStatus values"
            raise ValueError(msg)

    @property
    def complete_lookup(self) -> bool:
        """An incomplete resolver record cannot establish a completed scholarly lookup."""
        return self.metadata is not None and self.metadata.authors_complete and self.metadata.year is not None and not self.metadata.ambiguous_publication_date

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
            "reported_doi": self.metadata.reported_doi if self.metadata else None,
            "resolved_year": self.resolved_year,
            "resolved_container": self.resolved_container,
            "resolved_authors": list(self.resolved_authors),
            "authors_complete": self.metadata is not None and self.metadata.authors_complete,
            "message": self.message,
            "date_provenance": dict(self.date_provenance),
            "raw_dates": json.loads(self.metadata.raw_dates_json) if self.metadata is not None else {},
            "mismatched_fields": list(self.mismatched_fields),
            "local_years": list(self.local_years),
        }
        if self.metadata is not None and self.metadata.has_edition:
            result["has_edition"] = True
        if self.metadata is not None and any(self.metadata.given_names):
            result["resolved_given_names"] = list(self.metadata.given_names)
        if self.metadata is not None and (self.metadata.display_names or len(self.resolved_authors) > 1):
            result["resolved_display_names"] = self.metadata.display_names
        if self.local_status is not None:
            result["local_status"] = self.local_status.value
        if self.canonical_software is not None:
            result["canonical_software"] = self.canonical_software.to_json_object()
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class _ResolutionFailure(_DoiReport):
    """A failed lookup has no resolver observation to reconcile."""

    lookup_error: str
    metadata: None = None

    @override
    def to_json_object(self) -> dict[str, object]:
        """Retain the diagnostic separately from any assessment of the displayed link."""
        return {**_DoiReport.to_json_object(self), "lookup_error": self.lookup_error}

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
    # A comparison such as x<y>z has no following closing tag.
    text = replace_html_breaks(text)
    if "</" in text:
        tags = re.compile(r"<(/?)([A-Za-z][\w:.-]*)(?:\s+[^<>]*)?>")
        openings: dict[str, list[int]] = {}
        paired: set[int] = set()
        for tag in tags.finditer(text):
            stack = openings.setdefault(tag[2].casefold(), [])
            if not tag[1]:
                stack.append(tag.start())
            elif stack:
                paired.update((stack.pop(), tag.start()))
        text = tags.sub(lambda tag: " " if tag.start() in paired else tag[0], text)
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


def author_families(value: object) -> tuple[str, ...]:
    """Extract normalized author family names from CSL metadata."""
    if not isinstance(value, list):
        return ()
    families: list[str] = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("given", ""), str):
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
    text = name_coverage_text(author_text)
    remaining = Counter(names)
    # Look ahead so overlapping occurrences of the same name remain available.
    spans = sorted(
        (match.start(), match.start() + len(name), name)
        for name in remaining
        for pattern in [r"[ -]".join(map(re.escape, name.split()))]
        for match in re.finditer(rf"(?<![\w-])(?={pattern}(?![\w-]))", text)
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


_BYLINE_CONFLICT = "authors do not match the complete local byline in order"


def _author_assessment(author_names: Iterable[str], citation: ParsedCitation | None, *, display_match: bool | None) -> tuple[float | None, str | None]:
    """Score only a delimited byline. Coverage cannot prove completeness of a display list."""
    if citation is None:
        return None, "could not identify a unique local title boundary"
    names = [identity_text(name) for name in author_names]
    if not names or not all(names):
        return None, None
    prefix = citation.byline
    if _CONTRIBUTOR_ROLE.search(prefix) or _ABBREVIATED_AUTHORS.search(prefix) or not any(char.isalpha() for char in prefix):
        return None, "ambiguous or abbreviated author list"
    if display_match is True:
        return 1.0, None
    score = _name_coverage(names, prefix)
    if display_match is False and score == 1.0:
        return None, _BYLINE_CONFLICT
    return score, None if score is not None else "ambiguous author assignment"


def author_score(author_names: Iterable[str], entry: str, title: str) -> float | None:
    """Return disjoint coverage for supplied names, or None when the boundary or assignment is uncertain."""
    citation = parse_citation(entry, title_hint=title)
    authors = tuple(author_names)
    complete = display_byline_matches(citation.byline, authors) if citation and len(authors) > 1 else None
    return _author_assessment(authors, citation, display_match=complete)[0]


def validate_entry(
    entry: DoiEntry, timeout: float, fetcher: Callable[[Doi, float], dict[str, Any]] = fetch_csl_json, *, citation: SoftwareCitation | None = None
) -> DoiResult:
    """Audit one entry. Invalid timeouts raise ValueError before fetching."""
    _positive_timeout(timeout)
    return _audit_entry(entry, timeout, fetcher, citation)


def _with_label_claims(entry: DoiEntry, result: DoiResult) -> DoiResult:
    """Bind the visible identifier to any outcome, including failed lookups."""
    if not entry.label_conflicts:
        return result
    details = (*entry.label_conflicts, result.message) if result.status != AuditStatus.OK else entry.label_conflicts
    return replace(
        result,
        status=AuditStatus.FAIL if result.status == AuditStatus.FAIL else AuditStatus.MISMATCH,
        message="; ".join(details),
        mismatched_fields=tuple(dict.fromkeys((*result.mismatched_fields, "doi"))),
        year_disagreement=None,
    )


def _incomplete_context(metadata: CslMetadata, author_problem: str | None, local_years: tuple[str, ...]) -> list[str]:
    """Distinguish missing resolver fields from ambiguous local citation boundaries."""
    missing = []
    if not metadata.authors_complete:
        missing.append("incomplete resolver authors")
    elif author_problem is not None:
        missing.append(author_problem)
    if metadata.year is None:
        missing.append("missing resolver publication year")
    if not local_years:
        missing.append("missing local publication year")
    return missing


def _later_online_release(metadata: CslMetadata, years: tuple[str, ...]) -> bool:
    """Only a fully corroborated print year can explain a later online posting without primary review."""
    dates = dict(metadata.date_provenance)
    printed = dates.get("published-print")
    if printed is None or years != (printed,) or dates.get("published") != printed or dates.get("issued") != printed:
        return False
    return not metadata.ambiguous_publication_date and metadata.reported_doi is not None and dates.get("published-online", "") > printed


def _resolver_conflicts(metadata: CslMetadata, doi: Doi) -> dict[str, str]:
    """Preserve discrepancies even if the link has no local bibliographic claims."""
    publication_dates = {year for field, year in metadata.date_provenance if field in PUBLICATION_DATE_FIELDS}
    conflicts: dict[str, str] = {}
    if metadata.ambiguous_publication_date:
        conflicts["year"] = "resolver publication date is ambiguous; inspect primary publication records"
    elif len(publication_dates) > 1:
        conflicts["year"] = "resolver publication date fields disagree; inspect primary publication records"
    if metadata.contradicts_doi(doi):
        conflicts["doi"] = "resolved DOI differs from linked DOI"
    return conflicts


def _publication_identity(metadata: CslMetadata, year: str) -> PublicationIdentity:
    """Use the same complete resolver identity regardless of date provenance."""
    return PublicationIdentity(
        title=metadata.title,
        authors=metadata.author_families,
        year=year,
        container=metadata.container,
        given_names=metadata.given_names,
        display_names=metadata.display_names,
    )


def _audit_entry(entry: DoiEntry, timeout: float, fetcher: Callable[[Doi, float], dict[str, Any]], citation: SoftwareCitation | None) -> DoiResult:
    """Obtain one resolver observation and hand it to the same assessment used on replay."""
    try:
        observation: CslMetadata | str = CslMetadata.parse(fetcher(entry.doi, timeout))
    except (HTTPException, OSError, TypeError, ValueError) as exc:
        observation = f"{type(exc).__name__}: {exc}"
    return _assess_observation(entry, observation, citation)


def _assess_observation(entry: DoiEntry, observation: CslMetadata | str, citation: SoftwareCitation | None) -> DoiResult:
    """Apply the citation and label rules to a resolver record or lookup diagnostic."""
    if isinstance(observation, str):
        if not observation.strip():
            msg = "a failed lookup requires a diagnostic"
            raise ValueError(msg)
        result: DoiResult = _ResolutionFailure(
            doi=entry.doi.value, line=entry.line, status=AuditStatus.FAIL, title_score=None, author_score=None, message=observation, lookup_error=observation
        )
    else:
        result = _assess_destination(entry, observation, citation)
    return _with_label_claims(entry, result)


def _assess_destination(entry: DoiEntry, metadata: CslMetadata, citation: SoftwareCitation | None) -> DoiResult:
    """Apply one decision to live and retained resolver facts, without performing I/O."""
    conflicts = _resolver_conflicts(metadata, entry.doi)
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

    return _compare_citation(entry, metadata, conflicts)


def _retained_observation(row: dict[str, Any]) -> CslMetadata | str:
    """Recover the observation without consulting any reported verdict."""
    if isinstance(error := row.get("lookup_error"), str):
        return error
    authors = row["resolved_authors"]
    given = row.get("resolved_given_names", [])
    title, container, reported = row["resolved_title"], row["resolved_container"], row["reported_doi"]
    raw = row["raw_dates"]
    display = row.get("resolved_display_names", False)
    if (
        not isinstance(row["authors_complete"], bool)
        or not isinstance(authors, list)
        or (row["authors_complete"] and not authors)
        or not all(isinstance(name, str) and identity_text(name) for name in authors)
        or not isinstance(given, list)
        or (given and len(given) != len(authors))
        or not all(isinstance(name, str) for name in given)
        or not isinstance(display, bool)
        or not isinstance(row.get("has_edition", False), bool)
        or (display and any(given))
        or not isinstance(title, str)
        or not title.strip()
        or (container is not None and not isinstance(container, str))
        or (reported is not None and not isinstance(reported, str))
        or not isinstance(raw, dict)
        or raw.keys() - set(DATE_FIELDS)
    ):
        msg = "invalid or incomplete resolver metadata"
        raise ValueError(msg)
    return CslMetadata(
        title=title,
        container=container,
        author_families=tuple(authors),
        given_names=tuple(given),
        authors_complete=row["authors_complete"],
        display_names=display,
        reported_doi=reported,
        raw_dates_json=json.dumps(raw, sort_keys=True, allow_nan=False),
        has_edition=row.get("has_edition", False),
    )


def _replay_difference(expected: dict[str, object], reported: dict[str, Any]) -> str:
    """Describe the discrepancy using field names only, without exposing the source text."""
    changed = sorted(
        key for key in expected.keys() | reported.keys() if expected.get(key) != reported.get(key) or type(expected.get(key)) is not type(reported.get(key))
    )
    if "local_years" in changed:
        return "local publication year differs from captured bibliography context"
    if "resolved_display_names" in changed:
        return "different authors or incomplete contributor classification"
    if "title_score" in changed and "mismatched_fields" in changed:
        return "resolved identity changed or contradicts the captured citation (title_score)"
    if reported.get("mismatched_fields") == ["year"] and "mismatched_fields" in changed:
        return "contradictory year-only disagreement does not reproduce the captured identity"
    return f"changed scholarly validation history or contradictory DOI result ({', '.join(changed)})"


def verify_report_result(entry: DoiEntry, row: dict[str, Any], citation: SoftwareCitation | None) -> DoiResult:
    """Reproduce every judgment from observations. A lookup failure cannot carry resolver facts."""
    if Doi(row["doi"]).identity != entry.doi.identity or type(row["line"]) is not int or row["line"] != entry.line:
        msg = "DOI result identifies a different occurrence"
        raise ValueError(msg)
    try:
        observation = _retained_observation(row)
    except KeyError as error:
        msg = "invalid or incomplete resolver metadata"
        raise ValueError(msg) from error
    result = _assess_observation(entry, observation, citation)
    expected = result.to_json_object()
    reported = {key: value for key, value in row.items() if key not in {"source", "local_claims"}}
    reported["doi"] = expected["doi"]
    if "canonical_software" in reported:
        canonical = reported["canonical_software"]
        if not isinstance(canonical, dict):
            msg = "canonical_software must be a JSON object"
            raise ValueError(msg)
        reported["canonical_software"] = {key: value for key, value in canonical.items() if key != "content_base64"}
    if json.dumps(expected, sort_keys=True, allow_nan=False) != json.dumps(reported, sort_keys=True, allow_nan=False):
        if result.canonical_software is not None and result.status is AuditStatus.MISMATCH:
            raise ValueError(result.message)
        raise ValueError(_replay_difference(expected, reported))
    return result


def _identity_conflicts(match: PublicationMatch | None, author_problem: str | None, *, edition: bool) -> dict[str, str]:
    """Account for non-date evidence before considering any publication-date exception."""
    conflicts = {}
    if match and (title_conflict := match.title_conflict) is not None:
        conflicts["title"] = title_conflict
    if author_problem == _BYLINE_CONFLICT:
        conflicts["authors"] = author_problem
    if edition or (match and match.edition):
        conflicts["edition"] = "verify the cited edition or version independently of its publication date"
    return conflicts


def _year_disagreement(
    metadata: CslMetadata, match: PublicationMatch | None, years: tuple[str, ...], *, authors_covered: bool, fields: tuple[str, ...]
) -> YearDisagreement | None:
    """Only a proven identity and a single local year can reach year-only primary review."""
    if (
        fields != ("year",)
        or not authors_covered
        or not match
        or match.year_conflict()
        or metadata.ambiguous_publication_date
        or metadata.year is None
        or len(years) != 1
    ):
        return None
    dates = tuple((field, year) for field, year in metadata.date_provenance if field in PUBLICATION_DATE_FIELDS)
    return YearDisagreement(local=years[0], preferred=metadata.year, dates=dates)


def _compare_citation(entry: DoiEntry, metadata: CslMetadata, conflicts: dict[str, str]) -> DoiResult:
    """Compare bibliographic claims independently of resolver transport and software pointers."""
    claims = entry.bibliographic_claims
    citation = parse_citation(claims, title_hint=metadata.title)
    resolved_title_score = title_score(metadata.title, claims)
    problems: list[str] = []
    fields: list[str] = []
    years = CitationYears.parse(claims, citation, metadata.title, metadata.container)
    eligible_years = years.eligible
    match_message = "metadata matches local entry"
    year_mismatch = metadata.year is not None and bool(eligible_years) and eligible_years != (metadata.year,)
    identity = _publication_identity(metadata, eligible_years[0] if len(eligible_years) == 1 else metadata.year or "")
    match = identity.assess(citation, years) if citation else None
    display_match = match.byline is BylineMatch.COMPLETE if match and metadata.display_names and len(metadata.author_families) > 1 else None
    resolved_author_score, author_problem = _author_assessment(metadata.author_families, citation, display_match=display_match)
    authors_covered = metadata.authors_complete and resolved_author_score == 1.0
    if match and authors_covered and match.byline is BylineMatch.CONFLICT:
        author_problem = _BYLINE_CONFLICT
    conflicts.update(_identity_conflicts(match, author_problem, edition=metadata.has_edition))
    if "year" in conflicts and not metadata.has_edition and match and authors_covered and len(eligible_years) == 1:
        automatic = (
            not entry.label_conflicts and match.title_problem is None and _later_online_release(metadata, eligible_years) and not years.has_unattributed_years
        )
        if dispute := match.year_conflict(automatic=automatic):
            conflicts[dispute[0]] = dispute[1]
        elif automatic and author_problem is None and set(conflicts) == {"year"}:
            del conflicts["year"]
            match_message = "metadata matches the cited print year; online publication followed later"
    if resolved_title_score < MIN_TITLE_SCORE and (match is None or match.title_problem is not None):
        problems.append("resolved title has low overlap with local entry")
        fields.append("title")
    if resolved_author_score is not None and resolved_author_score < 1.0:
        problems.append("one or more resolved authors are missing from the local author list")
        fields.append("authors")
    if year_mismatch:
        problems.append("reconcile the cited publication years with the resolver and primary publication records")
        fields.append("year")
    problems.extend(conflicts.values())

    status = AuditStatus.OK if not problems else AuditStatus.MISMATCH
    message = match_message if not problems else "; ".join(problems)
    if not problems and (missing := _incomplete_context(metadata, author_problem or (match.title_problem if match else None), eligible_years)):
        status = AuditStatus.INSUFFICIENT_CONTEXT
        message = "; ".join([*missing, "manual verification required"])
    disputed = tuple(dict.fromkeys((*fields, *conflicts)))
    return _ResolvedDoi(
        doi=entry.doi.value,
        line=entry.line,
        status=status,
        title_score=resolved_title_score,
        author_score=resolved_author_score,
        metadata=metadata,
        message=message,
        mismatched_fields=disputed,
        year_disagreement=_year_disagreement(metadata, match, eligible_years, authors_covered=authors_covered, fields=disputed),
        local_years=years.observed,
    )


def _reconcile_software(result: _ResolvedDoi, citation: SoftwareCitation) -> _ResolvedDoi:
    """Check canonical identity only for entries without bibliographic claims."""
    metadata = result.metadata
    problems = [result.message] if result.status == AuditStatus.MISMATCH else []
    if Doi(result.doi).identity != citation.doi.identity:
        problems.append("linked DOI differs from canonical software DOI")
    if metadata.contradicts_doi(citation.doi):
        problems.append("resolved DOI differs from canonical software DOI")
    if not citation.matches_title(metadata.title):
        problems.append("canonical title does not match resolved identity")
    if metadata.author_families and not citation.matches_authors(metadata.author_families, metadata.given_names):
        problems.append("canonical authors do not match resolved identity")
    if metadata.year is not None and metadata.year != citation.year:
        problems.append("resolved year differs from canonical software year")
    if problems:
        status, message = AuditStatus.MISMATCH, "; ".join(problems)
    elif metadata.reported_doi is None or not metadata.authors_complete or metadata.year is None:
        status, message = AuditStatus.INSUFFICIENT_CONTEXT, "resolved software metadata lacks DOI, authors, or year"
    else:
        status, message = AuditStatus.OK, "software identity matches explicit CITATION.cff metadata"
    return replace(result, status=status, message=message, local_status=result.status, canonical_software=citation)


def validate_entries(
    entries: Iterable[DoiEntry], timeout: float, fetcher: Callable[[Doi, float], dict[str, Any]] = fetch_csl_json, *, citation: SoftwareCitation | None = None
) -> list[DoiResult]:
    """Return one audit result per entry in input order.

    By default, resolve metadata at doi.org with a request timeout in seconds.
    Reuse a fetcher's returned metadata for the same DOI spelling within this
    call. A fetch that raises leaves the next occurrence free to try again.
    Invalid timeouts raise ValueError before consuming entries.
    """
    _positive_timeout(timeout)
    cache: dict[str, dict[str, Any]] = {}

    def cached_fetcher(doi: Doi, request_timeout: float) -> dict[str, Any]:
        """Reuse successful responses for the same DOI spelling within this audit and let failed fetches be retried."""
        if doi.value not in cache:
            cache[doi.value] = fetcher(doi, request_timeout)
        return cache[doi.value]

    return [_audit_entry(entry, timeout, cached_fetcher, citation) for entry in entries]


def json_report(markdown: Path, content: bytes, citation: SoftwareCitation | None, results: Sequence[DoiResult]) -> dict[str, object]:
    """Reference exact input bytes by SHA-256 from every occurrence in the report."""
    if any(row.canonical_software is not None and row.canonical_software != citation for row in results):
        msg = "report requires the same CITATION.cff capture used for software reconciliation"
        raise ValueError(msg)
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


if __name__ == "__main__":
    msg = "DOI validation requires a planner-owned doi_check. Direct script and module execution are unsupported."
    raise SystemExit(msg)
