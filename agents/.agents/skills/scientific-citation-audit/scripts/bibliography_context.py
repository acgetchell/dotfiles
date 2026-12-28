"""Shared citation identities, Markdown context, and explicit publication-year claims."""

import html
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from enum import Enum, auto
from hashlib import sha256
from html.entities import html5
from html.parser import HTMLParser
from string import ascii_lowercase, ascii_uppercase, punctuation
from typing import TYPE_CHECKING, cast, override
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

_BOUNDARY = re.compile(
    r"^\s*$|^ {0,3}(?:#{1,6}(?:[ \t]|$)"  # Blank lines and ATX headings.
    r"|(?:`{3,}|~{3,})"  # Fenced bibliography blocks retain their physical line numbers.
    r"|(?:=+|-+)[ \t]*$"  # Setext underlines.
    r"|(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$)"  # Thematic breaks.
)
_LIST_ITEM = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")
_LINK_LABEL = re.compile(r"^ {0,3}\[(?!\^)((?:\\.|[^\[\]\\]){1,999})\]:[ \t]*(?:\n[ \t]*)?")
_MARKDOWN_ESCAPE = re.compile(r"\\[" + re.escape(punctuation) + r"]|&(?:#(?:[0-9]{1,7}|[xX][0-9a-fA-F]{1,6})|[a-zA-Z][a-zA-Z0-9]*);")
_DELIMITER_RUN = re.compile(r"\*+|_+")
_URI_AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20<>]*)>")
_HTML_TAG_NAME = r"[a-zA-Z][a-zA-Z0-9-]*"
_HTML_ATTRIBUTE = r"""[ \t\n]+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:[ \t\n]*=[ \t\n]*(?:'[^']*'|"[^"]*"|[^\s"'=<>`]+))?"""
CSL_TAG = re.compile(rf"<(/?)([A-Za-z][\w:.-]*)(?:{_HTML_ATTRIBUTE})*\s*>")
_INLINE_HTML = re.compile(
    rf"<{_HTML_TAG_NAME}(?:{_HTML_ATTRIBUTE})*[ \t\n]*/?>|</{_HTML_TAG_NAME}[ \t\n]*>"
    r"|<!--(?:>|->|[\s\S]*?-->)|<\?[\s\S]*?\?>|<!\[CDATA\[[\s\S]*?\]\]>|<![A-Z]+(?:[ \t\n]+[^>]*)?>"
)
_HTML_BREAK = re.compile(r"<br(?=[ \t\n/>])", re.ASCII | re.IGNORECASE)


DOI_RESOLVER = r"(?ai:https?://(?:dx\.)?doi\.org/)"
DOI_URL = re.compile(DOI_RESOLVER + r"([^\s?#]+)(?:[?#]\S*)?", re.IGNORECASE)
_DOI_AUTOLINK = re.compile(r"<" + DOI_RESOLVER + r"([^<>\x00-\x20]+)>", re.IGNORECASE)
DOI_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)
_DOI_PREFIX = r"10\.[0-9]{4,9}(?:\.[0-9]+)*/"
DISPLAYED_DOI = re.compile(rf"(?<![\w/])(?:{DOI_RESOLVER}(?P<path>\S+)|(?P<bare>{_DOI_PREFIX}\S+))")


def _without_identifiers(text: str) -> str:
    """Remove complete DOI autolinks before masking plain resolver URLs and bare names."""
    return DISPLAYED_DOI.sub(" ", _DOI_AUTOLINK.sub(" ", text))


@dataclass(frozen=True, slots=True)
class Doi:
    """A resolver-path spelling of a DOI. Bare names enter through parse()."""

    value: str

    def __post_init__(self) -> None:
        """Check the resolver-path representation after parsing or replacement."""
        if not isinstance(self.value, str) or not self.value:
            msg = "DOI label was empty"
            raise ValueError(msg)
        if any(char.isspace() for char in self.value):
            msg = f"DOI label contains whitespace: {self.value!r}"
            raise ValueError(msg)
        if not self.name.startswith("10."):
            msg = f"DOI label must start with '10.': {self.value!r}"
            raise ValueError(msg)

    @property
    def name(self) -> str:
        """Return the literal DOI name, decoding the resolver path exactly once."""
        return unquote(self.value, errors="surrogateescape")

    @property
    def identity(self) -> str:
        """Compare DOI spellings across case and URL percent encoding."""
        return self.name.translate(DOI_CASE)

    @classmethod
    def parse(cls, raw: str) -> Doi:
        """Parse a raw DOI-ish string into a non-empty DOI label."""
        value = raw.strip()
        resolver = re.match(DOI_RESOLVER, value, flags=re.ASCII | re.IGNORECASE)
        value = value[resolver.end() :].partition("#")[0].partition("?")[0] if resolver else value.replace("%", "%25")
        return cls(value)


def identity_text(value: str) -> str:
    """Normalize punctuation and case without dropping identity-bearing words."""
    return re.sub(r"\W+", " ", unicodedata.normalize("NFC", value).casefold()).strip()


TITLE_CONTINUATION = "publication details cannot account for the complete text following the resolved title"
OPERATOR_CONFLICT = "mathematical operators differ in the local and resolved titles"


def _title_symbol(char: str) -> bool:
    """Keep symbols, marks and brackets, including at the edges of an unquoted title."""
    category = unicodedata.category(char)
    return char in "_-*/#^%‰‱!|'\u2019\u2032\u2033·" or category in {"Ps", "Pe"} or category.startswith(("S", "M"))


def title_identity(title: str, *, short_name: bool = False) -> str:
    """Preserve mathematical syntax. Only top-level prose punctuation separates words."""
    text = unicodedata.normalize("NFC", title).casefold()
    # A typographic hyphen in a compound is distinct from a mathematical minus.
    text = re.sub(r"(?<=\d)[\u2010\u2011](?=d\b)|(?<=[^\W\d_]{2})[\u2010\u2011](?=\s+(?:and|or)\b)", "-", text)
    text = re.sub(r"(?<=[^\W\d_])[\u2010\u2011](?=[^\W\d_]{2})|(?<=[^\W\d_]{2})[\u2010\u2011](?=[^\W\d_])", "-", text)
    text = text.translate(_TITLE_TRANSLATION)
    text = re.sub(r"(?<=\d)\s*:\s*(?=\d)", ":", text)
    tokens = []
    depth = 0
    for match in re.finditer(r"\d+(?:\.\d+)+|(?P<operand>\.\d+|(?<=\d):(?=\d))|\w+|\S", text):
        if short_name and match[0] == ":" and not depth and not match["operand"]:
            break
        token = match[0]
        category = unicodedata.category(token[0])
        if depth or token[0].isalnum() or _title_symbol(token[0]) or match["operand"]:
            tokens.append(token)
        if category == "Ps":
            depth += 1
        elif category == "Pe" and depth:
            depth -= 1
    return " ".join(tokens)


_TITLE_TRANSLATION = str.maketrans({"'": "\u2032", "\u2019": "\u2032"})


_PAGE_LABEL = r"(?:pp?|pages?)"
_VOLUME_LABEL = r"(?:vol(?:ume)?|no|number|issue|article)"
_LOCATOR_LABEL = rf"(?:{_PAGE_LABEL}|{_VOLUME_LABEL})"
# A spaced four-digit parenthesis is a date, a compact parenthesis is an issue.
_VOLUME = r"\b\d+(?:\.\d+|\(\d+\)|\s+\(\d{1,3}\)|\s*\[\d+\])?"
_PAGINATION = rf"(\b{_PAGE_LABEL}\b\.?\s*:?\s*|{_VOLUME}\s*\(\d{{4}}\)\s*[:,]\s*|{_VOLUME}\s*:\s*)"

NUMBERED_ISSUE = r"\bVolume\s+\d+\s*,\s*([12]\d{3})\s*[-\u2013\u2014]\s*Issue\s+\d+\b(?!\s*[/\u2013\u2014-]\s*\d)"
# Treat punctuation and symbols as possible contributor boundaries unless
# they belong inside a name (initials, apostrophes, hyphens and combining marks).
_PERSONAL_NAME = re.compile(r"[^\W\d_]+(?:[.'\u2019\u2010\u2011 -]+[^\W\d_]+)*\.?")
_AUTHOR_SEPARATOR = re.compile(r"\s*([^\w\s.'\u2019\u2010\u2011-])\s*(?:(?:and|&)\s+)?|\s+and\s+", re.IGNORECASE)


def _byline_parts(text: str) -> list[str]:
    """Keep the exact delimiters between contributor spans, including in corporate names."""
    pieces = []
    start = 0
    for match in _AUTHOR_SEPARATOR.finditer(text):
        if match[1] and unicodedata.category(match[1]).startswith("M"):
            continue
        pieces.extend((text[start : match.start()], match[0].strip()))
        start = match.end()
    pieces.append(text[start:])
    return pieces


_ORDINALS: tuple[str, ...] = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
_EDITION = re.compile(
    rf"\b(?:(?P<number>\d+(?:st|nd|rd|th)?|{'|'.join(_ORDINALS)})\s+(?:edition|edn|ed)\b\.?"
    r"|(?:version\s*:?\s*v?|v)(?P<version>\d+(?:\.\d+)*(?:[-+][\w.-]*\w)?)(?![\w+-])"
    r"|(?P<unknown>edition|edn|ed|version|revised|reprint)\b)",
    re.IGNORECASE,
)


def edition_number(value: str) -> str:
    """Normalize written and numeric ordinals without collapsing different editions."""
    value = value.lower().strip()
    if (description := _EDITION.fullmatch(value)) and description["number"]:
        value = str(description["number"])
    if value in _ORDINALS:
        return str(_ORDINALS.index(value) + 1)
    return re.sub(r"(?<=\d)(st|nd|rd|th)$", "", value)


@dataclass(frozen=True, slots=True)
class BookImprint:
    """A complete printed imprint, with any series, city and ISBN kept separate."""

    publisher: str
    year: str
    city: str | None
    series: str | None
    isbn: str | None


@dataclass(frozen=True, slots=True)
class Chapter:
    """A named volume in a numbered series, following a closed chapter title."""

    proceedings: str
    conference: str | None
    series: str
    volume: str
    publisher: str
    year: str
    pages: tuple[str, str]


@dataclass(frozen=True, slots=True)
class JournalIssue:
    """Print coordinates which can link an older article to a later registration."""

    journal: str
    volume: str
    issue: str
    year: str
    pages: tuple[str, str]


type Publication = BookImprint | Chapter | JournalIssue


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedCitation:
    """Printed fields from one source. Parsing establishes boundaries, never agreement with another record."""

    byline: str
    title: str
    details: str
    quoted: bool
    author_date: str | None = None

    def __post_init__(self) -> None:
        """Require actual author and title text, and a single year when supplied."""
        if not identity_text(self.byline) or not title_identity(self.title):
            msg = "a citation requires a byline and title"
            raise ValueError(msg)
        if self.author_date is not None and not re.fullmatch(r"[12][0-9]{3}", self.author_date):
            msg = "an author date must be a four-digit year"
            raise ValueError(msg)

    def title_problem(self, expected: str, *, container: str | None = None) -> str | None:
        """Require the whole printed title, including its operators and any continuation before the venue."""
        if title_identity(self.title) == title_identity(expected):
            # A resolver hint can locate the start of an unquoted title without establishing its end.
            details = self.publication_details
            if not self.quoted and not _title_boundary(details) and (container is None or after_citation_venue(details, container) == details):
                if details.lstrip().startswith("."):
                    return TITLE_CONTINUATION
                return "unquoted title may continue beyond the resolved title; verify the title variant against a primary record"
            return None
        if identity_text(self.title) == identity_text(expected):
            return OPERATOR_CONFLICT
        return "quoted title differs at the author/title boundary; verify the title variant against a primary record"

    @property
    def work_details(self) -> str:
        """Exclude only separate report annotations from this work's publication claims."""
        details = self.details
        if self.quoted:
            details = re.sub(rf"\s+Also:\s+Technical Report,\s+{_MONTH}\s+[12]\d{{3}}\.?\s*$", "", details, flags=re.IGNORECASE)
        if DISPLAYED_DOI.search(details):
            url = r"(?:https?://[^\s<>]+|<https?://[^\s<>]+>)"
            number = r"(?:No\.?\s+)?[A-Z0-9-]{0,24}\d[A-Z0-9-]{0,12}"
            named = rf"(?-i:[A-Z][A-Z0-9-]{{1,15}})\s+(?:Research|Technical) Report\s+{number}"
            report = rf"(?:\(?Technical Report\b(?:\s+{number})?\)?|{url}|{named}(?:,\s*|\s+){url})"
            details = re.sub(rf"\s+Full version(?:\s*:?\s*{report})?\.?\s*$", "", details, flags=re.IGNORECASE)
        return details

    @property
    def edition_claims(self) -> tuple[tuple[str, str], ...]:
        """Keep each explicit qualifier, including unsupported or competing claims."""
        return tuple(
            ("edition", edition_number(item["number"])) if item["number"] else ("version", str(item["version"] or ""))
            for item in _EDITION.finditer(_year_text(self.work_details))
        )

    @property
    def publication_details(self) -> str:
        """Separate editions and electronic locators from date and title comparisons."""
        return _publication_text(self.work_details)

    def imprint_clause(self, doi: Doi) -> str | None:
        """Consume a terminating DOI label or printed name after a closed book title."""
        details = self.publication_details.strip()
        if not self.quoted and not details.startswith("."):
            return None
        details = details.removeprefix(".").strip()
        if printed := next(displayed_dois(details, trim=True), None):
            token, name = printed
            if name.identity != doi.identity or details[token.end() :].strip(" .>⟩"):
                return None
            details = details[: token.start()].rstrip(" <⟨")
        return re.sub(r"\bDOI\s*:?\s*\.?$", "", details, flags=re.IGNORECASE).rstrip(" .|·")

    def publication(self, doi: Doi) -> Publication | None:
        """Consume a complete quoted citation suffix, including the exact DOI and optional ISBN."""
        if not self.quoted:
            return None
        suffix = re.fullmatch(r"(.+?)\.?\s+DOI:\s*(\S+?)(?:\s+ISBN:\s*([\dX-]+))?\.?", self.work_details.strip(), re.IGNORECASE)
        # Resolver URLs may point to ordinary pages. Only a complete printed DOI can confirm the imprint.
        if not suffix or not any(
            label.identity == doi.identity and suffix[2] in (token[0], f"⟨{prose_doi_text(token)}⟩") for token, label in displayed_dois(suffix[2])
        ):
            return None
        details = _publication_text(suffix[1].removeprefix(". ")).strip()
        if not suffix[3] and (chapter := _chapter(details)):
            return chapter
        article = re.fullmatch(r"(.+?) (\d+), no\. (\d+) \((\d{4})\): (\d+)[\u2013-](\d+)", details)
        if not suffix[3] and article:
            return JournalIssue(article[1], article[2], article[3], article[4], (article[5], article[6]))
        book = re.fullmatch(r"(?:(.+)\. )?(?:([^\d.:,]+): )?([^\d.:,]+), ([12]\d{3})", details)
        if book:
            return BookImprint(book[3], book[4], book[2], book[1], suffix[3].replace("-", "").upper() if suffix[3] else None)
        return None


def _publication_text(text: str) -> str:
    """Normalize publication prose only after separating any identifiers needed for comparison."""
    details = re.sub(r"\(\s*\)", "", _EDITION.sub(" ", text))
    return re.sub(r"(?<=:)\s*e(?=\d+\b)", " ", details, flags=re.IGNORECASE)


def _chapter(details: str) -> Chapter | None:
    chapter = re.fullmatch(r"In:? ([^,]+?)(?: \(([^()]+)\))?, ([^,]+), vol\.? (\d+), ([^,\d]+), ([12]\d{3}), pp\. (\d+)[\u2013-](\d+)", details, re.IGNORECASE)
    if not chapter:
        return None
    return Chapter(chapter[1], chapter[2], chapter[3], chapter[4], chapter[5], chapter[6], (chapter[7], chapter[8]))


def _citation(byline: str, title: str, details: str, *, quoted: bool, primary: bool) -> ParsedCitation | None:
    """Separate the author date before matching names, leaving the publication details intact."""
    prefix = byline.strip()
    if primary:
        prefix = re.sub(rf"\s+{NUMBERED_ISSUE}\.?$", "", prefix, flags=re.IGNORECASE)
    date_slot = re.search(r"\s+\(([12][0-9]{3})\)\.?$", prefix)
    if date_slot is None:
        date_slot = re.search(r"\.\s+([12][0-9]{3})\.$", prefix)
    if date_slot:
        prefix = prefix[: date_slot.start()]
    if not identity_text(prefix) or not title_identity(title):
        return None
    return ParsedCitation(
        byline=prefix.rstrip(". "), title=title.lstrip().rstrip(" ."), details=details, quoted=quoted, author_date=date_slot[1] if date_slot else None
    )


def _primary_title_first(title: str, following: str) -> ParsedCitation | None:
    """A title-first listing places the byline before the first labelled publication field."""
    rest = following.lstrip(" .")
    # A heading can repeat the title of a complete author-first citation below it.
    prefix, repeated, details = rest.partition(title)
    if repeated and re.search(r"\.\s+[12]\d{3}\.\s*$", prefix):
        return _citation(prefix, repeated, details, quoted=False, primary=True)
    boundary = re.search(r"\.\s+(?=Volume\b|Published\b|Publication\b|DOI\b)", rest, re.IGNORECASE)
    if boundary is None:
        return None
    return _citation(rest[: boundary.start()], title, rest[boundary.start() :], quoted=False, primary=True)


def _title_boundary(details: str) -> bool:
    """An unquoted title needs a terminator or an identifiable publication clause."""
    tail = details.strip(" \t\n.,;")
    # A year can start the publication clause, but cannot hide a title continuation.
    tail = re.sub(r"^(?:\([12]\d{3}\)|[12]\d{3}\b)[\s.,;]*", "", tail)
    return not tail or bool(
        re.match(
            r"^(?:[12]\d{3}\b|\d+(?:\.\d+|\(\d+\))?\s*[:(]|:\s*\d+\b(?:\s*[-\u2013\u2014]\s*\d+)?$|doi\b|<?https?://doi\.org/|(?:see\s+)?⟨?10\.\d{4,9}/|"
            r"[^,.;\d]+,\s*\d+\(\d+\),\s*\d+[-\u2013\u2014]\d+\b|arxiv:\s*\d{4}\.\d{4,5}(?:v\d+)?\b|"
            r"(?:publisher|journal) (?:article|page|link)$|zenodo\b|"
            r"(?:volume|vol|issue)\.?\s+\d+\b|(?:published(?: online| in print)?|issued)(?: on| in)?[\s:]+(?:\d|" + _MONTH + r"\b)|"
            r"(?:(?:publication|print|online) (?:date|year)|proceedings|date published|year of publication|date of publication)\b|in\s*:)",
            tail,
            re.IGNORECASE,
        )
    )


def _unquoted_title(text: str, hint: str, *, primary: bool) -> ParsedCitation | None:
    """Use deposited words only to locate a possible span. Keep the symbols actually printed on both edges."""
    pattern = r"\W+".join(re.escape(word) for word in re.findall(r"\w+", unicodedata.normalize("NFC", hint)))
    if not pattern:
        return None
    for match in re.finditer(rf"(?<!\w){pattern}(?!\w)", text, re.IGNORECASE):
        start, end = match.span()
        if start and text[start - 1] == "." and text[start].isdigit():
            start -= 1
        while start and _title_symbol(text[start - 1]):
            start -= 1
        while end < len(text) and _title_symbol(text[end]):
            end += 1
        before = text[:start].rstrip(" \t`'\u2018[")
        title = text[start:end]
        after = text[end:]
        if not primary and title.startswith("*") and title.endswith("*"):
            title = title[1:-1]
        if primary and not before:
            return _primary_title_first(title, after)
        if not any(char.isalpha() for char in before):
            continue
        if not before.endswith((".", ")")):
            return None
        return _citation(before, title, after, quoted=False, primary=primary)
    return None


def parse_citation(text: str, *, title_hint: str, primary: bool = False) -> ParsedCitation | None:
    """Parse visible bibliography text or a retained listing. Return None for an uncertain boundary."""
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r'<a\s+name="[^"]*"></a>', "", text)
    text = re.sub(r"^\s*\[[^\]\n]+\]:\s*", "", text)
    text = re.sub(r"^\s*(?:[-+*]|\d+[.)]|\[\d+\])\s+", "", text).strip()
    if re.search(r'["“”]', text):
        quoted = re.fullmatch(r'([^"“”]+?[.)])\s*(?:"([^"“”]+)"|“([^"“”]+)”)([^"“”]*)', text, re.DOTALL)
        if quoted:
            return _citation(quoted[1], quoted[2] or quoted[3], quoted[4], quoted=True, primary=primary)
        if len(re.findall(r'["“”]', text)) > 2:
            return None
    if primary and (standard := re.fullmatch(r"IEEE [\d.]+-\d{4}\. (.+?)\. (.+?) Society: ([^.]+)\.(?: DOI .*)?", text)):
        return _citation(standard[3], standard[1], ". " + standard[2], quoted=False, primary=True)
    return _unquoted_title(text, title_hint, primary=primary)


def after_citation_venue(text: str, container: str) -> str:
    """Skip a matching venue, including dotted abbreviations and omitted connecting words."""
    offset = 0
    if label := re.match(r"[\s.,]*(?:venue|imprint|publisher|journal|in)\s*:\s*", text, re.IGNORECASE):
        offset = label.end()
    for word in identity_text(html.unescape(container)).split():
        local = re.match(r"[\W_]*(\w+)(\.?)", text[offset:])
        if local and (word == local[1].casefold() or (local[2] and word.startswith(local[1].casefold()))):
            offset += local.end()
        elif word not in {"and", "for", "in", "of", "on", "the"}:
            return text
    return text[offset:]


def given_matches(printed: str, deposited: str) -> bool:
    """Agree on each supplied given name or its initial."""
    if not deposited:
        return True
    local, resolved = identity_text(printed).split(), identity_text(deposited).split()
    return len(local) == len(resolved) and all(a == b or (a[0] == b[0] and min(len(a), len(b)) == 1) for a, b in zip(local, resolved, strict=True))


def family_split_matches(printed: str, deposited: str, given_names: tuple[str, ...]) -> bool:
    """A misplaced middle name may move, but the deposited personal name must still agree."""
    prefix, found, rest = identity_text(printed).rpartition(" " + identity_text(deposited))
    if len(_byline_parts(printed)) > 1 or not prefix or not found or rest:
        return False
    return not given_names or (len(given_names) == 1 and given_matches(prefix, given_names[0]))


def _contributor_matches(printed: str, family: str, given: str, *, require_given: bool, allow_personal: bool) -> bool:
    """Compare one bounded contributor, preserving the comma in a family-first name."""
    name = identity_text(family)
    if not name or len(_byline_parts(printed.replace(",", ""))) > 1:
        return False
    if "," not in printed and identity_text(printed) == name:
        return not (given and require_given)
    if not given and not allow_personal:
        return False
    surname, comma, personal = printed.partition(",")
    if comma:
        return identity_text(surname) == name and "," not in personal and bool(identity_text(personal)) and given_matches(personal, given)
    # A space may introduce the family name, never a hyphenated surname's tail.
    return any(
        identity_text(printed[start.start() :]) == name and given_matches(printed[: start.start()], given) for start in re.finditer(r"(?<=\s)\S", printed)
    )


def proceedings_byline(byline: str, authors: Sequence[str]) -> bool:
    """Match the entire archive byline in publication order."""
    parts = _byline_parts(byline)
    names, separators = parts[::2], parts[1::2]
    # A family/given pair needs a comma. Conjunctions separate coauthors.
    if (
        len(names) == 2 * len(authors)
        and all(separator.strip() == "," for separator in separators[::2])
        and all(_PERSONAL_NAME.fullmatch(name) for name in names[1::2])
    ):
        names = names[::2]
    return list(map(identity_text, names)) == list(map(identity_text, authors))


def name_coverage_text(printed: str) -> str:
    """Normalize a byline for span matching while retaining internal compound-name boundaries."""
    return re.sub(r"[^\w-]+", " ", unicodedata.normalize("NFC", printed).casefold().replace("\N{HYPHEN}", "-").replace("\N{NON-BREAKING HYPHEN}", "-")).strip()


def _ordered_byline_matches(
    prefix: str | Sequence[str], authors: Sequence[str], given_names: Sequence[str], *, family_only: bool = False, require_given: bool = False
) -> bool:
    """Consume one person per author. A metadata tag is already one indivisible slot."""
    if not authors or (given_names and len(given_names) != len(authors)):
        return False
    if isinstance(prefix, str):
        pieces = _byline_parts(prefix)
        parts, separators = pieces[::2], pieces[1::2]
    else:
        parts = list(prefix)
        separators = []
    starts = {0}
    for index, family in enumerate(authors):
        given = given_names[index] if given_names else ""
        ends = set()
        for start in starts:
            if start >= len(parts):
                continue
            printed = parts[start]
            if _contributor_matches(printed, family, given, require_given=require_given, allow_personal=family_only):
                ends.add(start + 1)
            if start < len(separators) and separators[start] == ",":
                personal = parts[start + 1]
                initials = all(len(word) == 1 for word in identity_text(personal).split())
                if _contributor_matches(
                    f"{printed}, {personal}", family, given, require_given=require_given, allow_personal=family_only and (len(authors) == 1 or initials)
                ):
                    ends.add(start + 2)
        starts = ends
    return len(parts) in starts


_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)


def _article_publication_years(text: str, title: re.Pattern[str], venue: str) -> set[str]:
    """Collect issue years after each occurrence of the title followed by its venue and article number."""
    article_date = re.compile(rf"\s*,?\s*\d+,\s*\d+,\s*Article\s+\d+\s*\(\s*{_MONTH}\.?\s+([12]\d{{3}})\s*\)", re.IGNORECASE)
    years: set[str] = set()
    for match in title.finditer(text):
        citation = text[match.end() :]
        details = after_citation_venue(citation, venue)
        if details != citation and (date_match := article_date.match(details)):
            years.add(date_match[1])
    return years


def _after_proceedings(prefix: str, following: str) -> str:
    """Remove one previous proceedings clause, without searching inside the next byline for a known surname."""
    clause = prefix.lstrip("., \t")
    if not re.match(r"(?:In\s*:|Proceedings\b)", clause, re.IGNORECASE):
        return clause
    if boundary := re.search(r"[;|•]|\bDOI\b:?|\s{2,}", clause, re.IGNORECASE):
        return clause[boundary.end() :].strip()
    # Compare the two venue clauses before splitting at a full stop. This
    # keeps abbreviations in the venue and initials in the following byline.
    venue = following.lstrip("., \t")
    stops = [stop.end() for stop in re.finditer(r"\.+(?=\s)", clause)]
    for end in reversed(stops):
        if venue.startswith(clause[:end]):
            return clause[end:].strip()
    return clause[stops[0] :].strip() if stops else clause


def _proceedings_years(text: str, title: re.Pattern[str], authors: Sequence[str]) -> tuple[str, set[str]]:
    """Keep dates for the complete byline and mask dates attached to other proceedings entries."""
    years: set[str] = set()
    if not authors:
        return text, years
    unrelated = []
    start = 0
    for match in title.finditer(text):
        prefix = text[start : match.start()]
        offset = start
        start = match.end()
        if not re.match(r"\s*[.,]?\s*(?:In\s*:|Proceedings\b)", text[start:], re.IGNORECASE):
            continue
        date_slot = re.search(r"\s+\(([12]\d{3})\)\s*$", prefix)
        if date_slot is None:
            continue
        byline = prefix[: date_slot.start()].strip()
        if offset:
            byline = _after_proceedings(byline, text[start:])
        if proceedings_byline(byline, authors):
            years.add(date_slot[1])
        elif byline:
            unrelated.append((offset + date_slot.start(1), offset + date_slot.end(1)))
    return _mask_ranges(text, unrelated), years


def _numbered_issue_years(text: str, title: re.Pattern[str], authors: Sequence[str], venue: str | None) -> set[str]:
    """A numbered issue must adjoin the title, its byline or its journal."""
    labels = list(re.finditer(NUMBERED_ISSUE, text, re.IGNORECASE))
    if not labels:
        return set()
    journal = identity_text(html.unescape(venue or ""))
    byline = identity_text(" ".join(authors))
    separators = {"", journal, byline, f"{byline} {journal}", f"{journal} {byline}"}
    for match in title.finditer(text):
        for label in labels:
            if label.end() <= match.start():
                # When the issue comes first the intervening text only proves
                # the start of the title. Require its other boundary as well.
                if not re.match(r'(?:[.?!"”]|\s*$)', text[match.end() :]):
                    continue
                between = text[label.end() : match.start()]
            elif match.end() <= label.start():
                between = text[match.end() : label.start()]
            else:
                continue
            # Require the start of the work, not a suffix of a commentary or erratum title.
            leading = text[: min(label.start(), match.start())]
            if identity_text(leading) in separators and identity_text(between) in separators:
                # Even when one label is bound, competing issue dates still block.
                return {item[1] for item in labels}
    return set()


def _citation_dates(text: str, title: str, authors: Sequence[str], venue: str | None, *, archive: bool) -> tuple[str, set[str]]:
    """Read dates tied to a title before masking title and authors for the remaining date checks."""
    print_years: set[str] = set()
    for fact in (title, *authors):
        words = r"\W+".join(map(re.escape, identity_text(fact).split()))
        if words:
            pattern = re.compile(rf"(?<!\w){words}(?!\w)", re.IGNORECASE)
            if fact == title:
                print_years.update(_numbered_issue_years(text, pattern, authors, venue))
                if venue is not None:
                    print_years.update(_article_publication_years(text, pattern, venue))
                if archive:
                    text, proceedings = _proceedings_years(text, pattern, authors)
                    print_years.update(proceedings)
            text = pattern.sub(" ", text)
    issue = rf"\bVolume\s+\d+\s*•\s*Issue\s+\d+\s*•\s*{_MONTH}\.?\s+([12]\d{{3}})\b(?!\s*[-\u2013\u2014]\s*\d)"
    print_years.update(re.findall(issue, text, re.IGNORECASE))
    print_years.update(re.findall(r"\b(?:volume|vol\.?|tome)\s+\d+\s*\(\s*([12]\d{3})\s*\)", text, re.IGNORECASE))
    if venue is not None and (name := identity_text(html.unescape(venue))):
        journal = r"\W+".join(map(re.escape, name.split()))
        # A comma introduces the date. Numbers in a page range alone cannot supply it.
        details = rf"(?:[\s,.:()\d\u2013\u2014-]|\b{_LOCATOR_LABEL}\b)*?"
        date_slot = rf"(?:\s*,\s*|{details},\s*{_MONTH}\.?\s+)"
        print_years.update(re.findall(rf"\b{journal}\b{date_slot}([12]\d{{3}})\b(?!\s*[-\u2013\u2014]\s*\d)", text, re.IGNORECASE))
    return text, print_years


@dataclass(frozen=True, slots=True)
class PublicationDates:
    """Dates bound to one listing, keeping online dates distinct from the printed edition."""

    printed: frozenset[str]
    online: frozenset[str]
    labelled_print: frozenset[str]
    unlabelled: frozenset[str]

    def consistent_with(self, *, printed: str, online: str) -> bool:
        """No observed print or online date may contradict the identified pair."""
        return self.printed <= {printed} and self.online <= {online} and self.unlabelled <= {printed, online}


_DATE_VALUE = rf"(?:(?:\d{{1,2}} )?{_MONTH} (?:\d{{1,2}} )?)?([12]\d{{3}})\b"
_DATE_LABEL = (
    r"(original publication(?: date| year)?|first published|published(?: online| in print)?|"
    r"(?:print|online) publication(?: date| year)?|(?:publication|print|online) (?:date|year)|"
    r"(?:date|year) of (?:print |online )?publication|date published|datepublished|issued)"
)
DATE_INTERVAL = r"\s*(?:[-\u2013\u2014/]|to|through|until|and|or)\s*(?:[12]\d{3}|\d{2})\b(?![-/]\d{1,2}\b)"


def parse_publication_dates(excerpt: str, *, title: str, authors: Sequence[str], venue: str | None, archive: bool) -> PublicationDates | None:
    """Parse labelled and venue dates outside the work's identity fields. A date range is inconclusive."""
    text, print_years = _citation_dates(_without_identifiers(excerpt), title, authors, venue, archive=archive)
    # Reject incomplete issue and date ranges before removing their punctuation.
    volume = r"(?:volume|vol\.?|tome)\s+\d+\s*,\s*"
    if re.search(rf"\b(?:{volume}|{_DATE_LABEL}(?: on| in)?[\s:]+){_DATE_VALUE}{DATE_INTERVAL}", text, re.IGNORECASE):
        return None
    if re.search(r"\b[12]\d{3}\s+(?:to|through|until|and|or)\s+[12]\d{3}\b", text, re.IGNORECASE):
        return None
    if re.search(rf"\b{volume}[12]\d{{3}}\s*[-\u2013\u2014,]\s*Issue\s+\d+\s*[/\u2013\u2014-]\s*\d", text, re.IGNORECASE):
        return None
    # Validate full dates before punctuation normalization discards the month and day.
    dates = re.finditer(rf"\b{_DATE_LABEL}(?: on| in)?[\s:]+([12]\d{{3}})[/-](\d{{1,2}})[/-](\d{{1,2}})\b", text, re.IGNORECASE)
    if any(not _valid_date(int(item[2]), int(item[3]), int(item[4])) for item in dates):
        return None
    # Punctuation normalization turns a range into adjacent years. Neither
    # end is a definite publication date, even if another label agrees.
    matches = re.findall(rf"\b{_DATE_LABEL}(?: on| in)? {_DATE_VALUE}(?: ([12]\d{{3}})\b)?", identity_text(text))
    labels: dict[str, set[str]] = {}
    for statement, year, end in matches:
        if end:
            return None
        if "online" in statement:
            statement = "published online"
        kind = statement if statement in {"published online", "published in print", "issued"} else "publication"
        labels.setdefault(kind, set()).add(year)
        if kind != "published online":
            print_years.add(year)
    if print_years:
        # Adjacency is required to establish a date, never to discard a competing issue date.
        print_years.update(re.findall(rf"\b{volume}([12]\d{{3}})\b", text, re.IGNORECASE))
    labelled_print = frozenset(year for kind, values in labels.items() if kind != "published online" for year in values)
    # A standalone year cannot establish a labelled date. It can contradict the pair.
    unlabelled = _years(_without_locators(text))
    return PublicationDates(frozenset(print_years), frozenset(labels.get("published online", ())), labelled_print, frozenset(unlabelled))


def csl_year(value: object) -> tuple[str | None, bool]:
    """Keep the observed year for diagnostics and flag whether it is a single definite date."""
    match value:
        case {"date-parts": [[year, *rest], *other]} if re.fullmatch(r"[1-9][0-9]{3}", str(year)):
            definite = (
                not other
                and not value.get("circa")
                and "literal" not in value
                and "raw" not in value
                and len(rest) <= 2
                and all(re.fullmatch(r"[0-9]{1,4}", str(part)) for part in rest)
                and _valid_date(int(str(year)), *(int(str(part)) for part in rest))
            )
            return str(year), definite
        case _:
            return None, False


def _valid_date(year: int, month: int = 1, day: int = 1) -> bool:
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


class BylineMatch(Enum):
    """What the supplied names actually establish, independent of date policy."""

    CONFLICT = auto()
    SURNAMES = auto()
    FAMILY_FIRST = auto()
    COMPLETE = auto()


@dataclass(frozen=True, slots=True)
class PublicationMatch:
    """One comparison used by ordinary checks, automatic clearance and primary review."""

    title_problem: str | None
    byline: BylineMatch
    edition: bool
    publication_matches: bool
    unconfirmed_venue: bool
    imprint_problem: str | None = None

    @property
    def title_conflict(self) -> str | None:
        """A missing title boundary requires context. A definite conflict requires correction."""
        return self.title_problem if self.title_problem in (OPERATOR_CONFLICT, TITLE_CONTINUATION) else None

    def year_conflict(self, *, automatic: bool = False) -> tuple[str, str] | None:
        """A date disposition can only settle the date of an identified publication."""
        if self.edition:
            return "edition", "verify the cited edition or version independently of its publication date"
        if self.unconfirmed_venue and (automatic or not self.publication_matches):
            return "venue", "verify the venue or imprint against the publisher listing"
        if self.title_problem is not None or not self.publication_matches:
            return "title", "verify the complete local title and publication details against the cited edition"
        if self.byline is not BylineMatch.COMPLETE and (automatic or self.byline is not BylineMatch.FAMILY_FIRST):
            return "authors", "verify the complete local byline against the cited edition"
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class PublicationIdentity:
    """Compare the captured citation with the same resolver facts at audit and delivery."""

    title: str
    authors: tuple[str, ...]
    year: str
    container: str | None = None
    given_names: tuple[str, ...] = ()
    display_names: bool = False
    editions: tuple[tuple[str, str], ...] = ()

    def primary_byline_matches(self, byline: str | Sequence[str], *, archive: bool = False) -> bool:
        """Apply one contributor policy to labelled metadata and visible primary records."""
        if self.display_names:
            if isinstance(byline, str):
                return display_byline_matches(byline, self.authors)
            return tuple(map(contributor_identity, byline)) == tuple(map(contributor_identity, self.authors))
        if not any(self.given_names) and isinstance(byline, str):
            # Without deposited forenames, commas in free text are contributor
            # boundaries. A dedicated author field already establishes a slot.
            people = _byline_parts(byline)[::2]
            if not all(_PERSONAL_NAME.fullmatch(person) for person in people):
                return False
            byline = people
        return _ordered_byline_matches(byline, self.authors, self.given_names, family_only=not any(self.given_names), require_given=not archive)

    def matches_assertion(self, label: str, value: str) -> bool:
        """A named field must match its own part of the publication identity."""
        if label.casefold() == "title":
            return title_identity(value) == title_identity(self.title)
        return self.primary_byline_matches(value.rstrip(". "))

    def _partial_identity(self, text: str) -> bool:
        """Check a fragment without treating its missing fields as confirmed."""
        # A DOI or date alone need not repeat the byline and title in the
        # document head. Any other text must identify the same work.
        fragment = _without_identifiers(text)
        fragment = re.sub(r"\bdoi\b\s*:?", " ", fragment, flags=re.IGNORECASE)
        fragment = re.sub(rf"\b{_DATE_LABEL}(?: on| in)?[\s:]+{_DATE_VALUE}", " ", fragment, flags=re.IGNORECASE)
        fragment = fragment.strip(" .,:;")
        if assertion := re.fullmatch(rf"({_IDENTITY_LABEL})\s*:?\s+(.+)", fragment, re.IGNORECASE):
            return self.matches_assertion(assertion[1], assertion[2])
        return fragment == self.year or self.primary_byline_matches(fragment) or title_identity(fragment) in {"", title_identity(self.title)}

    def primary_problem(self, text: str, *, archive: bool = False, partial: bool = False, venue: str | None = None) -> str | None:
        """Check a whole primary listing, or a fragment of a complete publisher record."""
        if partial and self._partial_identity(text):
            return None
        citation = parse_citation(text, title_hint=self.title, primary=True)
        if citation is None or set(citation.edition_claims) != set(self.editions) or citation.title_problem(self.title, container=self.container) is not None:
            return "title"
        if venue is not None:
            label = rf"[\s.,]*(?:Venue|Publisher|Imprint|Journal):\s+{re.escape(venue)}(?=\.\s+(?:Published|Publication year)\b)"
            if not re.match(label, citation.publication_details, re.IGNORECASE):
                return "venue"
        if archive and citation.author_date is not None and re.match(r"\s*[.,]?\s*(?:In\s*:|Proceedings\b)", citation.details, re.IGNORECASE):
            authors_match = not any(self.given_names) and proceedings_byline(citation.byline, self.authors)
        else:
            authors_match = self.primary_byline_matches(citation.byline, archive=archive)
        if not authors_match:
            return "authors"
        if citation.author_date is not None and citation.author_date != self.year:
            return "publication year"
        return None

    def assess(self, citation: ParsedCitation, years: CitationYears) -> PublicationMatch:
        """Compare the entire work once before applying the policy for a date discrepancy."""
        problem = citation.title_problem(self.title, container=self.container)
        details = citation.publication_details
        edition_conflict = not set(citation.edition_claims).issubset(self.editions)
        venue = False
        if problem is None and not self._accounted_details(_normalize_month_dates(details)):
            venue = citation.quoted and (
                self.container is None
                or after_citation_venue(details, self.container) != details
                or re.match(r"[\s.,]*(?:In:|Proceedings\b|Journal:|Publisher:|Imprint:)", details, re.IGNORECASE) is not None
                or _chapter(re.split(r"\s+DOI:", details, maxsplit=1, flags=re.IGNORECASE)[0].strip(" .")) is not None
            )
            if not venue and not edition_conflict:
                problem = TITLE_CONTINUATION
        return PublicationMatch(
            title_problem=problem,
            byline=self._byline(citation.byline),
            edition=edition_conflict,
            publication_matches=years.eligible == (self.year,) and years.identified,
            unconfirmed_venue=venue,
        )

    def _accounted_details(self, details: str) -> bool:
        """An unquoted publication clause must consume the whole suffix, even for a single date."""
        if self.container is not None:
            details = after_citation_venue(details, self.container)
        # A DOI declaration closes the preceding title and venue. Later
        # text remains available for edition, date and identifier checks.
        if identifier := DISPLAYED_DOI.search(details):
            details = details[: identifier.start()]
        details = re.sub(r"\b(?:arxiv:\s*)?\d{4}\.\d{4,5}(?:v\d+)?\b", " ", details, flags=re.IGNORECASE)
        # A complete volume, issue and page clause delimits a journal independently of the title.
        if self.container is None:
            details = re.sub(r"^[\s.]*[^,.;\d]+,\s*(?=\d+\(\d+\),\s*\d+[-\u2013\u2014]\d+)", "", details)
        fields = (
            rf"doi|see|archive|zenodo|(?:publisher|journal) (?:article|page|link)|{_LOCATOR_LABEL}|"
            r"published(?: online| in print)?|(?:publication|print|online) (?:date|year)|issued"
        )
        remainder = re.sub(rf"\b(?:{fields})\b(?:\s*#(?=\d))?", "", details, flags=re.IGNORECASE)
        return re.fullmatch(r"[\s.,:;()\[\]0-9\u2013\u2014⟨⟩<>-]*", remainder) is not None

    def _byline(self, prefix: str) -> BylineMatch:
        """Require ordered, complete contributor slots, preserving how each name matched."""
        if self.display_names:
            return BylineMatch.COMPLETE if display_byline_matches(prefix, self.authors) else BylineMatch.CONFLICT
        if _ordered_byline_matches(prefix, self.authors, self.given_names):
            return BylineMatch.COMPLETE
        separators = _byline_parts(prefix)[1::2]
        if any(self.given_names) or any(not sep.startswith((",", ";", "&")) and sep.casefold() != "and" for sep in separators):
            return BylineMatch.CONFLICT
        if self._family_listing(prefix):
            return BylineMatch.FAMILY_FIRST
        undelimited = not separators and identity_text(prefix) == " ".join(map(identity_text, self.authors))
        if undelimited or _ordered_byline_matches(prefix, self.authors, (), family_only=True):
            return BylineMatch.SURNAMES
        return BylineMatch.CONFLICT

    def _family_listing(self, prefix: str) -> bool:
        """For surname-only records, bind each full contributor to its own delimited slot."""
        family, comma, rest = prefix.partition(",")
        if not comma or len(self.authors) < 2 or identity_text(family) != identity_text(self.authors[0]):
            return False
        given, *others = _byline_parts(rest.strip())[::2]
        if not identity_text(given) or re.match(r"and\b", given, re.IGNORECASE) or len(others) != len(self.authors) - 1:
            return False
        return all(identity_text(person).endswith(" " + identity_text(name)) for person, name in zip(others, self.authors[1:], strict=True))


def contributor_identity(name: str) -> tuple[str, ...]:
    """Keep possible boundaries in a deposited slot, including corporate names."""
    pieces = _byline_parts(name)
    return tuple(str(piece).strip().casefold() if index % 2 else identity_text(piece) for index, piece in enumerate(pieces))


def display_byline_matches(text: str, authors: Iterable[str], *, allow_initials: bool = False) -> bool:
    """Bind a family-first opening name and every remaining contributor to separate, complete spans."""
    supplied = tuple(authors)
    if len(supplied) == 1:
        # A corporate name may itself contain a separator. Keep the same boundaries on both sides.
        return contributor_identity(text) == contributor_identity(supplied[0])
    slots = [contributor_identity(author) for author in supplied]
    names = [slot[0] for slot in slots]
    if len(names) < 2 or len(set(names)) != len(names) or any(len(slot) != 1 or " " not in slot[0] for slot in slots):
        return False
    prefix = re.sub(r"^\s*(?:[-*]|[0-9]+[.)])\s*", "", text)
    parts = _byline_parts(prefix)
    printed = list(map(identity_text, parts[::2]))
    if printed == names:
        return True
    if len(printed) != len(names) + 1 or printed[2:] != names[1:]:
        return False
    family, personal = printed[:2]
    if parts[1] != "," or not family or not names[0].endswith(" " + family):
        return False
    given = names[0].removesuffix(" " + family).split()
    local = personal.split()
    return len(local) == len(given) and all(a == b or (allow_initials and len(a) == 1 and b.startswith(a)) for a, b in zip(local, given, strict=True))


def _load_cff(content: bytes) -> object:
    """Read safe YAML, rejecting duplicate fields before merge keys are expanded."""
    try:
        import yaml  # noqa: PLC0415
    except ImportError as exc:
        msg = "CITATION.cff requires PyYAML in the reviewed project's Python environment"
        raise ValueError(msg) from exc

    class CitationLoader(yaml.SafeLoader):
        """Preserve the original field names until their uniqueness is checked."""

        @override
        def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
            """Check each explicit string key once in its own mapping."""
            node = cast("yaml.MappingNode", super().compose_mapping_node(anchor))
            fields: set[str] = set()
            for key, _ in node.value:
                if isinstance(key, yaml.ScalarNode) and key.tag in {"tag:yaml.org,2002:str", "tag:yaml.org,2002:value"}:
                    if key.value in fields:
                        msg = f"duplicate CITATION.cff field {key.value!r} on line {key.start_mark.line + 1}"
                        raise ValueError(msg)
                    fields.add(key.value)
            return node

    try:
        loader = CitationLoader(content)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        position = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        msg = f"invalid CITATION.cff YAML{position}"
        raise ValueError(msg) from None


def _release_date(value: object) -> date:
    """Normalize quoted and YAML calendar dates without accepting a timestamp."""
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            msg = "CITATION.cff contains an invalid date-released"
            raise ValueError(msg) from error
    msg = "CITATION.cff requires a date-released calendar date"
    raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class SoftwareCitation:
    """Complete canonical software identity and the exact CFF bytes used."""

    path: str
    content: bytes
    digest: str = field(init=False)
    doi: Doi = field(init=False)
    title: str = field(init=False)
    authors: tuple[str, ...] = field(init=False)
    given_names: tuple[str, ...] = field(init=False)
    year: str = field(init=False)

    @classmethod
    def load(cls, path: Path) -> SoftwareCitation:
        """Parse only root software metadata, never preferred-citation/references."""
        resolved = path.resolve()
        return cls.from_bytes(resolved, resolved.read_bytes())

    @classmethod
    def from_bytes(cls, path: Path, content: bytes) -> SoftwareCitation:
        """Parse the exact captured document without accessing its source path."""
        return cls(str(path), content)

    def __post_init__(self) -> None:
        """Derive all identity fields from the retained bytes on every construction."""
        if not isinstance(self.path, str) or not self.path or not isinstance(self.content, bytes):
            msg = "CITATION.cff requires a source path and immutable content bytes"
            raise ValueError(msg)
        raw = _load_cff(self.content)
        if not isinstance(raw, dict) or raw.get("type", "software") != "software":
            msg = "CITATION.cff must contain root software metadata"
            raise ValueError(msg)
        title, doi = raw.get("title"), raw.get("doi")
        if not isinstance(title, str) or not identity_text(title) or not isinstance(doi, str):
            msg = "CITATION.cff requires a title and root DOI"
            raise ValueError(msg)
        root_doi = Doi.parse(doi)
        if not re.fullmatch(_DOI_PREFIX + r"\S+", root_doi.name):
            msg = "CITATION.cff requires a root DOI with a valid prefix and nonempty suffix"
            raise ValueError(msg)
        released = _release_date(raw.get("date-released"))
        authors = raw.get("authors")
        if not isinstance(authors, list) or not authors:
            msg = "CITATION.cff requires authors"
            raise ValueError(msg)
        names = tuple(author.get("family-names") or author.get("name") if isinstance(author, dict) else None for author in authors)
        if any(not isinstance(name, str) or not identity_text(name) for name in names):
            msg = "CITATION.cff authors require family-names or entity names"
            raise ValueError(msg)
        given = tuple(author.get("given-names", "") for author in authors)
        if any(not isinstance(name, str) or (name and not identity_text(name)) for name in given):
            msg = "CITATION.cff given-names must identify a person"
            raise ValueError(msg)
        object.__setattr__(self, "given_names", given)
        object.__setattr__(self, "digest", "sha256:" + sha256(self.content).hexdigest())
        object.__setattr__(self, "doi", root_doi)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "authors", tuple(names))
        object.__setattr__(self, "year", str(released.year))

    def matches_title(self, title: str, *, allow_short_name: bool = False) -> bool:
        """Only an explicit pointer may omit the subtitle. Preserve all operators."""
        name = title_identity(title)
        return name == title_identity(self.title) or (allow_short_name and name == title_identity(self.title, short_name=True))

    def matches_authors(self, resolved: Sequence[str], given_names: Sequence[str] = (), *, complete: bool = True) -> bool:
        """Match each deposited author once, including any supplied given names."""
        expected = Counter(map(contributor_identity, self.authors))
        observed = Counter(map(contributor_identity, resolved))
        if not observed <= expected or (complete and observed != expected):
            return False
        if not given_names:
            return True
        if len(given_names) != len(resolved):
            return False
        deposited = tuple(zip(map(contributor_identity, self.authors), self.given_names, strict=True))
        people = tuple(zip(map(contributor_identity, resolved), given_names, strict=True))
        assigned: dict[int, int] = {}

        def assign(person: int, seen: set[int]) -> bool:
            """Reassign an earlier ambiguous match if this person needs its slot."""
            family, given = people[person]
            for slot, (surname, name) in enumerate(deposited):
                if slot in seen or family != surname or (given and not given_matches(given, name)):
                    continue
                seen.add(slot)
                if slot not in assigned or assign(assigned[slot], seen):
                    assigned[slot] = person
                    return True
            return False

        return all(assign(index, set()) for index in range(len(people)))

    def to_json_object(self) -> dict[str, object]:
        """Expose the checked identity alongside its file digest."""
        return {"path": self.path, "digest": self.digest, "doi": self.doi.name, "title": self.title, "authors": list(self.authors), "year": self.year}


def trim_prose_doi(value: str) -> str:
    """Discard sentence punctuation and only surplus trailing closing delimiters."""
    resolver = re.match(DOI_RESOLVER, value)
    name = unquote(value[resolver.end() :].partition("#")[0].partition("?")[0], errors="surrogateescape") if resolver else value
    surplus = {right: name.count(right) - name.count(left) for left, right in ("()", "[]", "{}", "<>")}
    end = len(value)
    while end:
        char = value[end - 1]
        if surplus.get(char, 0) > 0:
            surplus[char] -= 1
        elif char not in ".,;":
            break
        end -= 1
    return value[:end]


def prose_doi_text(match: re.Match[str], *, trim: bool = False) -> str:
    """Remove only *outside* punctuation. A matched angle pair fixes the exact name boundary."""
    raw = match.group()
    value = trim_prose_doi(raw)
    if match.start() and match.string[match.start() - 1] == "⟨":
        depth = 1
        for index, char in enumerate(value):
            if char == "⟨":
                depth += 1
            elif char == "⟩":
                depth -= 1
                if depth == 0:
                    if index == len(value) - 1:
                        return value[:-1]
                    break
    return value if trim else raw


def displayed_dois(text: str, *, trim: bool = False) -> Iterator[tuple[re.Match[str], Doi]]:
    """Yield printed DOI names, omitting resolver URLs that point to ordinary pages."""
    for match in DISPLAYED_DOI.finditer(text):
        try:
            doi = Doi.parse(prose_doi_text(match, trim=trim))
        except ValueError:
            continue
        if re.match(_DOI_PREFIX + r".+", doi.name):
            yield match, doi


@dataclass(frozen=True, slots=True)
class ReferenceDefinition:
    """A parsed definition with zero-based source lines and an exclusive end."""

    label: str
    destination: str
    title: str
    start: int
    end: int
    destination_line: int
    title_line: int


@dataclass(frozen=True, slots=True)
class InlineLink:
    """A resolved Markdown link or inline image with its source span and destination."""

    destination: str
    text: str
    start: int
    end: int
    line: int
    text_line: int
    visible_label: bool


@dataclass(frozen=True, slots=True)
class _LinkMatch:
    """A matched bracket span with its visible text and optional reference label."""

    start: int
    end: int
    text: str
    label: str | None
    image: bool
    anchor: tuple[str, int, int] | None = None


@dataclass(slots=True)
class _OpenBracket:
    """An unmatched opener that may still participate in a link or image."""

    start: int
    image: bool
    active: bool = True


def _angle_destination_end(text: str, start: int) -> int | None:
    """Return the index after the closing angle bracket or None for an invalid or unterminated destination."""
    for index in range(start + 1, len(text)):
        if text[index] in "<>\\" and _escaped(text, index):
            continue
        if text[index] == ">":
            return index + 1
        if text[index] in "<\n":
            return None
    return None


def _destination_end(text: str, start: int, *, inline: bool = False) -> int | None:
    """Consume an angle destination or balanced, whitespace-free destination."""
    if text[start : start + 1] == "<":
        return _angle_destination_end(text, start)
    cursor, depth = start, 0
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text) and text[cursor + 1] in r"\()<>":
            cursor += 2
            continue
        if char.isspace() or ord(char) < 32:
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if inline and depth == 0:
                break
            depth -= 1
            if depth < 0:
                return None
        cursor += 1
    return cursor if cursor > start and depth == 0 else None


def _title_end(text: str, start: int) -> int | None:
    """Consume a delimited title; Markdown block markers inside it are text."""
    closing = {'"': '"', "'": "'", "(": ")"}.get(text[start : start + 1])
    if closing is None:
        return None
    cursor = start + 1
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text) and text[cursor + 1] in "\\\"'()":
            cursor += 2
            continue
        if char == closing:
            return cursor + 1
        if closing == ")" and char == "(":
            return None
        if char == "\n" and re.match(r"\n[ \t]*\n", text[cursor:]):
            return None
        cursor += 1
    return None


def _decode_escape(match: re.Match[str]) -> str:
    """Decode a single punctuation escape or complete CommonMark character reference."""
    raw = match.group()
    if raw.startswith("\\"):
        return raw[1:]
    if not raw.startswith("&#"):
        return html5.get(raw[1:], raw)
    codepoint = int(raw[3:-1], 16) if raw[2] in "xX" else int(raw[2:-1])
    return chr(codepoint) if 0 < codepoint <= 0x10FFFF and not 0xD800 <= codepoint <= 0xDFFF else "\N{REPLACEMENT CHARACTER}"


def _link_destination(raw: str) -> str:
    """Encode spaces, controls, and non-ASCII text without quoting existing percent escapes."""
    raw = raw[1:-1] if raw.startswith("<") else raw
    decoded = _MARKDOWN_ESCAPE.sub(_decode_escape, raw)
    return re.sub(r"[^\x21-\x7e]+", lambda match: quote(match.group(), safe=""), decoded)


def reference_definition_at(lines: Sequence[str], index: int) -> ReferenceDefinition | None:
    """Parse a complete definition, preserving multiline labels and titles."""
    if not re.match(r"^ {0,3}\[", lines[index]):
        return None
    text = "\n".join(lines[index:])
    match = _LINK_LABEL.match(text)
    if match is None or not match[1].strip() or re.search(r"\n[ \t]*\n", match[1]):
        return None
    start = match.end()
    end = _destination_end(text, start)
    if end is None:
        return None
    destination = text[start:end]
    destination_line = index + text.count("\n", 0, start)
    tail = end
    while tail < len(text) and text[tail] in " \t":
        tail += 1
    title_line, title = destination_line, ""
    if tail < len(text):
        next_line = text[tail] == "\n"
        title_start = tail
        if next_line:
            title_start += 1
            while title_start < len(text) and text[title_start] in " \t":
                title_start += 1
        title_end = _title_end(text, title_start) if title_start > end else None
        if title_end is not None and re.match(r"[ \t]*(?:\n|$)", text[title_end:]):
            title = text[title_start + 1 : title_end - 1]
            title_line = index + text.count("\n", 0, title_start)
            end = title_end
        elif not next_line:
            return None  # Same-line prose or an invalid title is ordinary text.
    return ReferenceDefinition(
        label=" ".join(match[1].casefold().split()),
        destination=_link_destination(destination),
        title=title,
        start=index,
        end=index + text.count("\n", 0, end) + 1,
        destination_line=destination_line,
        title_line=title_line,
    )


def reference_definitions(lines: Sequence[str]) -> tuple[ReferenceDefinition, ...]:
    """Index definitions without interpreting text inside their labels or titles."""
    definitions = []
    index = 0
    while index < len(lines):
        definition = reference_definition_at(lines, index)
        if definition is None:
            index += 1
        else:
            definitions.append(definition)
            index = definition.end
    return tuple(definitions)


def reference_definition(line: str, continuation: str = "") -> tuple[str, str, str] | None:
    """Separate a Markdown reference identifier, destination, and optional title."""
    lines = (line + ("\n" + continuation if continuation else "")).splitlines()
    definition = reference_definition_at(lines, 0) if lines else None
    return (definition.label, definition.destination, definition.title) if definition is not None else None


def collect_entry(lines: Sequence[str], doi_idx: int, definitions: tuple[ReferenceDefinition, ...] | None = None) -> str:
    """Collect one item without absorbing adjacent lists or link definitions."""
    definitions = reference_definitions(lines) if definitions is None else definitions
    for definition in definitions:
        if definition.start <= doi_idx < definition.end:
            return " ".join(line.strip() for line in lines[definition.start : definition.end])
    definition_lines = {index for definition in definitions for index in range(definition.start, definition.end)}
    start = doi_idx
    while start > 0 and not _LIST_ITEM.match(lines[start]) and not _BOUNDARY.match(lines[start - 1]):
        if start - 1 in definition_lines:
            break
        start -= 1
    end = doi_idx + 1
    while end < len(lines) and not _BOUNDARY.match(lines[end]) and not _LIST_ITEM.match(lines[end]) and end not in definition_lines:
        end += 1
    return " ".join(line.strip() for line in lines[start:end])


def _escaped(text: str, index: int) -> bool:
    """Check whether an odd run of preceding backslashes escapes the character at this index."""
    start = index
    while start > 0 and text[start - 1] == "\\":
        start -= 1
    return (index - start) % 2 == 1


def _block_boundary_at(text: str, newline: int) -> bool:
    """Check whether the line after the newline starts a new block or list item."""
    line = text[newline + 1 :].partition("\n")[0]
    return bool(_BOUNDARY.match(line) or _LIST_ITEM.match(line))


def _inline_html_at(text: str, start: int) -> re.Match[str] | None:
    """Limit inline HTML to one Markdown block so later links remain visible."""
    token = _INLINE_HTML.match(text, start)
    if token is not None:
        newline = text.find("\n", start, token.end())
        while newline >= 0:
            if _block_boundary_at(text, newline):
                return None
            newline = text.find("\n", newline + 1, token.end())
    return token


def _code_span_end(text: str, start: int) -> int:
    """Consume matching backtick runs, or just an unmatched opening run."""
    opening_end = start + 1
    while text[opening_end : opening_end + 1] == "`":
        opening_end += 1
    for closing in re.finditer(r"`+", text[opening_end:]):
        if any(_block_boundary_at(text, index) for index in range(opening_end, opening_end + closing.start()) if text[index] == "\n"):
            break
        if len(closing.group()) == opening_end - start:
            return opening_end + closing.end()
    return opening_end


@dataclass(frozen=True, slots=True)
class _EmphasisOpener:
    """An unmatched delimiter run and its position in the output fragments."""

    part: int
    marker: str
    length: int
    can_close: bool


def _append_delimiters(run: re.Match[str], parts: list[str], openers: list[_EmphasisOpener]) -> None:
    """Pair CommonMark delimiter runs using their source flanks and original lengths."""
    marker = run.group()[0]
    length = len(run.group())
    before = run.string[run.start() - 1] if run.start() else " "
    after = run.string[run.end() : run.end() + 1] or " "
    before_punct = before in punctuation or unicodedata.category(before)[0] in "PS"
    after_punct = after in punctuation or unicodedata.category(after)[0] in "PS"
    left = not after.isspace() and (not after_punct or before.isspace() or before_punct)
    right = not before.isspace() and (not before_punct or after.isspace() or after_punct)
    can_open = left and (marker == "*" or not right or before_punct)
    can_close = right and (marker == "*" or not left or after_punct)

    remaining = length
    if can_close:
        for index in reversed(range(len(openers))):
            opener = openers[index]
            if opener.marker != marker:
                continue
            if (opener.can_close or can_open) and (opener.length + length) % 3 == 0 and length % 3:
                continue
            used = min(len(parts[opener.part]), remaining)
            parts[opener.part] = parts[opener.part][:-used]
            remaining -= used
            # Inner unmatched runs cannot cross this newly closed emphasis span.
            del openers[index + 1 :]
            if not parts[opener.part]:
                openers.pop()
            if not remaining:
                break
    if can_open and remaining:
        openers.append(_EmphasisOpener(len(parts), marker, length, can_close))
    parts.append(marker * remaining)


@dataclass(frozen=True, slots=True)
class VisibleLabel:
    """Rendered label and the zero-based physical source line of each character."""

    text: str
    lines: tuple[int, ...]

    @property
    def doi_fields(self) -> set[int]:
        """Return the visible value positions of DOI declarations, including soft breaks."""
        return {match.end() for match in _DOI_FIELD.finditer(self.text)} | {match.end() for match in re.finditer("⟨", self.text)}


def _label_source_lines(parts: Sequence[str], first_lines: Sequence[int]) -> Iterator[int]:
    """Map each rendered character to its physical line after emphasis pairing is complete."""
    for part, line in zip(parts, first_lines, strict=True):
        for char in part:
            yield line
            line += int(char == "\n")


def _inline_parts(
    text: str, literals: Mapping[int, tuple[int, str]], *, keep_autolink_delimiters: bool, anchors: dict[int, int] | None = None
) -> tuple[list[str], list[int]]:
    """Render original source tokens, consuming each pre-rendered span as a single literal."""
    parts = []
    first_lines = []
    openers: list[_EmphasisOpener] = []
    cursor = source_line = 0
    while cursor < len(text):
        start = cursor
        first_line = source_line
        if (literal := literals.get(cursor)) is not None:
            if anchors is not None:
                anchors[len(parts)] = cursor
            cursor, rendered = literal
            parts.append(rendered)
        elif text[cursor] == "`":
            end = _code_span_end(text, cursor)
            span = text[cursor:end]
            content = span.strip("`") or span
            if content[:1] in (" ", "\n") and content[-1:] in (" ", "\n") and content.strip(" \n"):
                first_line += int(content.startswith("\n"))
                content = content[1:-1]
            parts.append(content)
            cursor = end
        elif escape := _MARKDOWN_ESCAPE.match(text, cursor):
            # Physical newlines anchor diagnostics to the original Markdown.
            parts.append(_decode_escape(escape).replace("\n", " "))
            cursor = escape.end()
        elif run := _DELIMITER_RUN.match(text, cursor):
            _append_delimiters(run, parts, openers)
            cursor = run.end()
        elif autolink := _URI_AUTOLINK.match(text, cursor):
            parts.append(autolink.group() if keep_autolink_delimiters else autolink.group()[1:-1])
            cursor = autolink.end()
        elif tag := _inline_html_at(text, cursor):
            parts.append(" " if _HTML_BREAK.match(text, cursor) else "")
            cursor = tag.end()
        else:
            parts.append(text[cursor])
            cursor += 1
        first_lines.append(first_line)
        source_line += text.count("\n", start, cursor)
    return parts, first_lines


def visible_label(text: str, *, keep_autolink_delimiters: bool = False) -> VisibleLabel:
    """Render inline label text while retaining source lines for DOI diagnostics."""
    parts, first_lines = _inline_parts(text, {}, keep_autolink_delimiters=keep_autolink_delimiters)
    return VisibleLabel("".join(parts).replace("\n", " "), tuple(_label_source_lines(parts, first_lines)))


def _label_end(text: str, start: int) -> int | None:
    """A reference label ends at its first unescaped closing bracket."""
    for index in range(start + 1, len(text)):
        if text[index] in "[]" and _escaped(text, index):
            continue
        if text[index] == "[":
            return None
        if text[index] == "]":
            return index + 1
        if text[index] == "\n" and _block_boundary_at(text, index):
            return None
    return None


def _label(text: str) -> str | None:
    """Normalize a valid reference label for lookup, returning None for empty, oversized, or malformed labels."""
    if not 1 <= len(text) <= 999 or not text.strip():
        return None
    if any(char in "[]" and not _escaped(text, index) for index, char in enumerate(text)):
        return None
    return " ".join(text.casefold().split())


def _inline_end(text: str, start: int) -> int | None:
    """Recognize inline-link precedence only for a valid destination and title."""
    if text[start : start + 1] != "(":
        return None
    cursor = start + 1
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if text[cursor : cursor + 1] == ")":
        return None if re.search(r"\n[ \t]*\n", text[start:cursor]) else cursor + 1
    end = _destination_end(text, cursor, inline=True)
    if end is None:
        return None
    cursor = end
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if text[cursor : cursor + 1] != ")":
        title_end = _title_end(text, cursor) if cursor > end else None
        if title_end is None:
            return None
        cursor = title_end
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
    if text[cursor : cursor + 1] != ")" or re.search(r"\n[ \t]*\n", text[start:cursor]):
        return None
    return cursor + 1


def _reference_candidate(text: str, start: int, end: int) -> tuple[str | None, int]:
    """Return the reference label and its end offset."""
    label = _label(text[start + 1 : end - 1])
    if text[end : end + 1] == "[" and (label_end := _label_end(text, end)) is not None:
        raw_label = text[end + 1 : label_end - 1]
        explicit = _label(raw_label) if raw_label else label
        if raw_label == "" or explicit is not None:
            return explicit, label_end
    return label, end


def _close_link(text: str, opening: _OpenBracket, end: int, definitions: dict[str, str]) -> _LinkMatch | None:
    """Resolve an active opening bracket to an inline or defined reference link, or return None."""
    if not opening.active:
        return None
    label = None
    match_end = _inline_end(text, end)
    if match_end is None:
        label, match_end = _reference_candidate(text, opening.start, end)
        if label not in definitions:
            return None
    return _LinkMatch(opening.start - int(opening.image), match_end, text[opening.start + 1 : end - 1], label, opening.image)


def _deactivate_outer_links(stack: list[_OpenBracket]) -> None:
    """A nested link disables outer links until its containing image boundary."""
    for opening in reversed(stack):
        if opening.image:
            break
        opening.active = False


def _literal_inline_end(text: str, start: int) -> int | None:
    """Skip tokens whose contents cannot open or close a Markdown link label."""
    if text[start] == "`":
        return _code_span_end(text, start)
    token = _MARKDOWN_ESCAPE.match(text, start) or _URI_AUTOLINK.match(text, start) or _inline_html_at(text, start)
    return token.end() if token else None


def _anchor_target(text: str, start: int, end: int) -> tuple[str, int, int] | None:
    """Read an href only from the attributes of an actual inline anchor."""
    if not re.match(r"<a[ \t\n]", text[start : start + 3], re.IGNORECASE):
        return None
    for attribute in re.finditer(_HTML_ATTRIBUTE, text[start:end]):
        name, separator, value = attribute[0].partition("=")
        if separator and name.strip().casefold() == "href":
            trimmed = value.lstrip()
            quoted = trimmed.startswith(("'", '"'))
            url = trimmed[1:-1] if quoted else trimmed
            offset = start + attribute.end() - len(trimmed) + int(quoted)
            return html.unescape(url).strip(), offset, end
    return None


def _anchor_span(text: str, start: int, end: int, matches: list[_LinkMatch], anchor: int | None) -> int | None:
    """Preserve the destination even if the closing tag is missing."""
    if target := _anchor_target(text, start, end):
        matches.append(_LinkMatch(start, end, "", None, image=False, anchor=target))
        return len(matches) - 1
    if anchor is not None and re.fullmatch(r"</a\s*>", text[start:end], re.IGNORECASE):
        opening = matches[anchor]
        matches[anchor] = _LinkMatch(opening.start, end, text[opening.end : start], None, image=False, anchor=opening.anchor)
        return None
    return anchor


def _link_matches(text: str, definitions: dict[str, str]) -> list[_LinkMatch]:
    """Parse inline structure in source order, skipping consumed code and targets."""
    matches: list[_LinkMatch] = []
    stack: list[_OpenBracket] = []
    anchor: int | None = None
    cursor = 0
    while cursor < len(text):
        char = text[cursor]
        if (end := _literal_inline_end(text, cursor)) is not None:
            current = _anchor_span(text, cursor, end, matches, anchor)
            if current is not None and current != anchor:
                _deactivate_outer_links(stack)
            anchor = current
            cursor = end
            continue
        if text[cursor : cursor + 2] == "![":
            stack.append(_OpenBracket(cursor + 1, image=True))
            cursor += 2
            continue
        if char == "[":
            stack.append(_OpenBracket(cursor, image=False))
        elif char == "]" and stack:
            match = _close_link(text, stack.pop(), cursor + 1, definitions)
            if match is not None:
                matches.append(match)
                cursor = match.end
                if not match.image:
                    _deactivate_outer_links(stack)
                continue
        elif char == "\n" and _block_boundary_at(text, cursor):
            stack.clear()
            anchor = None
        cursor += 1
    return matches


def _mask_definition_lines(lines: Sequence[str], parsed: tuple[ReferenceDefinition, ...]) -> str:
    """Hide definitions from link discovery while retaining every source offset."""
    definition_lines = {index for definition in parsed for index in range(definition.start, definition.end)}
    return "\n".join(" " * len(line) if index in definition_lines else line for index, line in enumerate(lines))


def inline_links(text: str, parsed: tuple[ReferenceDefinition, ...] = (), *, paragraph: bool = False) -> tuple[InlineLink, ...]:
    """Resolve inline destinations and reference uses with their physical source lines."""
    if parsed and not paragraph:
        text = _mask_definition_lines(text.split("\n"), parsed)
    links = []
    definitions = _definition_destinations(parsed)
    matches = _link_matches(text, definitions)
    newlines = [match.start() for match in re.finditer("\n", text)] if matches else []
    images = [match for match in matches if match.image]
    for match in matches:
        visible_label = not match.image and not any(image.start < match.start < image.end for image in images)
        text_start = match.start + int(match.image) + 1
        if match.anchor is not None:
            destination, start, text_start = match.anchor
        elif match.label is not None:
            if not visible_label:
                continue
            start = match.start
            destination = definitions[match.label]
        else:
            start = match.start + int(match.image) + len(match.text) + len("[](")
            while start < len(text) and text[start].isspace():
                start += 1
            end = _destination_end(text, start, inline=True)
            destination = _link_destination(text[start:end]) if end is not None else ""
        links.append(
            InlineLink(destination, match.text, match.start, match.end, bisect_left(newlines, start), bisect_left(newlines, text_start), visible_label)
        )
    return tuple(links)


def _definition_destinations(parsed: tuple[ReferenceDefinition, ...]) -> dict[str, str]:
    """Index reference destinations by normalized label, preserving the first definition."""
    definitions: dict[str, str] = {}
    for definition in parsed:
        definitions.setdefault(definition.label, definition.destination)
    return definitions


def _mask_ranges(text: str, spans: Iterable[tuple[int, int]]) -> str:
    """Replace selected characters with spaces, preserving newlines and source offsets."""
    for start, end in spans:
        text = text[:start] + re.sub(r"[^\n]", " ", text[start:end]) + text[end:]
    return text


def mask_images(text: str, parsed: tuple[ReferenceDefinition, ...] = (), *, include_links: bool = False) -> str:
    """Exclude balanced image descriptions while retaining source offsets."""
    matches = _link_matches(text, _definition_destinations(parsed))
    images = [match for match in matches if match.image]
    spans = [(image.start, image.end) for image in images]
    if include_links:
        spans.extend((match.start, match.end) for match in matches if not match.image and any(match.text == text[image.start : image.end] for image in images))
    return _mask_ranges(text, spans)


def replace_html_breaks(text: str) -> str:
    """Remove actual HTML line breaks while retaining literal Markdown claims."""
    if "<br" not in text.lower():
        return text
    parts = []
    start = 0
    cursor = 0
    while cursor < len(text):
        end = _literal_inline_end(text, cursor)
        if end is not None and _HTML_BREAK.match(text, cursor):
            parts.extend((text[start:cursor], " "))
            start = end
        cursor = end if end is not None else cursor + 1
    return "".join([*parts, text[start:]])


def _url_literals(text: str, links: Sequence[InlineLink | _LinkMatch]) -> dict[int, tuple[int, str]]:
    """Protect punctuation within raw DOI paths, leaving enclosing emphasis to Markdown."""
    outside = _mask_ranges(text, ((link.start, link.end) for link in links))
    literals = {}
    for start, url in raw_doi_urls(outside):
        # A raw URL may adjoin HTML. Preserve encoded delimiters and non-tag DOI syntax.
        for delimiter in re.finditer("<", url):
            if _inline_html_at(outside, start + delimiter.start()):
                url = url[: delimiter.start()]
                break
        # A path may itself end in asterisks or underscores. Only expose a
        # matching delimiter run immediately surrounding the entire URL.
        if start and text[start - 1] in "*_":
            marker = text[start - 1]
            left = start
            while left and text[left - 1] == marker:
                left -= 1
            url = url.removesuffix(text[left:start])
        literals[start] = (start + len(url), url)
    return literals


def collect_claims(lines: Sequence[str], doi_idx: int, parsed: tuple[ReferenceDefinition, ...], *, masked_entry: str | None = None) -> str:
    """Derive citation claims separately from raw source and hidden identifiers."""
    for definition in parsed:
        if definition.start <= doi_idx < definition.end:
            # Link titles decode punctuation escapes and character references but keep inline markup literal.
            return _MARKDOWN_ESCAPE.sub(_decode_escape, definition.title)
    text = masked_entry if masked_entry is not None else mask_images(collect_entry(lines, doi_idx, parsed), parsed, include_links=True)
    rendered = _render_inline(text, inline_links(text, parsed, paragraph=True), parsed)
    return rendered.citation_text().replace("\n", " ")


def _normalize_month_dates(text: str) -> str:
    """Recognize a month only when attached to an actual year slot."""

    def normalize(match: re.Match[str]) -> str:
        months: tuple[str, ...] = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
        month = months.index(match.group(1)[:3].lower()) + 1
        return str(match[3]) if _valid_date(int(match[3]), month, int(match[2] or 1)) else match.group()

    return re.sub(rf"\b({_MONTH})\.?\s+(?:(\d{{1,2}}),\s+)?([12]\d{{3}})\b", normalize, text, flags=re.IGNORECASE)


def _year_text(entry: str, *, exclude_title: str | None = None) -> str:
    """Remove identifiers without disturbing the original pagination syntax."""
    text = re.sub(r"https?://[^\s<>]+", "", _without_identifiers(entry), flags=re.IGNORECASE)
    if exclude_title is not None:
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", exclude_title))
        if words:
            title = r"(?<!\w)" + r"[\W_]+".join(map(re.escape, words)) + r"(?!\w)"
            text = re.sub(title, " ", unicodedata.normalize("NFC", text), count=1, flags=re.IGNORECASE)
    # Visible arXiv labels can show just YYMM.NNNN[N], optionally followed by a version.
    return re.sub(r"\b[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}(?:v[0-9]+)?\b", " ", text, flags=re.IGNORECASE)


_RANGE_END = r"\s*(?:--?|[\u2013\u2014])\s*\d+"
_PAGE = rf"(?:\(\d+\)|\[\d+\]|\d+)(?:{_RANGE_END})?"
_LOCATORS = re.compile(
    rf"(?=(?:{_PAGINATION}(?P<pages>{_PAGE}(?:\s*,\s*{_PAGE})*)"
    rf"|\b{_LOCATOR_LABEL}\b\.?\s*[:#]?\s*[(\[]?\s*(?P<number>\d+(?:{_RANGE_END})?)\b))",
    re.IGNORECASE,
)


def _without_locators(text: str) -> str:
    """Mask only numbers assigned to locator slots. Preserve the syntax of the date clause."""
    # Internal whitespace cannot change a number's role. The space before
    # a parenthesis distinguishes a compact issue from a publication year.
    text = re.sub(r"([(\[])\s*(\d+)\s*([)\]])", r"\1\2\3", text)
    # A standard has an edition designator followed by a separate date.
    standard = r"\bIEEE\s+(?:Std\.?\s+)?[\d.]+-(\d{4})\b"
    text = re.sub(standard + r"\s*,\s*([12]\d{3}):", r"\1, (\2):", text, flags=re.IGNORECASE)
    text = re.sub(standard, r"\1", text, flags=re.IGNORECASE)
    chars = list(text)
    for match in _LOCATORS.finditer(text):
        start, end = match.span("pages" if match["pages"] else "number")
        chars[start:end] = " " * (end - start)
    return re.sub(rf"{_VOLUME}(?=\s*:)|\b\d+\(\d+\)|\b\d+(?=\s+[\[(]\d+[\])])", " ", "".join(chars))


def _observed_years(text: str) -> tuple[str, ...]:
    """Retain all year-like observations except page ranges, including standard numbers."""
    chars = list(text)
    for match in _LOCATORS.finditer(text):
        for pages in re.finditer(rf"\d+{_RANGE_END}\b", match["pages"] or ""):
            start = match.start("pages") + pages.start()
            chars[start : start + len(pages[0])] = " " * len(pages[0])
    return _years("".join(chars))


def _years(text: str) -> tuple[str, ...]:
    return tuple(sorted(set(re.findall(r"\b[12][0-9]{3}\b", text))))


@dataclass(frozen=True, slots=True)
class CitationYears:
    """Keep the observed years distinct from those established by the citation."""

    observed: tuple[str, ...]
    eligible: tuple[str, ...]
    has_unattributed_years: bool
    identified: bool
    clause_year: str | None

    @classmethod
    def parse(cls, claims: str, citation: ParsedCitation | None = None, title: str | None = None, container: str | None = None) -> CitationYears:
        """Separate observations from date evidence before any consumer judges the work."""
        observed = _year_text(claims)
        details = citation.publication_details if citation else _year_text(claims, exclude_title=title)
        details = _without_identifiers(details).strip(" .,⟨")
        details = re.sub(r"\bdoi\s*:?\s*$", "", details, flags=re.IGNORECASE).strip(" .,")
        dated = _without_locators(_normalize_month_dates(_year_text(details) if citation else details))
        eligible = set(_years(dated))
        author_date = citation.author_date if citation else None
        if author_date is not None:
            eligible.add(author_date)
        years = tuple(sorted(eligible))
        venue = after_citation_venue(dated, container) if container is not None else dated
        clause = re.split(r"\.\s+(?=[^\W\d_])", venue, maxsplit=1)[0]
        slot = re.search(r"(?:,\s*(\d{4})|\((\d{4})\))(?=[.,:;]|$)", clause)
        clause_year = (slot[1] or slot[2]) if slot else None
        identified = _identified_date(details, dated, venue, author_date, quoted=bool(citation and citation.quoted and container is None))
        return cls(_observed_years(observed), years, _years(_without_locators(observed)) != years, identified, clause_year)


def _identified_date(details: str, dated: str, venue: str, author_date: str | None, *, quoted: bool) -> bool:
    """Use only unmasked date slots. The original clause supplies punctuation and venue shape."""
    if venue != dated:
        anchored = author_date is not None or re.search(r"\(\s*[12]\d{3}\s*\)", venue) or re.fullmatch(r"[12]\d{3}", venue.strip(" .,"))
        return bool(anchored and re.fullmatch(rf"(?:[\s.,:()0-9\u2013\u2014-]|\b{_LOCATOR_LABEL}\b)*", venue, re.IGNORECASE))
    if quoted and re.fullmatch(r"[^0-9():]+ \d+\.\d+ \(\d{4}\):\s*\d+[-\u2013\u2014]\d+", details):
        return bool(re.search(r"\([12]\d{3}\)", dated))
    return (not details.strip(" ().,") and author_date is not None) or bool(re.fullmatch(r"(?:[12]\d{3}|\([12]\d{3}\))", dated))


def _definition_dois(parsed: tuple[ReferenceDefinition, ...]) -> dict[int, list[str]]:
    """Extract complete link destinations and scan the title prose on its source lines."""
    definition_content: dict[int, list[str]] = {}
    for definition in parsed:
        for idx in range(definition.start, definition.end):
            definition_content[idx] = []
        if match := DOI_URL.fullmatch(definition.destination):
            definition_content[definition.destination_line].append(match.group())
        else:
            definition_content[definition.destination_line].extend(doi_candidates_from_line(definition.destination))
        for offset, title_line in enumerate(definition.title.splitlines()):
            definition_content[definition.title_line + offset].extend(doi_candidates_from_line(title_line))
    return definition_content


_DOI_FIELD = re.compile(r"\bdoi[ \t]*:[ \t]*(?:\n[ \t]*)?", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _RenderedLink:
    """Position of a rendered label, independent of its destination's source line."""

    start: int
    end: int
    link: InlineLink
    target: Doi | None


def _resolver_target(raw: str) -> Doi | None:
    """Ordinary links, including non-DOI resolver pages, carry no identifier."""
    if DOI_URL.fullmatch(raw):
        try:
            return Doi.parse(raw)
        except ValueError:
            return None
    return None


@dataclass(frozen=True, slots=True)
class _RenderedInline:
    """One visible stream with source coordinates and the destinations it crosses."""

    visible: VisibleLabel
    spans: tuple[_RenderedLink, ...]
    literal_urls: tuple[tuple[int, str], ...]

    def citation_text(self) -> str:
        """Separate linked locators next to the DOI from the work's printed claims."""
        text = self.visible.text
        separators = " \t\n.,;|·\u2013\u2014"
        for span in reversed(self.spans):
            if span.target is not None or not re.match(r"https?://", span.link.destination, re.IGNORECASE):
                continue
            label = text[span.start : span.end].strip()
            if not re.fullmatch(r"Full text|Appendix(?:\s+[A-Z0-9])?(?:,\s*pp?\.\s*\d+(?:[-\u2013]\d+)?)?", label, re.IGNORECASE):
                continue
            before, after = text[: span.start].rstrip(separators), text[span.end :].lstrip(separators)
            printed = DISPLAYED_DOI.search(before)
            if not after and (re.search(r"\bDOI$", before, re.IGNORECASE) or (printed and printed.end() == len(before))):
                return before
            if before[-1:].isdigit() and (re.match(r"DOI\b", after, re.IGNORECASE) or DISPLAYED_DOI.match(after)):
                return f"{before}. {after}"
        return text


def _render_inline(text: str, links: tuple[InlineLink, ...], parsed: tuple[ReferenceDefinition, ...]) -> _RenderedInline:
    """Resolve formatting within each label, then scan the complete rendered prose."""
    literals = _url_literals(text, links)
    labels = {}
    for link in links:
        label = visible_label(mask_images(link.text, parsed), keep_autolink_delimiters=True) if link.visible_label else VisibleLabel("", ())
        labels[link.start] = (link, label)
        literals[link.start] = (link.end, label.text)
    anchors: dict[int, int] = {}
    parts, first_lines = _inline_parts(text, literals, keep_autolink_delimiters=True, anchors=anchors)
    lines: list[int] = []
    spans = []
    literal_urls = []
    for index, part in enumerate(parts):
        if (source := anchors.get(index)) is not None and source in labels:
            link, label = labels[source]
            spans.append(_RenderedLink(len(lines), len(lines) + len(part), link, _resolver_target(link.destination)))
            lines.extend(link.text_line + line for line in label.lines)
        else:
            if source is not None:
                literal_urls.append((len(lines), part))
            lines.extend(_label_source_lines((part,), (first_lines[index],)))
    return _RenderedInline(VisibleLabel("".join(parts), tuple(lines)), tuple(spans), tuple(literal_urls))


@dataclass(frozen=True, slots=True)
class _PrintedClaim:
    """One whole visible name, bound to every resolver destination it crosses."""

    line: int
    raw: str
    doi: Doi
    declared: bool
    targets: tuple[tuple[int, Doi], ...]
    ambiguous_display: str | None = None

    def __post_init__(self) -> None:
        """Reject an empty name after removing surrounding prose."""
        if self.declared and re.fullmatch(_DOI_PREFIX, self.doi.name):
            msg = "Printed DOI has an empty suffix"
            raise ValueError(msg)


def _printed_name(match: re.Match[str], fields: set[int], spans: list[_RenderedLink], url: str | None) -> tuple[str, bool, str | None]:
    """An enclosing link can supply exact delimiters but cannot cut a name in two."""
    start, end = match.span()
    text = match.string
    raw = url or prose_doi_text(match, trim=True)
    declared = start in fields or (bool(match["path"]) and not any(span.target is not None for span in spans))
    if start and start - 1 in fields and text[start - 1] == "[" and "]" in match[0]:
        return match[0].rsplit("]", 1)[0], True, None
    if not spans:
        return raw, declared, None
    first = spans[0]
    if first.start <= start and first.end >= end:
        if first.start == start and first.end == end:
            exact = prose_doi_text(match)
            if declared or (first.target is not None and first.target.identity == Doi.parse(exact).identity):
                raw = exact
    elif declared and match["bare"] and text[start - 1] != "⟨" and first.start > start and first.target is None:
        # A final prose link can also be the end of a bare DOI. Keep the
        # original source candidate but never verify the shorter name alone.
        prefix = text[start : first.start]
        if first.end == start + len(raw) and re.fullmatch(_DOI_PREFIX + r".+", prefix) and text[first.start].isalnum():
            return prefix, declared, raw
    return raw, declared, None


def _display_claims(rendered: _RenderedInline) -> Iterator[_PrintedClaim]:
    """Sweep source-ordered spans once, even for a long bibliography."""
    visible = rendered.visible
    fields = visible.doi_fields
    urls = dict(raw_doi_urls(visible.text))
    # Adjacent link labels cannot extend a raw resolver URL. Explicit
    # declarations still use the complete rendered name across formatting.
    for start, literal in rendered.literal_urls:
        if start not in fields and start in urls and urls[start].startswith(literal):
            urls[start] = literal
    cursor = 0
    for match, _ in displayed_dois(visible.text):
        start = match.start()
        while cursor < len(rendered.spans) and rendered.spans[cursor].end <= start:
            cursor += 1
        spans = []
        for index in range(cursor, len(rendered.spans)):
            span = rendered.spans[index]
            if span.start >= match.end():
                break
            if span.end > span.start:
                spans.append(span)
        raw, declared, ambiguous = _printed_name(match, fields, spans, urls.pop(start, None))
        targets = tuple((span.link.line, span.target) for span in spans if span.target is not None)
        yield _PrintedClaim(visible.lines[start], raw, Doi.parse(raw), declared, targets, ambiguous)
    for start, url in urls.items():
        if target := _resolver_target(url):
            yield _PrintedClaim(visible.lines[start], url, target, declared=True, targets=())


def _inline_inventory(text: str, parsed: tuple[ReferenceDefinition, ...]) -> tuple[dict[int, list[str]], dict[tuple[str, int], list[str]]]:
    """Keep literal destinations and printed declarations, binding conflicts to the destination."""
    links = inline_links(text, parsed)
    rendered = _render_inline(_mask_definition_lines(text.split("\n"), parsed), links, parsed)
    candidates: dict[int, list[str]] = {}
    conflicts: dict[tuple[str, int], list[str]] = {}
    for link in links:
        if DOI_URL.fullmatch(link.destination):
            candidates.setdefault(link.line, []).append(link.destination)
    for claim in _display_claims(rendered):
        if claim.ambiguous_display is not None:
            conflicts.setdefault((claim.doi.identity, claim.line), []).append(
                f"ambiguous displayed DOI {claim.ambiguous_display} on line {claim.line + 1}; separate adjacent prose or enclose the full DOI"
            )
        for source_line, target in claim.targets:
            if claim.doi.identity != target.identity and claim.doi.name.partition("/")[2]:
                displayed = re.sub("^" + DOI_RESOLVER, "", claim.raw, count=1)
                conflicts.setdefault((target.identity, source_line), []).append(
                    f"displayed DOI {displayed} on line {claim.line + 1} differs from linked DOI {target.value}"
                )
        if claim.declared and not any(claim.doi.identity == target.identity for _, target in claim.targets):
            candidates.setdefault(claim.line, []).append(claim.raw)
    return candidates, conflicts


def doi_candidates_from_line(line: str) -> list[str]:
    """Read literal destinations and rendered declarations in definition prose."""
    return [raw for values in _inline_inventory(line, ())[0].values() for raw in values]


def raw_doi_urls(line: str) -> Iterator[tuple[int, str]]:
    """Yield starting offsets and DOI URLs, preserving delimited autolink paths."""
    cursor = 0
    for autolink in _DOI_AUTOLINK.finditer(line):
        for match in DOI_URL.finditer(line, cursor, autolink.start()):
            yield match.start(), prose_doi_text(match, trim=True)
        yield autolink.start() + 1, autolink.group()[1:-1]
        cursor = autolink.end()
    for match in DOI_URL.finditer(line, cursor):
        yield match.start(), prose_doi_text(match, trim=True)


def doi_occurrences(lines: list[str], parsed: tuple[ReferenceDefinition, ...]) -> Iterator[tuple[int, dict[Doi, tuple[str, ...]]]]:
    """Yield each source line's distinct linked identifiers with their displayed-label conflicts."""
    definition_content = _definition_dois(parsed)
    link_content, conflicts = _inline_inventory("\n".join(lines), parsed)

    for idx in range(len(lines)):
        candidates = definition_content.get(idx, link_content.get(idx, []))
        line_dois: dict[str, Doi] = {}
        for raw in candidates:
            try:
                doi = Doi.parse(raw)
            except ValueError:
                continue
            line_dois.setdefault(doi.identity, doi)
        if line_dois:
            yield idx, {doi: tuple(conflicts.get((identity, idx), ())) for identity, doi in line_dois.items()}


_IDENTITY_LABEL = r"authors?|byline|by|title"
# A new block or field ends a labelled value. Punctuation between people
# remains part of the byline, including semicolons and vertical bars.
_IDENTITY_FIELD = re.compile(
    rf"(?:^|(?<=[.;|]))[^\S\n]*({_IDENTITY_LABEL})\s*:\s*(.*?)"
    rf"(?=$|[.;|]?\s+(?:(?:{_IDENTITY_LABEL})\s*:|(?:doi|edition|{_DATE_LABEL})\b))",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(slots=True)
class _Passage:
    """Keep the scope of a publisher assertion with its visible text and links."""

    scope: str = "page"
    list_group: int = 0
    chunks: list[str] = field(default_factory=list)
    links: set[str] = field(default_factory=set)


class _PrimaryListings(HTMLParser):
    """Keep evidence from adjacent publisher entries in separate passages."""

    _void = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
    _entries = frozenset({"article", "li", "tr"})
    _blocks = frozenset(
        {
            "address",
            "blockquote",
            "br",
            "dd",
            "div",
            "dl",
            "dt",
            "figcaption",
            "figure",
            "footer",
            "header",
            "hr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "main",
            "p",
            "pre",
            "section",
            "td",
            "th",
        }
    )
    _lists = frozenset({"ul", "ol", "menu"})
    _containers = _lists | {"table", "thead", "tbody", "tfoot"}

    def __init__(self) -> None:
        super().__init__()
        self.passages = [_Passage()]
        self.list_group = 0
        self.open_elements: list[str] = []
        self.inert: list[str] = []
        self.site_names: dict[str, set[str]] = {}

    @property
    def _in_entry(self) -> bool:
        return not self._entries.isdisjoint(self.open_elements)

    def _close_element(self, tag: str) -> bool:
        """Close the matching element and any entries whose end tags were omitted."""
        for index in reversed(range(len(self.open_elements))):
            if self.open_elements[index] == tag:
                ended_entry = not self._entries.isdisjoint(self.open_elements[index:])
                del self.open_elements[index:]
                return ended_entry
        return tag in self._entries  # A stray entry end tag still separates listings.

    def listings(self) -> Iterator[PublicationPassage]:
        """Expose complete visible passages and their linked identifiers to both evidence formats."""
        for passage in self.passages:
            content = "".join(passage.chunks)
            paragraphs = [content] if passage.scope in self._entries else re.split(r"\r?\n[^\S\n]*\n", content)
            for paragraph in paragraphs:
                if text := " ".join(paragraph.split()):
                    yield PublicationPassage(
                        text,
                        "h1" if passage.scope == "masthead" and {text.casefold()} not in self.site_names.values() else passage.scope,
                        frozenset(passage.links),
                        frozenset(doi.identity for _, doi in displayed_dois(text, trim=True)),
                        tuple((match[1], match[2].strip()) for match in _IDENTITY_FIELD.finditer(paragraph)),
                        passage.list_group,
                    )

    def _record_links(self, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if key == "href" and value is not None and (target := _resolver_target(value.strip())):
                self.passages[-1].links.add(target.identity)

    def _close_hidden_entry(self, tag: str) -> None:
        """An implied end closes a hidden entry and its descendants, up to the nearest nested container."""
        for index in reversed(range(len(self.inert))):
            element = self.inert[index]
            if element in self._containers or element in {"template", "noscript", "script", "style"}:
                return
            if element == tag:
                del self.inert[index:]
                return
        # A visible entry can own a hidden descendant with an omitted end tag.
        if self.open_elements[-1:] == [tag]:
            self.inert.clear()

    def _hidden_element(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        """Track hidden entries until their explicit or implied boundary."""
        if tag in {"li", "tr"}:
            self._close_hidden_entry(tag)
        fields = dict(attrs)
        hidden = "hidden" in fields or re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", fields.get("style") or "", re.IGNORECASE)
        if tag in {"head", "template", "noscript", "script", "style", "title"} or tag in self.inert or hidden or (self.inert and tag in self._containers):
            if tag not in self._void:
                self.inert.append(tag)
            return True
        return bool(self.inert)

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Begin a passage at each listing entry and keep nested blocks within it."""
        if self._hidden_element(tag, attrs):
            return
        if tag == "a":
            self._record_links(attrs)
        if tag in self._entries:
            if tag in {"li", "tr"} and self.open_elements and self.open_elements[-1] == tag:
                self.open_elements.pop()
            self.open_elements.append(tag)
            self.passages.append(_Passage(scope=tag, list_group=self.list_group))
        elif tag in {"div", "p", "section", "h1", "h2", "h3", "h4", "h5", "h6"} and not self._in_entry:
            self.passages.append(_Passage(scope="masthead" if tag == "h1" and "header" in self.open_elements else tag))
        else:
            if tag in self._lists:
                self.list_group += 1
            if tag in self._containers or (tag == "header" and not self._in_entry):
                self.open_elements.append(tag)
            if tag in self._blocks or tag in self._containers:
                self.passages[-1].chunks.append("\n" if self._in_entry else " ")

    @override
    def handle_endtag(self, tag: str) -> None:
        """Separate adjacent entries even when the publisher omitted an end tag."""
        if tag in self._void:
            return
        if tag in self._containers:
            self._close_hidden_entry("li" if tag in self._lists else "tr")
        elif tag in {"li", "tr"}:
            hidden_entry = tag in self.inert
            self._close_hidden_entry(tag)
            if hidden_entry:
                return
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
            return
        if tag in self._lists:
            self.list_group += 1
        entry_ended = (tag in self._entries or tag in self._containers or (tag == "header" and not self._in_entry)) and self._close_element(tag)
        if entry_ended or (tag in {"div", "p", "section", "h1"} and not self._in_entry):
            self.passages.append(_Passage(scope=self.open_elements[-1] if self._in_entry else "page", list_group=self.list_group))
        elif tag in self._blocks or tag in self._containers:
            self.passages[-1].chunks.append("\n" if self._in_entry else " ")

    @override
    def handle_data(self, data: str) -> None:
        """Collapse whitespace within listing entries and retain other text as supplied."""
        if not self.inert:
            self.passages[-1].chunks.append(re.sub(r"\s+", " ", data) if self._in_entry else data)


class _PrimaryParser(_PrimaryListings):
    """Collect one Highwire record from an explicit document head, never across listings."""

    fields = frozenset({"citation_title", "citation_author", "citation_doi", "citation_publication_date", "citation_online_date"})

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, list[str]] = {}
        self.in_head = False
        self.closed_head = False
        self.articles = 0
        self.body_started = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if self.inert and self.inert != ["head"]:
            return
        if tag == "head":
            if self.in_head or self.closed_head or self.body_started:
                msg = "publisher metadata requires a single document head"
                raise ValueError(msg)
            self.in_head = True
        if tag == "article":
            self.articles += 1
        if tag in {"body", "article"}:
            if self.in_head:
                msg = "publisher metadata cannot overlap the visible listing"
                raise ValueError(msg)
            self.body_started = True
        if tag == "meta":
            self._metadata(attrs)

    def _metadata(self, attrs: list[tuple[str, str | None]]) -> None:
        """Bind publisher names and citation fields only inside the document head."""
        fields = dict(attrs)
        name = (fields.get("name") or "").casefold()
        site = name if name == "citation_publisher" else (fields.get("property") or "").casefold()
        if self.in_head and len(attrs) == len(fields) and site in {"citation_publisher", "og:site_name"}:
            self.site_names.setdefault(site, set()).add(" ".join((fields.get("content") or "").split()).casefold())
        if name in self.fields:
            value = (fields.get("content") or "").strip()
            if not self.in_head or not value or len(attrs) != len(fields):
                msg = "publisher metadata requires unambiguous head fields"
                raise ValueError(msg)
            self.values.setdefault(name, []).append(value)

    @override
    def handle_endtag(self, tag: str) -> None:
        super().handle_endtag(tag)
        if tag == "head" and not self.inert:
            if not self.in_head:
                msg = "publisher metadata has an unmatched head"
                raise ValueError(msg)
            self.closed_head = True
            self.in_head = False

    def head_record(self) -> PublisherCitation | None:
        """Never supplement an incomplete head with fields from visible listings."""
        if not self.values:
            return None
        if self.articles > 1 or not self.closed_head or self.in_head:
            msg = "publisher metadata cannot combine separate listings"
            raise ValueError(msg)
        return PublisherCitation(
            Doi.parse(self.single("citation_doi")).identity,
            self.single("citation_title"),
            tuple(self.values.get("citation_author", ())),
            self.year("citation_publication_date"),
            self.year("citation_online_date"),
        )

    def single(self, field: str) -> str:
        """Reject duplicate as well as missing singleton fields."""
        values = self.values.get(field, [])
        if not self.closed_head or len(values) != 1:
            msg = "publisher metadata requires one complete citation"
            raise ValueError(msg)
        return values[0]

    def year(self, field: str) -> str:
        """Accept a calendar year with optional month and day in a single date field."""
        return publisher_year(self.single(field))


def publisher_year(value: str) -> str:
    """Read a single calendar date at the publisher's stated precision."""
    if not re.fullmatch(r"[1-9][0-9]{3}(?:[/-][0-9]{1,2}){0,2}", value):
        msg = "publisher metadata has an ambiguous publication date"
        raise ValueError(msg)
    parts = list(map(int, re.split("[/-]", value)))
    date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
    return value[:4]


class PublisherListing(_PrimaryParser):
    """Read a structured single-work page whose navigation can also contain other publications."""

    fields = _PrimaryParser.fields | {
        "citation_inbook_title",
        "citation_publisher",
        "citation_isbn",
        "citation_edition",
        "citation_firstpage",
        "citation_lastpage",
        "citation_conference_abbrev",
    }

    @classmethod
    def parse(cls, content: str) -> PublisherListing:
        """Keep citation metadata from the head separate from visible bibliographic entries."""
        parser = cls()
        parser.feed(content)
        parser.close()
        if parser.in_head or (parser.values and not parser.closed_head):
            msg = "incomplete publisher metadata"
            raise ValueError(msg)
        return parser


@dataclass(frozen=True, slots=True)
class PublisherCitation:
    """A unique head record, including the ordered Highwire author fields."""

    doi: str
    title: str
    authors: tuple[str, ...]
    printed: str
    online: str

    def corroborate(self, identity: PublicationIdentity, expected: str, online: str | None) -> None:
        """Check every metadata assertion even if the submission quotes visible text."""
        if self.doi != expected or title_identity(self.title) != title_identity(identity.title):
            msg = "publisher metadata identifies a different DOI or title"
            raise ValueError(msg)
        if not identity.primary_byline_matches(self.authors):
            msg = "publisher metadata identifies different authors"
            raise ValueError(msg)
        if self.printed != identity.year or (online is not None and self.online != online):
            msg = "publisher metadata does not corroborate the print and online dates"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PublicationPassage:
    """An individually selectable passage and its complete identifier evidence."""

    text: str
    scope: str
    links: frozenset[str]
    printed: frozenset[str]
    assertions: tuple[tuple[str, str], ...]
    list_group: int

    def contains(self, excerpt: str) -> bool:
        """Do not let an excerpt truncate either boundary of a printed DOI."""
        spans = [(match.start(), match.start() + len(trim_prose_doi(match.group()))) for match in DISPLAYED_DOI.finditer(self.text)]
        return any(
            all(not (start < passage.start() < end or start < passage.end() < end) for start, end in spans)
            for passage in re.finditer(re.escape(excerpt), self.text)
        )

    def concerns_publication(self, identity: PublicationIdentity, expected: str, *, has_head: bool) -> bool:
        """A separate article is a record. Table rows and list items can be fields of the current record."""
        identifiers = self.links | self.printed
        if self.scope == "article":
            return has_head or expected in identifiers or identity_text(identity.title) in identity_text(self.text)
        if self.scope == "h1":
            return True
        if identifiers:
            # A link to this very record can be navigation rather than an asserted title.
            return not (
                has_head
                and self.links == {expected}
                and not (self.printed or self.assertions)
                and re.fullmatch(r"(?:read|view|download) (?:the )?(?:full[ -]text|article|pdf)", self.text, re.IGNORECASE)
            )
        # Page navigation and abstract prose supply no bibliographic assertions.
        return bool(
            re.search(rf"\b(?:{_DATE_LABEL}|authors?|byline|edition|edn|version|volume|issue|reprint|title|doi)\b", self.text, re.IGNORECASE)
            or _years(self.text)
            or identity_text(identity.title) in identity_text(self.text)
        )

    def agrees(self, identity: PublicationIdentity, expected: str, online: str | None) -> bool:
        """A partial visible assertion may supply a contradiction, never missing proof."""
        if (self.links | self.printed) - {expected}:
            return False
        dates = parse_publication_dates(self.text, title=identity.title, authors=identity.authors, venue=identity.container, archive=False)
        if dates is None or not dates.consistent_with(printed=identity.year, online=online or identity.year):
            return False
        return identity.primary_problem(self.text, partial=True) is None


@dataclass(frozen=True, slots=True)
class PrimaryDocument:
    """A digest-bound source has one interpretation regardless of the requested disposition."""

    head: PublisherCitation | None
    passages: tuple[PublicationPassage, ...]

    @classmethod
    def parse(cls, content: str) -> PrimaryDocument:
        """Read head metadata and visible records from the very same document."""
        parser = _PrimaryParser()
        parser.feed(content)
        parser.close()
        return cls(parser.head_record(), tuple(parser.listings()))

    def select(self, excerpt: str) -> PublicationPassage:
        """Select a single full passage. Never join fragments to satisfy an excerpt."""
        normalized = " ".join(excerpt.split())
        matches = [part for part in self.passages if normalized and part.contains(normalized)]
        if len(matches) != 1:
            msg = "primary excerpt is absent from retained evidence or identifies multiple listings"
            raise ValueError(msg)
        listing = matches[0]
        if listing.links and listing.links != listing.printed:
            msg = "primary DOI link destination differs from the visible listing"
            raise ValueError(msg)
        return listing

    def corroborate(self, identity: PublicationIdentity, expected: str, online: str | None, selected: PublicationPassage | None) -> None:
        """Check the whole publication without borrowing identity from a related listing."""
        if self.head:
            self.head.corroborate(identity, expected, online)
            online = self.head.online
        elif selected is None:
            msg = "publisher metadata requires one complete citation"
            raise ValueError(msg)
        for part in self.passages:
            if part is not selected and not part.concerns_publication(identity, expected, has_head=self.head is not None):
                continue
            fields_agree = all(identity.matches_assertion(label, value) for label, value in part.assertions)
            if not fields_agree or ((part is not selected or self.head is not None) and not part.agrees(identity, expected, online)):
                msg = "primary evidence conflicts with the visible publication listing"
                raise ValueError(msg)
