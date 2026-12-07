"""Headings, sections, the outline and `auto` over Markdown text.

Implements docs/contracts.md, "The MCP surface", "Search, outline and resources"
(Headings and sections; `auto`, and Markdown).  The rules apply to the body of a skill
and to the text of a Markdown resource alike.

The heading and fence patterns, the single heading scan, the outline, the section read and
the `auto` choice are carried over from an earlier implementation and brought to the
contract: line breaks are LF, CRLF or a lone CR and are never rewritten, so a section is
returned, and priced, in its own bytes; a heading text carried by several headings is
refused; and an over-threshold text with no heading is returned in full.
"""

import re
from collections.abc import Iterator

# "Search, outline and resources", `auto`: the threshold, in bytes of UTF-8 body, is written
# once, here.  Measured on a private library of 70 skills, 2026-09-28: at this threshold
# every body left in outline territory had an outline of at most about an eighth of its
# size, so an outline read plus one section read stays cheaper than the whole body, while
# below it some bodies have no heading at all or an outline near a quarter of the body.
AUTO_OUTLINE_THRESHOLD_BYTES: int = 4096

# A line break is LF, CRLF or a lone CR (and nothing else: not U+0085, U+2028 or a form feed).
_BREAK = re.compile(r"\r\n|\n|\r")
# A heading starts at column 0: one to six `#`, a space, then text.
_HEADING = re.compile(r"(#{1,6}) (.*)")
# A fence is a run of three or more backticks or tildes, indented by up to three spaces.
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
# The ` [S B]` that an outline line carries after its heading.
_PRICE = re.compile(r" \[\d+ B\]$")

_MARKDOWN_NAME = re.compile(r"\.(?:md|markdown)", re.ASCII | re.IGNORECASE)


class SectionNotFound(Exception):
    """No section, or no one section, is the one asked for: `unknown_section`."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _lines(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` of every line, ``end`` being before its line break."""
    spans = []
    start = 0
    for match in _BREAK.finditer(text):
        spans.append((start, match.start()))
        start = match.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _headings(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    """Return ``(line index, level, text)`` for every heading outside a fenced block.

    A hash inside a fenced block belongs to the example, not to the document.  Both the
    outline and a section read scan with this one function, so the outline prices the
    span that a section read returns.
    """
    found: list[tuple[int, int, str]] = []
    fence: str | None = None
    for index, (start, end) in enumerate(lines):
        line = text[start:end]
        marker = _FENCE.fullmatch(line)
        if marker is not None:
            run = marker.group(1)
            if fence is None:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not marker.group(2).strip(" \t"):
                fence = None
            continue
        if fence is not None:
            continue
        heading = _HEADING.fullmatch(line)
        if heading is None:
            continue
        heading_text = heading.group(2).strip(" ")
        if heading_text:
            found.append((index, len(heading.group(1)), heading_text))
    return found


def heading_texts(text: str) -> Iterator[str]:
    """Yield the text of each heading outside fenced blocks."""
    for _, _, heading in _headings(text, _lines(text)):
        yield heading


def body_with_plain_headings(text: str) -> str:
    """Keep each heading's text in the body, without its Markdown prefix."""
    lines = _lines(text)
    parts: list[str] = []
    offset = 0
    for index, _level, heading in _headings(text, lines):
        start, end = lines[index]
        parts.extend((text[offset:start], heading))
        offset = end
    if not parts:
        return text
    parts.append(text[offset:])
    return "".join(parts)


def _line_byte_spans(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return ``(start_byte, end_byte)`` in UTF-8 for each line."""
    if text.isascii():
        return lines
    byte_spans = []
    cur_byte = 0
    num_lines = len(lines)
    for i in range(num_lines):
        start, end = lines[i]
        content_bytes = len(text[start:end].encode("utf-8"))
        end_byte = cur_byte + content_bytes
        byte_spans.append((cur_byte, end_byte))
        if i + 1 < num_lines:
            cur_byte = end_byte + (lines[i + 1][0] - end)
    return byte_spans


def _extent(
    text: str,
    lines: list[tuple[int, int]],
    marks: list[tuple[int, int, str]],
    position: int,
) -> tuple[int, int]:
    """Return the ``(start, end)`` offsets of the section of ``marks[position]``.

    It runs from the heading line's first byte to the end of its last line, without that
    line's break, up to the next heading of the same or a higher level.
    """
    index, level, _heading_text = marks[position]
    last = len(lines) - 1
    for i in range(position + 1, len(marks)):
        next_index, next_level, _next_text = marks[i]
        if next_level <= level:
            last = next_index - 1
            break
    return lines[index][0], lines[last][1]


def outline(text: str) -> str:
    """Return the header line and one priced line per heading, joined by LF.

    The size against a heading is exactly the UTF-8 size of what a ``section`` read of it
    returns, so a parent heading counts its nested sections and the sizes do not sum to
    the body.  A text with no heading has the header line alone.
    """
    lines = _lines(text)
    marks = _headings(text, lines)
    if not marks:
        total_bytes = len(text) if text.isascii() else len(text.encode("utf-8"))
        header = (
            f"0 sections, {total_bytes} B of body. "
            'Read one with section="<heading text>" instead of the whole text; '
            "a size below counts a heading's nested sections with it."
        )
        return header

    ends = [len(lines) - 1] * len(marks)
    stack: list[tuple[int, int]] = []
    line_indices: list[int] = []
    for pos, (line_idx, lvl, _heading_text) in enumerate(marks):
        line_indices.append(line_idx)
        while stack and stack[-1][1] >= lvl:
            prev_pos, _ = stack.pop()
            ends[prev_pos] = line_idx - 1
        stack.append((pos, lvl))

    byte_spans = _line_byte_spans(text, lines)
    priced = []
    for pos, line_idx in enumerate(line_indices):
        heading_line = text[lines[line_idx][0] : lines[line_idx][1]]
        start_byte = byte_spans[line_idx][0]
        end_byte = byte_spans[ends[pos]][1]
        priced.append(f"{heading_line} [{end_byte - start_byte} B]")

    total_bytes = len(text) if text.isascii() else len(text.encode("utf-8"))
    header = (
        f"{len(marks)} sections, {total_bytes} B of body. "
        'Read one with section="<heading text>" instead of the whole text; '
        "a size below counts a heading's nested sections with it."
    )
    return "\n".join([header, *priced])


def section(text: str, heading: str) -> str:
    """Return the section whose heading text equals ``heading`` once case-folded.

    ``heading`` may be a whole outline line: a trailing ` [S B]` and leading ``#`` and
    spaces are dropped first.  No heading, or more than one, with that text raises
    `SectionNotFound`.
    """
    lines = _lines(text)
    marks = _headings(text, lines)

    def matching(wanted: str) -> list[int]:
        wanted = wanted.casefold()
        return [
            position
            for position, (_index, _level, heading_text) in enumerate(marks)
            if heading_text.casefold() == wanted
        ]

    def bare(argument: str) -> str:
        # Surrounding spaces, one leading run of `#`, surrounding spaces again.
        return argument.strip(" ").lstrip("#").strip(" ")

    # Each reading is tried only when every earlier one matched nothing (contract, rule list).
    matches = (
        matching(bare(_PRICE.sub("", heading)))  # 1. an outline line, price removed
        or matching(bare(heading))  # 2. the same, price kept
        or matching(heading.strip(" "))  # 3. the argument as given, hashes kept
    )
    if not matches:
        raise SectionNotFound("No section has a heading with this text")
    if len(matches) > 1:
        raise SectionNotFound(
            f"The heading text is ambiguous: {len(matches)} headings carry it, "
            "so no one of them is the section asked for"
        )
    start, end = _extent(text, lines, marks, matches[0])
    return text[start:end]


def auto(body: str) -> str:
    """Return the body at or under the threshold, or when the outline is not strictly smaller.

    A body over the threshold with no heading is returned in full: an outline with no
    line in it offers nothing the body does not say more plainly.  When over the threshold
    with headings, the full framed outline (note, LF, and outline) is returned only when its
    UTF-8 byte size is strictly smaller than the body's; otherwise the body is returned in full.
    """
    body_bytes = len(body) if body.isascii() else len(body.encode("utf-8"))
    if body_bytes <= AUTO_OUTLINE_THRESHOLD_BYTES:
        return body
    lines = _lines(body)
    if not _headings(body, lines):
        return body
    note = (
        f"Over {AUTO_OUTLINE_THRESHOLD_BYTES} B of body, so this is the outline; "
        'pass mode="full" for the whole text.'
    )
    framed = f"{note}\n{outline(body)}"
    framed_bytes = len(framed) if framed.isascii() else len(framed.encode("utf-8"))
    if framed_bytes < body_bytes:
        return framed
    return body


def is_markdown(relative_path: str) -> bool:
    """Tell a Markdown file: its name ends in `.md` or `.markdown`, ASCII case-insensitively."""
    dot = relative_path.rfind(".")
    return dot != -1 and _MARKDOWN_NAME.fullmatch(relative_path, dot) is not None
