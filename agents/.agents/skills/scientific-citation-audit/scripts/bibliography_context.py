"""Shared Markdown citation context and explicit publication-year claims."""

import re
import unicodedata
from dataclasses import dataclass
from html.entities import html5
from string import ascii_lowercase, ascii_uppercase, punctuation
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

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
DOI_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)
DISPLAYED_DOI = re.compile(r"(?<![\w/])(?:" + DOI_RESOLVER + r"(?P<path>\S+)|(?P<bare>10\.[0-9]{4,9}/\S+))")


@dataclass(frozen=True, slots=True)
class Doi:
    """A resolver-path spelling of a DOI. Bare names enter through parse()."""

    value: str

    @property
    def name(self) -> str:
        """Return the literal DOI name, decoding the resolver path exactly once."""
        return unquote(self.value, errors="surrogateescape")

    @property
    def identity(self) -> str:
        """Compare DOI spellings across case and URL percent encoding."""
        return self.name.translate(DOI_CASE)

    @classmethod
    def parse(cls, raw: str, *, trim_punctuation: bool = False) -> Doi:
        """Parse a raw DOI-ish string into a non-empty DOI label."""
        value = raw.strip()
        resolver = re.match(DOI_RESOLVER, value, flags=re.ASCII | re.IGNORECASE)
        value = value[resolver.end() :].partition("#")[0].partition("?")[0] if resolver else value.replace("%", "%25")
        if trim_punctuation:
            value = trim_raw_url_doi(value)
        if not value:
            msg = "DOI label was empty"
            raise ValueError(msg)
        if any(char.isspace() for char in value):
            msg = f"DOI label contains whitespace: {raw!r}"
            raise ValueError(msg)
        doi = cls(value)
        if not doi.name.startswith("10."):
            msg = f"DOI label must start with '10.': {raw!r}"
            raise ValueError(msg)
        return doi


def trim_raw_url_doi(value: str) -> str:
    """Trim punctuation that commonly follows a raw DOI URL in prose."""
    return value.rstrip(".,;")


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
        if re.match(r"10\.[0-9]{4,9}/.+", doi.name):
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
class ReferenceUse:
    """A resolved reference use anchored to its opening source line."""

    destination: str
    line: int
    text: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class InlineLink:
    """An inline link or image with its complete source span and destination."""

    destination: str
    text: str
    start: int
    end: int
    line: int
    text_line: int
    visible_label: bool


@dataclass(frozen=True, slots=True)
class CitationClaims:
    """Visible identity and pointer text derived from retained source context."""

    text: str


@dataclass(frozen=True, slots=True)
class _LinkMatch:
    start: int
    end: int
    text: str
    label: str | None
    image: bool


@dataclass(slots=True)
class _OpenBracket:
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


def visible_label(text: str) -> VisibleLabel:
    """Render inline label text while retaining source lines for DOI diagnostics."""
    parts = []
    first_lines = []
    openers: list[_EmphasisOpener] = []
    cursor = source_line = 0
    while cursor < len(text):
        start = cursor
        first_line = source_line
        if text[cursor] == "`":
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
            parts.append(autolink.group()[1:-1])
            cursor = autolink.end()
        elif tag := _inline_html_at(text, cursor):
            parts.append(" " if _HTML_BREAK.match(text, cursor) else "")
            cursor = tag.end()
        else:
            parts.append(text[cursor])
            cursor += 1
        first_lines.append(first_line)
        source_line += text.count("\n", start, cursor)
    lines = []
    for part, line in zip(parts, first_lines, strict=True):
        for char in part:
            lines.append(line)
            line += int(char == "\n")
    return VisibleLabel("".join(parts).replace("\n", " "), tuple(lines))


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
    """Resolve inline destinations using the same boundaries as visible claims."""
    if parsed:
        text = _mask_definition_lines(text.split("\n"), parsed)
    links = []
    matches = _link_matches(text, _definition_destinations(parsed))
    images = [match for match in matches if match.image]
    for match in matches:
        if match.label is not None:
            continue
        start = match.start + int(match.image) + len(match.text) + len("[](")
        while start < len(text) and text[start].isspace():
            start += 1
        end = _destination_end(text, start, inline=True)
        destination = text[start:end] if end is not None else ""
        destination = _link_destination(destination)
        links.append(
            InlineLink(
                destination,
                match.text,
                match.start,
                match.end,
                text.count("\n", 0, start),
                text.count("\n", 0, match.start + int(match.image) + 1),
                not match.image and not any(image.start < match.start < image.end for image in images),
            )
        )
    return tuple(links)


def _reference_matches(text: str, definitions: dict[str, str]) -> list[_LinkMatch]:
    """Keep resolved references outside image descriptions in source order."""
    matches = _link_matches(text, definitions)
    images = [match for match in matches if match.image]
    return sorted(
        (match for match in matches if match.label is not None and not match.image and not any(image.start <= match.start < image.end for image in images)),
        key=lambda match: match.start,
    )


def _definition_destinations(parsed: tuple[ReferenceDefinition, ...]) -> dict[str, str]:
    """Index reference destinations by normalized label, preserving the first definition."""
    definitions: dict[str, str] = {}
    for definition in parsed:
        definitions.setdefault(definition.label, definition.destination)
    return definitions


def mask_images(text: str, parsed: tuple[ReferenceDefinition, ...] = (), *, include_links: bool = False) -> str:
    """Exclude balanced image descriptions while retaining source offsets."""
    matches = _link_matches(text, _definition_destinations(parsed))
    images = [match for match in matches if match.image]
    spans = [(image.start, image.end) for image in images]
    if include_links:
        spans.extend((match.start, match.end) for match in matches if not match.image and any(match.text == text[image.start : image.end] for image in images))
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + re.sub(r"[^\n]", " ", text[start:end]) + text[end:]
    return text


def reference_uses(lines: Sequence[str], parsed: tuple[ReferenceDefinition, ...]) -> tuple[ReferenceUse, ...]:
    """Resolve uses across lines while retaining their original source locations."""
    if not parsed:
        return ()
    definitions = _definition_destinations(parsed)
    text = _mask_definition_lines(lines, parsed)
    return tuple(
        ReferenceUse(definitions[match.label], text.count("\n", 0, match.start), match.text, match.start, match.end)
        for match in _reference_matches(text, definitions)
        if match.label is not None
    )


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


def collect_claims(lines: Sequence[str], doi_idx: int, parsed: tuple[ReferenceDefinition, ...]) -> CitationClaims:
    """Derive citation claims separately from raw source and hidden identifiers."""
    for definition in parsed:
        if definition.start <= doi_idx < definition.end:
            return CitationClaims(definition.title)
    text = mask_images(collect_entry(lines, doi_idx, parsed), parsed, include_links=True)
    matches = (match for match in _link_matches(text, _definition_destinations(parsed)) if not match.image)
    for match in sorted(matches, key=lambda match: match.start, reverse=True):
        visible = text[match.start + 1 : match.start + 1 + len(match.text)]
        text = text[: match.start] + visible + text[match.end :]
    return CitationClaims(text)


def publication_years(entry: str, doi: str) -> tuple[str, ...]:
    """Extract stated years while excluding DOI identifiers and URL destinations."""
    text = re.sub(re.escape(doi), "", entry, flags=re.IGNORECASE)
    text = re.sub(r"https?://[^\s<>]+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\b10\.\d{4,9}/\S+", "", text, flags=re.IGNORECASE)
    return tuple(sorted({match.group() for match in re.finditer(r"\b(?:1[0-9]{3}|2[0-9]{3})\b", text)}))
