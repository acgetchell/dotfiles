"""Reconcile one quoted publication against independently retained publisher evidence."""

import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING, assert_never
from xml.etree import ElementTree as ET

from review_graph_citations import AuditStatus, YearDisagreement, bibliography as bib
from review_graph_results import parse_json_value

if TYPE_CHECKING:
    from review_graph_citations import ResolvedDoi


class PublicationError(ValueError):
    """A fixed diagnostic safe for delivery reports."""


class RecordKind(StrEnum):
    """Different publisher evidence has different completeness requirements."""

    HEAD = "publisher-metadata"
    BOOK = "publisher-book"
    CHAPTER = "publisher-chapter"
    PAGE = "article-page"
    XML = "article-xml"


@dataclass(frozen=True, slots=True)
class PrintRecord:
    """The exact DOI, ordered names and dates shared by source, registration and reviewer."""

    doi: bib.Doi
    identity: bib.PublicationIdentity
    online: str | None
    venue: str

    def __post_init__(self) -> None:
        """A structured record always carries its printed venue or imprint."""
        if not isinstance(self.venue, str) or not self.venue.strip():
            msg = "Structured publisher evidence requires a venue."
            raise PublicationError(msg)

    @classmethod
    def parse(cls, row: ResolvedDoi, title: str, authors: tuple[str, ...], year: str, venue: str) -> PrintRecord:
        """Establish local identity before any attempt to supplement the deposit."""
        metadata = row.metadata
        doi = row.entry.doi
        if not row.complete_lookup or metadata.reported_doi is None or row.entry.label_conflicts or metadata.contradicts_doi(doi):
            msg = "A complete resolver identity and matching DOI are required."
            raise PublicationError(msg)
        identity = bib.PublicationIdentity(
            title=title,
            authors=metadata.author_families,
            given_names=metadata.given_names,
            display_names=metadata.display_names,
            year=year,
            editions=metadata.editions,
            container=metadata.container,
        )
        if authors != identity.authors and not identity.primary_byline_matches(authors):
            msg = "Reviewer byline differs from the registration."
            raise PublicationError(msg)
        return cls(doi, identity, dict(metadata.publication_dates).get("published-online"), venue)

    def check_head(self, page: bib.PublisherListing) -> None:
        """Never supply missing head identity from the article body."""
        if (
            bib.Doi.parse(page.single("citation_doi")).identity != self.doi.identity
            or bib.title_identity(page.single("citation_title")) != bib.title_identity(self.identity.title)
            or not self.identity.primary_byline_matches(tuple(page.values.get("citation_author", ())))
            or page.year("citation_publication_date") != self.identity.year
            or ("citation_online_date" in page.values and page.year("citation_online_date") != (self.online or self.identity.year))
        ):
            msg = "Publisher metadata disagrees with the retained work."
            raise PublicationError(msg)

    def check_visible(self, part: bib.PublicationPassage) -> None:
        """A competing bibliographic assertion cannot override the selected record."""
        if part.scope == "h1" and bib.title_identity(part.text) != bib.title_identity(self.identity.title):
            msg = "The visible title differs."
            raise PublicationError(msg)
        if any(not self.identity.matches_assertion(label, value) for label, value in part.assertions) or (
            re.match(r"(?:Title|Authors?|Edition|Publisher|Imprint|Print date|Publication date|Published|DOI|ISBN)\s*:", part.text, re.IGNORECASE)
            and not part.agrees(self.identity, self.doi.identity, self.online)
        ):
            msg = "A visible publisher field conflicts with the citation."
            raise PublicationError(msg)


class CatalogIsbn(StrEnum):
    """Only the selected book and its formats can corroborate its identifier."""

    BOOK = "isbn"
    PRINT = "print isbn"
    PRINT_SHORT = "pisbn"
    HARDCOVER = "hardcover isbn"
    HARDBACK = "hardback isbn"
    SOFTCOVER = "softcover isbn"
    PAPERBACK = "paperback isbn"
    ELECTRONIC = "electronic isbn"
    ELECTRONIC_SHORT = "eisbn"
    E_BOOK = "e-book isbn"
    EBOOK = "ebook isbn"
    DIGITAL = "digital isbn"
    ONLINE = "online isbn"


@dataclass(frozen=True, slots=True)
class PrintBook:
    """A book with one imprint and at most one claimed edition."""

    imprint: bib.BookImprint
    edition: str | None

    def check_metadata(self, record: PrintRecord, page: bib.PublisherListing) -> None:
        """A complete citation head and the matching visible book details may corroborate each other."""
        record.check_head(page)
        if page.articles > 1 or page.single("citation_publisher") != self.imprint.publisher:
            msg = "One publisher and a single book listing are required."
            raise PublicationError(msg)
        if record.online is not None and page.year("citation_online_date") != record.online:
            msg = "The publisher online date differs."
            raise PublicationError(msg)
        isbns = {code.replace("-", "").upper() for code in page.values.get("citation_isbn", ())}
        if self.imprint.isbn is not None and self.imprint.isbn not in isbns:
            msg = "The publisher does not corroborate the claimed ISBN."
            raise PublicationError(msg)
        if self.imprint.series is not None or (self.imprint.city is not None and not self.imprint.publisher.startswith(self.imprint.city + " ")):
            msg = "A series or distinct publication location requires a complete book listing."
            raise PublicationError(msg)
        self._visible_imprint(record, page)

    def _visible_imprint(self, record: PrintRecord, page: bib.PublisherListing) -> None:
        editions = {bib.edition_number(value) for value in page.values.get("citation_edition", ())}
        visible = []
        for part in page.listings():
            text = part.text
            if re.fullmatch(r"[\w]+ (?:edition|ed\.)", text, re.IGNORECASE):
                editions.add(bib.edition_number(text))
            elif text.startswith("Publisher:"):
                visible.append(part)
            else:
                record.check_visible(part)
        if (editions and editions != {self.edition}) or (not editions and self.edition is not None and not record.identity.editions):
            msg = "The visible edition differs from the book edition."
            raise PublicationError(msg)
        if len(visible) != 1:
            msg = "One visible imprint with publication dates and DOI is required."
            raise PublicationError(msg)
        self._visible_dates(record, visible[0])

    def _visible_dates(self, record: PrintRecord, listing: bib.PublicationPassage) -> None:
        dates = re.fullmatch(r"Publisher: (.+?) Publication date: (.+?) ISBN: ([\dXx -]+) DOI: (\S+)(?: Dimensions:.*)?", listing.text)
        if not dates or dates[1] != self.imprint.publisher or listing.printed != {record.doi.identity} or listing.links - listing.printed:
            msg = "The visible imprint or DOI differs from the book record."
            raise PublicationError(msg)
        if not _imprint_dates_match(dates[2], printed=self.imprint.year, online=record.online):
            msg = "The visible dates disagree with the print and online years."
            raise PublicationError(msg)
        if self.imprint.isbn is not None and self.imprint.isbn not in dates[3].replace("-", "").upper().split():
            msg = "The visible ISBN differs."
            raise PublicationError(msg)

    def check_front_matter(self, record: PrintRecord, content: str) -> None:
        """Require adjacent title and copyright pages of the same edition."""
        pages = content.strip().split("\f")
        if len(pages) != 2 or not all(pages):
            msg = "Retain exactly the title page and the adjacent copyright page."
            raise PublicationError(msg)
        front, copyright_page = pages
        if self.edition is not None:
            front, count = re.subn(r"(?im)^[\w]+ edition\s*$", lambda m: "" if bib.edition_number(m[0]) == self.edition else m[0], front)
            if count != 1:
                msg = "The title page must state exactly one matching edition."
                raise PublicationError(msg)
        front = re.sub(r"(?i)\s+(?:With \d+ illustrations\s+)?(?:Springer|123)\s*$", "", front)
        if not _title_page_matches(front, record.identity):
            msg = "Title page must match the full title and ordered author list."
            raise PublicationError(msg)
        identifiers = [doi.identity for _, doi in bib.displayed_dois(content, trim=True)]
        if identifiers != [record.doi.identity] or not re.search(r"(?im)^DOI:?\s+10\.", copyright_page):
            msg = "The copyright page must identify only the exact book DOI."
            raise PublicationError(msg)
        self._check_imprint(copyright_page)

    def _check_imprint(self, text: str) -> None:
        # Edition headings identify this printing. A reprint notice may name an earlier edition in prose.
        headings = re.finditer(r"(?im)^[ \t]*(?:edition(?: number)?[ \t]*:[ \t]*(\w+)|(\w+)[ \t]+(?:edition|edn|ed)\b)", text)
        if any(bib.edition_number(claim[1] or claim[2]) != self.edition for claim in headings):
            msg = "The copyright page lists a conflicting edition."
            raise PublicationError(msg)
        years = re.findall(r"(?m)^©\s+(\d{4})\b", text)
        imprint = self.imprint
        if years != [imprint.year] or (imprint.series is not None and f"({imprint.series.casefold()})" not in text.casefold()):
            msg = "The copyright year or series is missing or disputed."
            raise PublicationError(msg)
        publisher = re.escape(imprint.publisher)
        city = re.escape(imprint.city or "")
        pattern = rf"^(?:© [\d, ]+|Originally published by ){publisher}\b[^\n]*\b{city}\b"
        if not re.search(pattern, text, re.MULTILINE):
            msg = "The printed publisher or publication location differs."
            raise PublicationError(msg)
        if imprint.isbn is not None and imprint.isbn not in text.replace("-", "").split():
            msg = "The copyright page does not identify the cited ISBN."
            raise PublicationError(msg)
        if any(year != imprint.year for year in re.findall(r"(?im)^(?:Originally published|Published|Publication year)[^\n]*?\b(\d{4})\b", text)):
            msg = "Competing print date on the copyright page."
            raise PublicationError(msg)

    def check_catalog(self, record: PrintRecord, page: bib.PublisherListing) -> None:
        """Read the contiguous labelled fields of one bibliographic information list."""
        parts = list(page.listings())
        starts = [index for index, part in enumerate(parts) if part.text == "Bibliographic information"]
        if len(starts) != 1 or sum(part.text.startswith("Book title:") for part in parts) != 1:
            msg = "One book catalog listing is required."
            raise PublicationError(msg)
        fields: dict[str, str] = {}
        items = parts[starts[0] + 1 :]
        for part in items:
            if part.scope != "li" or part.list_group != items[0].list_group:
                break
            label, sep, value = part.text.partition(": ")
            if label in fields:
                msg = "Duplicate catalog edition field." if label.casefold() in {"edition", "edition number"} else "Duplicate catalog field."
                raise PublicationError(msg)
            if not sep or part.links - {record.doi.identity}:
                msg = "Competing catalog fields or identifiers."
                raise PublicationError(msg)
            if label.casefold() in {"publication date", "print date", "publication year", "published"} and not _imprint_dates_match(
                value, printed=self.imprint.year, online=None
            ):
                msg = "The catalog lists a conflicting publication date."
                raise PublicationError(msg)
            fields[label] = value
        title = fields.get("Book title", "") + (": " + fields["Book subtitle"] if "Book subtitle" in fields else "")
        if bib.title_identity(title) != bib.title_identity(record.identity.title):
            msg = "The catalog book title differs."
            raise PublicationError(msg)
        if not record.identity.primary_byline_matches(fields.get("Authors", "")):
            msg = "The catalog authors differ."
            raise PublicationError(msg)
        if not fields.get("DOI", "") or bib.Doi.parse(fields["DOI"]).identity != record.doi.identity:
            msg = "The catalog DOI differs."
            raise PublicationError(msg)
        self._catalog_edition(fields, parts)
        self._catalog_imprint(fields, parts)

    def _catalog_edition(self, fields: dict[str, str], parts: list[bib.PublicationPassage]) -> None:
        """An unclaimed edition permits omission or a corroborating first edition only."""
        labels = {"edition", "edition number"}
        claims = [value for key, value in fields.items() if key.casefold() in labels]
        if sum(part.text.partition(":")[0].casefold() in labels for part in parts) != len(claims):
            msg = "The catalog lists an edition outside the book record."
            raise PublicationError(msg)
        editions = {bib.edition_number(value) for value in claims}
        if self.edition is not None and not editions:
            msg = "The catalog is missing the cited edition."
            raise PublicationError(msg)
        if editions and editions != {self.edition or "1"}:
            msg = "The catalog edition conflicts with the cited book."
            raise PublicationError(msg)

    def _catalog_imprint(self, fields: dict[str, str], parts: list[bib.PublicationPassage]) -> None:
        imprint = self.imprint
        brand = imprint.publisher.removesuffix("-Verlag")
        copyright_line = fields.get("Copyright information", "")
        isbns = {value.partition(" ")[0].replace("-", "").upper() for key, value in fields.items() if key.casefold() in CatalogIsbn}
        if not fields.get("Publisher", "").startswith(brand + " ") or not copyright_line.startswith(imprint.publisher + " "):
            msg = "The catalog publisher differs."
            raise PublicationError(msg)
        if not copyright_line.endswith(" " + imprint.year):
            msg = "The catalog print year differs."
            raise PublicationError(msg)
        if imprint.city is not None and imprint.city not in copyright_line.removeprefix(imprint.publisher):
            msg = "The catalog publication city differs."
            raise PublicationError(msg)
        if imprint.isbn is not None and imprint.isbn not in isbns:
            msg = "The catalog ISBN differs."
            raise PublicationError(msg)
        if imprint.series is not None:
            series, _, volume = imprint.series.partition(", vol. ")
            if fields.get("Series title") != series:
                msg = "The catalog series title differs."
                raise PublicationError(msg)
            if volume and not any(
                re.fullmatch(rf"Part of the book series: {re.escape(series)} \([^()]+, volume {re.escape(volume)}\)", part.text) for part in parts
            ):
                msg = "The catalog does not corroborate the series volume."
                raise PublicationError(msg)


def _title_page_matches(front: str, identity: bib.PublicationIdentity) -> bool:
    """Require the complete title and ordered byline, in either order."""
    title = bib.title_identity(identity.title)
    if identity.given_names:
        if len(identity.given_names) != len(identity.authors):
            return False
        names = [f"{given} {family}" for family, given in zip(identity.authors, identity.given_names, strict=True)]
        words = bib.title_identity(front)
        for separator in (" ", " · "):
            byline = bib.title_identity(separator.join(names))
            if words in {f"{byline} {title}", f"{title} {byline}"}:
                return True
        return False
    front = front.strip()
    for gap in re.finditer(r"\s+", front):
        left, right = front[: gap.start()], front[gap.end() :]
        if (bib.title_identity(left) == title and identity.primary_byline_matches(right)) or (
            bib.title_identity(right) == title and identity.primary_byline_matches(left)
        ):
            return True
    return False


def _imprint_dates_match(text: str, *, printed: str, online: str | None) -> bool:
    """Respect explicit format labels before falling back to online-first unlabeled dates."""
    try:
        text = re.sub(r"\b[12]\d{3}(?:[/-]\d{1,2}){1,2}\b", lambda match: bib.publisher_year(match[0]), text)
    except ValueError:
        return False
    if re.search(rf"\b[12]\d{{3}}\b{bib.DATE_INTERVAL}", text, re.IGNORECASE):
        return False
    tokens = re.findall(r"\b(?:[12]\d{3}|online|print)\b", re.sub(r"\bprinted\b", "print", text.casefold()))
    if "print" not in tokens and "online" not in tokens:
        return tokens == ([online, printed] if online is not None and online != printed else [printed])
    if online is None or online == printed:
        return tokens in (["print", printed], [printed, "print"])
    return tokens in (
        ["print", printed, "online", online],
        ["online", online, "print", printed],
        [printed, "print", online, "online"],
        [online, "online", printed, "print"],
    )


def check_chapter(record: PrintRecord, chapter: bib.Chapter, page: bib.PublisherListing) -> None:
    """The series, volume, editors and conference must belong to the selected chapter."""
    record.check_head(page)
    if (
        chapter.series != record.identity.container
        or page.single("citation_inbook_title") != chapter.proceedings
        or (page.single("citation_firstpage"), page.single("citation_lastpage")) != chapter.pages
        or chapter.publisher != page.single("citation_publisher").split(",")[0]
    ):
        msg = "The publisher must identify this proceedings volume and page range."
        raise PublicationError(msg)
    conference = f"{page.single('citation_conference_abbrev')} {chapter.year}"
    if chapter.conference is not None and chapter.conference != conference:
        msg = "The conference differs from the publisher listing."
        raise PublicationError(msg)
    parts = list(page.listings())
    listings = [following for heading, following in pairwise(parts) if heading.text == "Cite this paper"]
    if len(listings) != 1 or listings[0].printed != {record.doi.identity} or listings[0].links - listings[0].printed:
        msg = "A single publisher citation with the chapter DOI is required."
        raise PublicationError(msg)
    _chapter_listing(record, chapter, conference, listings[0].text, page.single("citation_publisher"))
    online = set()
    for part in parts:
        if part.text.startswith(("First Online:", "Published:")):
            dates = re.findall(r"\b[12]\d{3}\b", part.text)
            if len(dates) != 1:
                msg = "Ambiguous online publication date."
                raise PublicationError(msg)
            online.add(dates[0])
        else:
            record.check_visible(part)
    if online != ({record.online} if record.online is not None else set()):
        msg = "Publisher online date and registration must agree."
        raise PublicationError(msg)


def _chapter_listing(record: PrintRecord, chapter: bib.Chapter, conference: str, text: str, publisher: str) -> None:
    authors, _, rest = text.partition(f" ({chapter.year}). ")
    title, _, details = rest.partition(". In: ")
    if bib.title_identity(title) != bib.title_identity(record.identity.title) or not record.identity.primary_byline_matches(authors):
        msg = "Publisher chapter title or ordered authors differ."
        raise PublicationError(msg)
    editor = r"[\w'-]+, (?:[A-Z]\.)+"
    volume = re.sub(rf"^{editor}(?:, {editor})* \(eds?\) ", "", details)
    expected = f"{chapter.proceedings}. {conference}. {chapter.series}, vol {chapter.volume}. {publisher}. "
    if not volume.startswith(expected) or bib.Doi.parse(volume[len(expected) :]).identity != record.doi.identity:
        msg = "The complete proceedings citation must agree, including the series and volume."
        raise PublicationError(msg)


def registered_issue(record: PrintRecord, registration: str, deposited: str) -> bib.JournalIssue:
    """Parse the print coordinates only from a matching independent Crossref entry."""
    raw = parse_json_value(registration.encode())
    if not isinstance(raw, dict) or not isinstance(data := raw.get("message"), dict):
        msg = "Retain the full Crossref work registration."
        raise PublicationError(msg)
    authors = data.get("author")
    if not isinstance(authors, list) or not all(isinstance(person, dict) for person in authors):
        msg = "Missing registration byline."
        raise PublicationError(msg)
    names = tuple((person.get("family"), person.get("given")) for person in authors)
    years = {bib.csl_year(data[key]) for key in ("issued", "published", "published-print", "published-online") if key in data}
    identity = record.identity
    journal = identity.container
    if (
        data.get("type") != "journal-article"
        or data.get("title") != [deposited]
        or not isinstance(doi := data.get("DOI"), str)
        or bib.Doi.parse(doi).identity != record.doi.identity
        or len(identity.authors) != len(identity.given_names)
        or names != tuple(zip(identity.authors, identity.given_names, strict=True))
        or journal is None
        or data.get("container-title") != [journal]
        or years != {(identity.year, True)}
    ):
        msg = "Registration must match DOI, title, ordered authors, journal and year."
        raise PublicationError(msg)
    match data:
        case {"volume": str(volume), "issue": str(issue), "page": str(pages)} if volume.isdecimal() and issue.isdecimal():
            if span := re.fullmatch(r"(\d+)-(\d+)", pages):
                return bib.JournalIssue(journal, volume, issue, identity.year, (span[1], span[2]))
        case _:
            pass
    msg = "Registration needs the journal volume, issue and page range."
    raise PublicationError(msg)


def _check_page(record: PrintRecord, article: bib.JournalIssue, content: str) -> None:
    """Use only a single printed first page, with a complete masthead and journal footer."""
    lines = [line.strip() for line in content.strip().splitlines() if line.strip()]
    if not lines or "\f" in content.strip() or bib.DISPLAYED_DOI.search(content):
        msg = "One original first page without a DOI is required."
        raise PublicationError(msg)
    title = bib.title_identity(record.identity.title)
    boundary = next((i for i in range(1, min(len(lines), 10)) if bib.title_identity(" ".join(lines[:i])) == title), None)
    if boundary is None or not record.identity.primary_byline_matches(lines[boundary]):
        msg = "The original title and complete byline must appear together."
        raise PublicationError(msg)
    pages = r"[\u2013-]".join(article.pages)
    footer = rf"{re.escape(article.journal)}, Vol\. {article.volume}, No\. {article.issue}, (?:[A-Za-z]+ )?{article.year}, Pages {pages}\."
    if not re.fullmatch(footer, lines[-1]) or sum(", Vol. " in line for line in lines) != 1:
        msg = "The original page needs one matching journal, volume, issue, date and page range."
        raise PublicationError(msg)


_ARTICLE_FIELDS = frozenset(
    {
        "identifier",
        "doi",
        "title",
        "publicationName",
        "coverDate",
        "coverDisplayDate",
        "volume",
        "issueIdentifier",
        "startingPage",
        "endingPage",
        "pageRange",
        "url",
        "eid",
        "pii",
        "aggregationType",
        "issn",
        "link",
        "openaccess",
        "openaccessArticle",
        "openaccessType",
        "openArchiveArticle",
        "openaccessSponsorName",
        "openaccessSponsorType",
        "openaccessUserLicense",
    }
)


def parse_article_xml(content: str, article: bib.JournalIssue) -> ArticleXml:
    """Parse one article core without borrowing any fields from adjacent records."""
    if "<!" in content:
        msg = "Expected plain publisher XML without declarations or entities."
        raise PublicationError(msg)
    try:
        root = ET.fromstring(content)  # noqa: S314 - DTDs and entity declarations are excluded above.
    except ET.ParseError as error:
        msg = "Invalid publisher XML."
        raise PublicationError(msg) from error
    if len(root) != 1 or root[0].tag.split("}")[-1] != "coredata":
        msg = "A single article core is required."
        raise PublicationError(msg)
    fields: dict[str, str] = {}
    for node in root[0]:
        key = node.tag.split("}")[-1]
        if len(node) or (key in fields and key != "link") or key not in _ARTICLE_FIELDS:
            msg = "Partial XML requires one authorless article with unambiguous fields."
            raise PublicationError(msg)
        fields[key] = (node.text or "").strip()
    try:
        doi = bib.Doi.parse(fields.get("doi", ""))
    except ValueError as error:
        msg = "Invalid article XML DOI."
        raise PublicationError(msg) from error
    try:
        cover_date = date.fromisoformat(fields.get("coverDate", ""))
    except ValueError as error:
        msg = "Invalid article XML cover date."
        raise PublicationError(msg) from error
    pages = "-".join(article.pages)
    if (
        fields.get("identifier", "doi:" + doi.name) != "doi:" + doi.name
        or fields.get("publicationName") != article.journal
        or str(cover_date.year) != article.year
        or re.findall(r"\b[12]\d{3}\b", fields.get("coverDisplayDate", article.year)) != [article.year]
        or fields.get("volume", article.volume) != article.volume
        or fields.get("issueIdentifier", article.issue) != article.issue
        or fields.get("startingPage", article.pages[0]) != article.pages[0]
        or fields.get("endingPage", article.pages[1]) != article.pages[1]
        or fields.get("pageRange", pages) != pages
    ):
        msg = "Article XML must agree with the registration's journal, date, volume, issue and pages."
        raise PublicationError(msg)
    return ArticleXml(doi, fields.get("title", ""), article)


@dataclass(frozen=True, slots=True)
class OriginalPage:
    """A DOI-less first page linked to an independent registration."""

    text: str
    registration: bib.JournalIssue

    def corroborate(self, record: PrintRecord) -> None:
        """Connect the original article to the registration through its byline and journal footer."""
        _check_page(record, self.registration, self.text)


@dataclass(frozen=True, slots=True)
class ArticleXml:
    """An authorless article linked to an independent registration."""

    doi: bib.Doi
    title: str
    registration: bib.JournalIssue

    def corroborate(self, record: PrintRecord) -> None:
        """The article must identify the exact DOI and corrected title."""
        if self.doi.identity != record.doi.identity or bib.title_identity(self.title) != bib.title_identity(record.identity.title):
            msg = "Article XML must identify the exact DOI and corrected title."
            raise PublicationError(msg)


@dataclass(frozen=True, slots=True)
class FrontMatter:
    """Two adjacent pages of one book, retained in reading order."""

    text: str


type PublisherSource = OriginalPage | ArticleXml | FrontMatter | bib.PublisherListing


def book_claim(row: ResolvedDoi, citation: bib.ParsedCitation, imprint: bib.BookImprint) -> PrintBook:
    """An absent deposit may be supplemented. A contradiction must remain unresolved."""
    editions = set(citation.edition_claims)
    deposit = row.metadata.book
    if (
        len(editions) > 1
        or any(kind != "edition" or not value.isdecimal() for kind, value in editions)
        or (row.metadata.editions and editions != set(row.metadata.editions))
        or (deposit and deposit.isbns and imprint.isbn is not None and imprint.isbn not in deposit.isbns)
        or (deposit and deposit.publisher != imprint.publisher and not deposit.publisher.startswith(imprint.publisher.removesuffix("-Verlag") + " "))
    ):
        msg = "Conflicting book edition, imprint or ISBN."
        raise PublicationError(msg)
    return PrintBook(imprint, next((value for _, value in editions), None))


class Dispute(StrEnum):
    """The four correctable disagreements supported by publisher records."""

    YEAR = "year"
    VENUE = "venue"
    EDITION = "edition"
    TITLE = "title"

    def check(self, row: ResolvedDoi, record: PrintRecord, *, decision: str, value: str | None, resolver: str | None) -> None:
        """Only the disputed field and any accompanying imprint may be reconciled."""
        metadata = row.metadata
        fields = set(row.mismatched_fields)
        year = record.identity.year
        label = "publication-year" if self is Dispute.YEAR else self.value
        if metadata.year is None or decision != "retain-local-" + label:
            msg = "Publisher year or disposition differs from the reported disagreement."
            raise PublicationError(msg)
        if self is Dispute.YEAR:
            dispute = row.year_disagreement
            if fields == {"year", "venue"}:
                dispute = YearDisagreement(local=year, preferred=metadata.year, dates=metadata.publication_dates)
            if dispute is not None and value is not None and dispute.explains(field=resolver or "resolved_year", value=value, printed=year):
                return
        elif resolver is None and {y for _, y in metadata.publication_dates} == {year}:
            if self is Dispute.VENUE and fields == {"venue"} and value == metadata.container:
                return
            if self is Dispute.EDITION and value is None and fields in ({"edition", "venue"}, {"edition"}) and not metadata.editions:
                return
            if self is Dispute.TITLE and value == metadata.full_title and not fields and row.status is AuditStatus.INSUFFICIENT_CONTEXT:
                return
        msg = "The submitted disposition does not explain all disputed fields."
        raise PublicationError(msg)


def check_publication(row: ResolvedDoi, record: PrintRecord, kind: RecordKind, source: PublisherSource) -> None:
    """Match a typed local publication with the corresponding source evidence."""
    identity = record.identity
    citation = bib.parse_citation(row.entry.bibliographic_claims, title_hint=identity.title)
    if (
        not citation
        or not citation.quoted
        or bib.title_identity(citation.title) != bib.title_identity(identity.title)
        or not identity.primary_byline_matches(citation.byline)
        or citation.author_date not in (None, identity.year)
    ):
        msg = "The complete quoted title and ordered local byline must agree."
        raise PublicationError(msg)
    publication = citation.publication(record.doi)
    if not publication or publication.year != identity.year:
        msg = "Missing or ambiguous publication details."
        raise PublicationError(msg)
    match publication:
        case bib.BookImprint():
            if kind not in (RecordKind.HEAD, RecordKind.BOOK) or record.venue != publication.publisher or row.metadata.container is not None:
                msg = "The book imprint must agree with the printed publisher."
                raise PublicationError(msg)
            _check_book(book_claim(row, citation, publication), row, record, source)
        case bib.Chapter():
            if (
                kind is not RecordKind.CHAPTER
                or not isinstance(source, bib.PublisherListing)
                or record.venue != publication.proceedings
                or citation.edition_claims
                or identity.editions
            ):
                msg = "A chapter needs the matching named proceedings."
                raise PublicationError(msg)
            check_chapter(record, publication, source)
        case bib.JournalIssue():
            if record.venue != publication.journal or not isinstance(source, (OriginalPage, ArticleXml)) or citation.edition_claims or identity.editions:
                msg = "The article needs an independent registration and complete journal details."
                raise PublicationError(msg)
            if source.registration != publication:
                msg = "Registration and citation must agree on journal, year, volume, issue and pages."
                raise PublicationError(msg)
            source.corroborate(record)
        case _:
            assert_never(publication)


def _check_book(book: PrintBook, row: ResolvedDoi, record: PrintRecord, source: PublisherSource) -> None:
    metadata = row.metadata
    if bib.title_identity(record.identity.title) != bib.title_identity(metadata.full_title):
        main, separator, subtitle = record.identity.title.partition(":")
        if metadata.subtitle or not separator or not bib.title_identity(subtitle) or bib.title_identity(main) != bib.title_identity(metadata.title):
            msg = "Only a complete omitted subtitle may supplement the registered book title."
            raise PublicationError(msg)
    if isinstance(source, FrontMatter):
        book.check_front_matter(record, source.text)
    elif isinstance(source, bib.PublisherListing):
        if source.values:
            book.check_metadata(record, source)
        else:
            book.check_catalog(record, source)
    else:
        msg = "Expected a complete publisher book record."
        raise PublicationError(msg)
