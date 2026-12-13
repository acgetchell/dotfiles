"""Shared citation identities, Markdown context, and explicit publication-year claims."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from html.entities import html5
from string import ascii_lowercase, ascii_uppercase, punctuation
from typing import TYPE_CHECKING, cast, override
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

_BOUNDARY = re.compile(
    r"^\s*$|^ {0,3}(?:#{1,6}(?:[ \t]|$)"  # Blank lines and ATX headings.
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


def _load_cff(content: bytes) -> object:
    """Read safe YAML, rejecting duplicate fields before merge keys are expanded."""
    try:
        import yaml  # noqa: PLC0415
    except ImportError as exc:
        msg = "--citation-cff requires PyYAML in the reviewed project's Python environment"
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
        msg = f"invalid CITATION.cff YAML: {exc}"
        raise ValueError(msg) from exc


@dataclass(frozen=True, slots=True)
class SoftwareCitation:
    """Complete canonical software identity and the exact CFF bytes used."""

    path: str
    content: bytes
    digest: str = field(init=False)
    doi: Doi = field(init=False)
    title: str = field(init=False)
    authors: tuple[str, ...] = field(init=False)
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
        released = raw.get("date-released")
        if isinstance(released, str):
            released = date.fromisoformat(released)
        if type(released) is not date:
            msg = "CITATION.cff requires a date-released calendar date"
            raise ValueError(msg)
        authors = raw.get("authors")
        if not isinstance(authors, list) or not authors:
            msg = "CITATION.cff requires authors"
            raise ValueError(msg)
        names = tuple(author.get("family-names") or author.get("name") if isinstance(author, dict) else None for author in authors)
        if any(not isinstance(name, str) or not identity_text(name) for name in names):
            msg = "CITATION.cff authors require family-names or entity names"
            raise ValueError(msg)
        object.__setattr__(self, "digest", "sha256:" + sha256(self.content).hexdigest())
        object.__setattr__(self, "doi", root_doi)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "authors", tuple(names))
        object.__setattr__(self, "year", str(released.year))

    def matches_authors(self, resolved: Iterable[str]) -> bool:
        """Compare normalized author names in any order, counting each contributor."""
        return Counter(map(identity_text, self.authors)) == Counter(map(identity_text, resolved))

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


def displayed_dois(text: str) -> Iterator[tuple[re.Match[str], Doi]]:
    """Yield printed DOI names, omitting resolver URLs that point to ordinary pages."""
    for match in DISPLAYED_DOI.finditer(text):
        try:
            doi = Doi.parse(match.group())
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


def _label_source_lines(parts: Sequence[str], first_lines: Sequence[int]) -> Iterator[int]:
    """Map each rendered character to its physical line after emphasis pairing is complete."""
    for part, line in zip(parts, first_lines, strict=True):
        for char in part:
            yield line
            line += int(char == "\n")


def _inline_parts(text: str, literals: Mapping[int, tuple[int, str]], *, keep_autolink_delimiters: bool) -> tuple[list[str], list[int]]:
    """Render original source tokens, consuming each pre-rendered span as a single literal."""
    parts = []
    first_lines = []
    openers: list[_EmphasisOpener] = []
    cursor = source_line = 0
    while cursor < len(text):
        start = cursor
        first_line = source_line
        if (literal := literals.get(cursor)) is not None:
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


def _link_matches(text: str, definitions: dict[str, str]) -> list[_LinkMatch]:
    """Parse inline structure in source order, skipping consumed code and targets."""
    matches = []
    stack: list[_OpenBracket] = []
    cursor = 0
    while cursor < len(text):
        char = text[cursor]
        if (end := _literal_inline_end(text, cursor)) is not None:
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
        cursor += 1
    return matches


def _mask_definition_lines(lines: Sequence[str], parsed: tuple[ReferenceDefinition, ...]) -> str:
    """Hide definitions from link discovery while retaining every source offset."""
    definition_lines = {index for definition in parsed for index in range(definition.start, definition.end)}
    return "\n".join(" " * len(line) if index in definition_lines else line for index, line in enumerate(lines))


def inline_links(text: str, parsed: tuple[ReferenceDefinition, ...] = ()) -> tuple[InlineLink, ...]:
    """Resolve inline destinations and reference uses with their physical source lines."""
    if parsed:
        text = _mask_definition_lines(text.split("\n"), parsed)
    links = []
    definitions = _definition_destinations(parsed)
    matches = _link_matches(text, definitions)
    images = [match for match in matches if match.image]
    for match in matches:
        visible_label = not match.image and not any(image.start < match.start < image.end for image in images)
        if match.label is not None:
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
            InlineLink(
                destination,
                match.text,
                match.start,
                match.end,
                text.count("\n", 0, start),
                text.count("\n", 0, match.start + int(match.image) + 1),
                visible_label,
            )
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


def collect_claims(lines: Sequence[str], doi_idx: int, parsed: tuple[ReferenceDefinition, ...], *, masked_entry: str | None = None) -> str:
    """Derive citation claims separately from raw source and hidden identifiers."""
    for definition in parsed:
        if definition.start <= doi_idx < definition.end:
            # Link titles decode punctuation escapes and character references but keep inline markup literal.
            return _MARKDOWN_ESCAPE.sub(_decode_escape, definition.title)
    text = masked_entry if masked_entry is not None else mask_images(collect_entry(lines, doi_idx, parsed), parsed, include_links=True)
    links = [link for link in _link_matches(text, _definition_destinations(parsed)) if not link.image]
    # Keep bare DOI URLs literal. Render each label in isolation so its edges cannot form markup with neighboring prose.
    outside_links = _mask_ranges(text, ((link.start, link.end) for link in links))
    literals = {start: (start + len(url), url) for start, url in raw_doi_urls(outside_links)}
    for link in links:
        literals[link.start] = (link.end, visible_label(link.text, keep_autolink_delimiters=True).text)
    parts, _ = _inline_parts(text, literals, keep_autolink_delimiters=True)
    return "".join(parts).replace("\n", " ")


def publication_years(entry: str, doi: str, *, exclude_title: str | None = None) -> tuple[str, ...]:
    """Extract observed candidates, or publication evidence outside a resolved title."""
    text = re.sub(re.escape(doi), "", entry, flags=re.IGNORECASE)
    text = re.sub(r"https?://[^\s<>]+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\b" + _DOI_PREFIX + r"\S+", "", text, flags=re.IGNORECASE)
    if exclude_title is not None:
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", exclude_title))
        if words:
            title = r"(?<!\w)" + r"[\W_]+".join(map(re.escape, words)) + r"(?!\w)"
            text = re.sub(title, " ", unicodedata.normalize("NFC", text), count=1, flags=re.IGNORECASE)
    # Visible arXiv labels can show just YYMM.NNNN[N], optionally followed by a version.
    text = re.sub(r"\b[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}(?:v[0-9]+)?\b", " ", text, flags=re.IGNORECASE)
    # Only exclude ranges in a pagination slot. A date range in a title or annotation remains ambiguous.
    pagination = r"(\bpp?\.\s*|\bpages?\s+|\b\d+(?:\.\d+|\(\d+\))?\s*\(\d{4}\)\s*[:,]\s*|\b\d+(?:\(\d+\))?\s*:\s*)"
    text = re.sub(pagination + r"\d+\s*(?:--?|[\u2013\u2014])\s*\d+\b", r"\1", text, flags=re.IGNORECASE)
    year = r"\b[12][0-9]{3}\b"
    if exclude_title is not None:
        text = re.sub(year + r"\s*(?:--?|[\u2013\u2014])\s*" + year, "", text)
    return tuple(sorted(set(re.findall(year, text))))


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


def _label_conflicts(destination: Doi, label: str, text_line: int, parsed: tuple[ReferenceDefinition, ...]) -> list[str]:
    """Keep disagreements attached to their link, including repeated targets on one line."""
    conflicts = []
    visible = visible_label(mask_images(label, parsed))
    linked = destination.identity
    for match, claim in displayed_dois(visible.text):
        if claim.identity == linked:
            continue
        trimmed = trim_prose_doi(match.group())
        candidate = Doi.parse(trimmed)
        if candidate.name.partition("/")[2] and candidate.identity != linked:
            displayed = re.sub("^" + DOI_RESOLVER, "", trimmed, count=1)
            referring_line = text_line + visible.lines[match.start()] + 1
            conflicts.append(f"displayed DOI {displayed} on line {referring_line} differs from linked DOI {destination.value}")

    return conflicts


def _linked_dois(lines: list[str], parsed: tuple[ReferenceDefinition, ...]) -> tuple[dict[int, list[str]], list[str], dict[tuple[str, int], list[str]]]:
    """Index destinations and displayed claims before masking links from the raw URL scan."""
    text = "\n".join(lines)
    links = inline_links(text, parsed)
    inline_content, remainder = extract_inline_dois(text, parsed, links=links)

    conflicts: dict[tuple[str, int], list[str]] = {}

    for link in links:
        if link.visible_label and (match := DOI_URL.fullmatch(link.destination)):
            try:
                destination = Doi(match[1])
            except ValueError:
                continue
            key = (destination.identity, link.line)
            conflicts.setdefault(key, []).extend(_label_conflicts(destination, link.text, link.text_line, parsed))
    return inline_content, remainder.split("\n"), conflicts


def _structured_doi_matches(line: str) -> list[tuple[re.Match[str], str]]:
    """Pair source spans with displayed DOI labels or literal resolver autolinks."""
    labels = re.finditer(r"DOI:\s*\[((?:\\.|[^\\\]])+)\]", line, flags=re.IGNORECASE)
    autolinks = re.finditer(r"DOI:\s*<(" + DOI_RESOLVER + r"[^>]+)>", line, flags=re.IGNORECASE)
    return [(match, visible_label(match[1]).text) for match in labels] + [(match, match[1]) for match in autolinks]


def doi_candidates_from_line(line: str) -> list[str]:
    """Extract raw DOI candidates from one Markdown line."""
    inline, line = extract_inline_dois(line)
    structured = _structured_doi_matches(line)
    candidates = [*(raw for values in inline.values() for raw in values), *(doi for _, doi in structured)]
    for match, _ in sorted(structured, key=lambda item: item[0].start(), reverse=True):
        line = line[: match.start()] + " " * (match.end() - match.start()) + line[match.end() :]
    if "doi.org/" in line.casefold():
        candidates.extend(url for _, url in raw_doi_urls(line))
    return candidates


def _explicit_doi_label(text: str, start: int, label: str, parsed: tuple[ReferenceDefinition, ...], destination: str | None) -> tuple[int, str] | None:
    """Retain explicitly declared DOI names when they identify a separate work."""
    if not re.search(r"\bDOI:[ \t]*$", text[text.rfind("\n", 0, start) + 1 : start], re.IGNORECASE):
        return None
    visible = visible_label(mask_images(label, parsed))
    try:
        claim = Doi.parse(visible.text)
    except ValueError:
        return None
    if destination is not None and claim.identity == unquote(destination, errors="surrogateescape").translate(DOI_CASE):
        return None
    first = len(visible.text) - len(visible.text.lstrip())
    return visible.lines[first], visible.text


def extract_inline_dois(
    text: str, parsed: tuple[ReferenceDefinition, ...] = (), *, links: tuple[InlineLink, ...] | None = None
) -> tuple[dict[int, list[str]], str]:
    """Bind inline DOI occurrences to physical lines before masking consumed links."""
    destinations: dict[int, list[str]] = {}
    if links is None:
        links = inline_links(text, parsed)
    for link in links:
        match = DOI_URL.match(link.destination)
        if match:
            destinations.setdefault(link.line, []).append(match.group())
        if not link.visible_label:
            continue
        destination = match[1] if match else None
        if (explicit := _explicit_doi_label(text, link.start, link.text, parsed, destination)) is not None:
            offset, claim = explicit
            destinations.setdefault(link.text_line + offset, []).append(claim)
        elif not match:
            visible = visible_label(mask_images(link.text, parsed), keep_autolink_delimiters=True)
            for start, url in raw_doi_urls(visible.text):
                destinations.setdefault(link.text_line + visible.lines[start], []).append(url)
    return destinations, _mask_ranges(text, ((link.start, link.end) for link in links))


def raw_doi_urls(line: str) -> Iterator[tuple[int, str]]:
    """Yield starting offsets and DOI URLs, preserving delimited autolink paths."""
    cursor = 0
    for autolink in _DOI_AUTOLINK.finditer(line):
        for match in DOI_URL.finditer(line, cursor, autolink.start()):
            yield match.start(), trim_prose_doi(match.group())
        yield autolink.start() + 1, autolink.group()[1:-1]
        cursor = autolink.end()
    for match in DOI_URL.finditer(line, cursor):
        yield match.start(), trim_prose_doi(match.group())


def doi_occurrences(lines: list[str], parsed: tuple[ReferenceDefinition, ...]) -> Iterator[tuple[int, dict[Doi, tuple[str, ...]]]]:
    """Yield each source line's distinct linked identifiers with their displayed-label conflicts."""
    definition_content = _definition_dois(parsed)
    link_content, residual_lines, conflicts = _linked_dois(lines, parsed)

    for idx, residual in enumerate(residual_lines):
        candidates = definition_content[idx] if idx in definition_content else [*link_content.get(idx, []), *doi_candidates_from_line(residual)]
        line_dois: dict[str, Doi] = {}
        for raw in candidates:
            try:
                doi = Doi.parse(raw)
            except ValueError:
                continue
            line_dois.setdefault(doi.identity, doi)
        if line_dois:
            yield idx, {doi: tuple(conflicts.get((identity, idx), ())) for identity, doi in line_dois.items()}
