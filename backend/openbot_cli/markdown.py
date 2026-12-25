"""Markdown parsing for the terminal UI.

The Electron thread screen renders message bodies with ``marked`` (GFM + hard line
breaks) inside a sanitiser. The terminal cannot render HTML, but it *can* mirror
the useful structure: headings, emphasis, lists, blockquotes, fenced code (with
syntax highlighting), inline code and links.

This module is deliberately pure: no terminal I/O, no ``prompt_toolkit`` import.
It turns Markdown into a small block model and then into ``(style, text)``
fragments that the renderer can wrap, measure and re-render when the terminal
resizes. Keeping parsing separate is what makes streamed and final rendering
identical: both go through :func:`render_markdown`, and the streaming renderer
only differs in *when* it asks for the blocks.

Streaming safety
----------------
A reply arrives as arbitrary text deltas. ``parse_blocks`` is a pure function of
the text seen so far, so it can be re-run after every delta. The only construct
that must not be shown half-formed is a *fenced code block*: until its closing
fence arrives, its contents are still code (and are rendered as such), while a
block whose *opening* fence is split across chunks is simply not a fence yet.
Inline spans that are not closed yet are shown literally, which is exactly what
a reader expects while the rest of the word is still in flight.

To keep the live view from flickering on every character, the renderer compares
block identity (``Block.stable_key``) and only redraws from the first block that
changed. A fenced code block's key changes while it grows, so live code updates
line by line; a completed paragraph never changes key, so it is rendered once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from unicodedata import combining, east_asian_width

BlockKind = Literal["paragraph", "heading", "code", "blockquote", "list", "rule"]
ListKind = Literal["bullet", "ordered"]


@dataclass(frozen=True)
class Span:
    """A run of inline text with the Markdown styles that apply to it."""

    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    link: str | None = None
    strike: bool = False


@dataclass(frozen=True)
class Line:
    """One logical source line inside a block (paragraph/list/quote/code)."""

    text: str
    spans: tuple[Span, ...] = ()
    # For list items: the prefix to draw, e.g. "- " or "12. ". For blockquotes
    # the renderer adds its own gutter, so this stays empty.
    marker: str = ""
    indent: int = 0


@dataclass(frozen=True)
class Block:
    """One renderable block of Markdown."""

    kind: BlockKind
    lines: tuple[Line, ...] = ()
    level: int = 0
    language: str = ""
    # True while a fenced code block has not seen its closing fence. The live
    # renderer uses this to keep the block "open"; the final renderer ignores it.
    open: bool = False
    ordered: bool = False
    start: int = 1

    @property
    def stable_key(self) -> tuple[Any, ...]:
        """Identity for streaming diffing.

        Includes the content, so any growth produces a new key and a redraw of
        this block only. Earlier, unchanged blocks keep theirs.
        """
        return (self.kind, self.level, self.language, self.ordered, self.start, self.lines)

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)


# ---------------------------------------------------------------------------
# Inline parsing
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_AUTOLINK_RE = re.compile(r"<((?:https?|mailto):[^>]+)>")


def _scan_inline(
    text: str, *, bold: bool = False, italic: bool = False, strike: bool = False
) -> tuple[Span, ...]:
    """Parse the inline spans of one line.

    Delimiters are paired recursively: a marker only formats anything when a
    matching closer exists later on the line. An unclosed marker is literal
    text, so a half-streamed ``**bold`` does not italicise the rest of the
    reply. ``***bold italic***`` is handled by the explicit triple case.
    """
    spans: list[Span] = []
    buf: list[str] = []
    i = 0
    n = len(text)

    def flush() -> None:
        if buf:
            spans.append(Span("".join(buf), bold=bold, italic=italic, strike=strike))
            buf.clear()

    def emit(inner: str, **flags: bool) -> None:
        """Append a recursively parsed span (used for nested emphasis)."""
        spans.extend(
            _scan_inline(
                inner,
                bold=flags.get("bold", bold),
                italic=flags.get("italic", italic),
                strike=flags.get("strike", strike),
            )
        )

    def closing(marker: str, start: int) -> int:
        """Index of the next non-escaped ``marker`` at/after ``start``."""
        pos = start
        while True:
            pos = text.find(marker, pos)
            if pos < 0:
                return -1
            backslashes = 0
            j = pos - 1
            while j >= 0 and text[j] == "\\":
                backslashes += 1
                j -= 1
            if backslashes % 2 == 0:
                return pos
            pos += 1

    while i < n:
        ch = text[i]
        # Backslash escape: drop the backslash for Markdown punctuation.
        if ch == "\\" and i + 1 < n and text[i + 1] in r"`*_{}[]()#+-.!>~":
            buf.append(text[i + 1])
            i += 2
            continue
        # Inline code: no nested formatting; support runs of backticks.
        if ch == "`":
            run = 1
            while i + run < n and text[i + run] == "`":
                run += 1
            marker = "`" * run
            j = text.find(marker, i + run)
            if j != -1:
                flush()
                spans.append(
                    Span(text[i + run : j], bold=bold, italic=italic, strike=strike, code=True)
                )
                i = j + run
                continue
            buf.append(marker)
            i += run
            continue
        # Image: render alt text; terminals have no portable inline image protocol.
        if text.startswith("![", i):
            m = _LINK_RE.match(text, i + 1)
            if m:
                flush()
                spans.append(
                    Span(m.group(1) or "image", bold=bold, italic=True, strike=strike)
                )
                i = m.end()
                continue
        # Inline link: label styled, target exposed after it.
        if ch == "[":
            m = _LINK_RE.match(text, i)
            if m:
                flush()
                spans.append(
                    Span(
                        m.group(1),
                        bold=bold,
                        italic=italic,
                        strike=strike,
                        link=m.group(2),
                    )
                )
                i = m.end()
                continue
        if ch == "<":
            m = _AUTOLINK_RE.match(text, i)
            if m:
                flush()
                target = m.group(1)
                label = target.removeprefix("mailto:")
                spans.append(
                    Span(label, bold=bold, italic=italic, strike=strike, link=target)
                )
                i = m.end()
                continue
        # Triple delimiter: the common "***both***" shorthand.
        triple = text[i : i + 3]
        if triple in {"***", "___"}:
            marker = triple
            j = closing(marker, i + 3)
            if j != -1:
                flush()
                emit(text[i + 3 : j], bold=True, italic=True)
                i = j + 3
                continue
        # Strong / strikethrough.
        pair = text[i : i + 2]
        if pair in {"**", "__", "~~"}:
            j = closing(pair, i + 2)
            if j != -1 and j > i + 2:
                flush()
                if pair == "~~":
                    emit(text[i + 2 : j], strike=True)
                else:
                    emit(text[i + 2 : j], bold=True)
                i = j + 2
                continue
            buf.append(ch)
            i += 1
            continue
        # Emphasis. Avoid intra-word underscores (GFM).
        if ch in "*_":
            if ch == "_" and i > 0 and i + 1 < n and (text[i - 1].isalnum() and text[i + 1].isalnum()):
                buf.append(ch)
                i += 1
                continue
            j = closing(ch, i + 1)
            if j != -1 and j > i + 1:
                flush()
                emit(text[i + 1 : j], italic=True)
                i = j + 1
                continue
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    flush()
    return tuple(spans)


# ---------------------------------------------------------------------------
# Block parsing
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>[^`]*)$")
_HEADING_RE = re.compile(r"^(?P<indent> {0,3})(?P<marks>#{1,6})[ \t]+(?P<text>.*?)\s*#*\s*$")
_UL_RE = re.compile(r"^(?P<indent> *)[-*+] +(?P<text>.*)$")
_OL_RE = re.compile(r"^(?P<indent> *)(?P<num>\d{1,9})[.)] +(?P<text>.*)$")
_QUOTE_RE = re.compile(r"^ {0,3}> ?(?P<text>.*)$")
_RULE_RE = re.compile(r"^ {0,3}((\* *){3,}|(- *){3,}|(_ *){3,})$")


def _strip_quote(line: str) -> tuple[str, bool]:
    m = _QUOTE_RE.match(line)
    if not m:
        return line, False
    return m.group("text"), True


def parse_blocks(text: str) -> list[Block]:
    """Parse Markdown text into blocks.

    Line-oriented, like the source format. Consecutive paragraph lines become
    one block; a line break inside a paragraph is preserved (Electron renders
    with ``breaks: true``) and wrapped by the terminal.
    """
    blocks: list[Block] = []
    lines = text.split("\n")
    i = 0
    n = len(lines)

    def append_paragraph(buf: list[str]) -> None:
        if not buf:
            return
        blocks.append(
            Block("paragraph", tuple(Line(t, _scan_inline(t)) for t in buf))
        )

    while i < n:
        raw = lines[i]
        # Fenced code block. Everything until the matching closing fence is code,
        # including blank lines and Markdown-looking text.
        m = _FENCE_RE.match(raw)
        if m:
            fence = m.group("fence")
            marker = fence[0]
            info = m.group("info").strip()
            language = info.split()[0] if info else ""
            close_re = re.compile(rf"^ {{0,3}}{re.escape(marker)}{{{len(fence)},}}\s*$")
            j = i + 1
            code: list[str] = []
            closed = False
            while j < n:
                if close_re.match(lines[j]):
                    closed = True
                    break
                code.append(lines[j])
                j += 1
            blocks.append(
                Block(
                    "code",
                    tuple(Line(t) for t in code),
                    language=language,
                    open=not closed,
                )
            )
            i = j + 1 if closed else j
            continue
        # Thematic break (checked before list because "- - -" is a rule).
        if _RULE_RE.match(raw):
            blocks.append(Block("rule"))
            i += 1
            continue
        m = _HEADING_RE.match(raw)
        if m:
            heading = m.group("text")
            blocks.append(
                Block(
                    "heading",
                    (Line(heading, _scan_inline(heading)),),
                    level=len(m.group("marks")),
                )
            )
            i += 1
            continue
        if _QUOTE_RE.match(raw):
            quoted: list[str] = []
            while i < n:
                inner, is_quote = _strip_quote(lines[i])
                if not is_quote:
                    break
                quoted.append(inner)
                i += 1
            blocks.append(
                Block(
                    "blockquote",
                    tuple(Line(t, _scan_inline(t)) for t in quoted),
                )
            )
            continue
        m = _UL_RE.match(raw) or _OL_RE.match(raw)
        if m:
            ordered = bool(_OL_RE.match(raw))
            items: list[Line] = []
            start = 1
            while i < n:
                line = lines[i]
                ul = _UL_RE.match(line)
                ol = _OL_RE.match(line)
                if not ul and not ol:
                    break
                if ordered and ol:
                    if not items:
                        start = int(ol.group("num"))
                    body = ol.group("text")
                elif not ordered and ul:
                    body = ul.group("text")
                else:
                    break
                items.append(Line(body, _scan_inline(body)))
                i += 1
            blocks.append(
                Block("list", tuple(items), ordered=ordered, start=start)
            )
            continue
        if not raw.strip():
            i += 1
            continue
        # Paragraph: consume until a blank line or a line that starts a new
        # block. A single newline is a hard break (see module docstring).
        buf = [raw]
        i += 1
        while i < n and lines[i].strip():
            if (
                _FENCE_RE.match(lines[i])
                or _HEADING_RE.match(lines[i])
                or _QUOTE_RE.match(lines[i])
                or _UL_RE.match(lines[i])
                or _OL_RE.match(lines[i])
                or _RULE_RE.match(lines[i])
            ):
                break
            buf.append(lines[i])
            i += 1
        append_paragraph(buf)

    return blocks


# ---------------------------------------------------------------------------
# Rendering to styled, wrappable lines
# ---------------------------------------------------------------------------

Fragment = tuple[str, str]


@dataclass
class RenderedLine:
    """One visual line of a block, before wrapping.

    ``prefix`` is the list marker / quote gutter / code padding, ``body`` the
    styled content, and ``fill`` a style used to pad the line to the terminal
    width (code blocks). ``indent`` is the continuation indent for wrapped rows.
    """

    prefix: tuple[Fragment, ...] = ()
    body: tuple[Fragment, ...] = ()
    fill: str = ""
    indent: int = 0
    blank: bool = False


@dataclass
class RenderedBlock:
    """A block rendered into visual lines, plus its identity for diffing."""

    key: tuple[Any, ...]
    lines: list[RenderedLine]
    open: bool = False


# Style names, resolved by the renderer's prompt_toolkit style map. Kept short
# and semantic so the same fragments can be asserted on directly.
STYLE_HEADING = "class:md.heading"
STYLE_HEADING_MARK = "class:md.heading.mark"
STYLE_BOLD = "class:md.bold"
STYLE_ITALIC = "class:md.italic"
STYLE_STRIKE = "class:md.strike"
STYLE_CODE = "class:md.code"
STYLE_CODE_BLOCK = "class:md.codeblock"
STYLE_CODE_FENCE = "class:md.codefence"
STYLE_QUOTE = "class:md.quote"
STYLE_QUOTE_MARK = "class:md.quote.mark"
STYLE_BULLET = "class:md.list.mark"
STYLE_LINK = "class:md.link"
STYLE_LINK_URL = "class:md.link.url"
STYLE_RULE = "class:md.rule"


def _span_style(span: Span) -> str:
    parts: list[str] = []
    if span.bold:
        parts.append(STYLE_BOLD)
    if span.italic:
        parts.append(STYLE_ITALIC)
    if span.strike:
        parts.append(STYLE_STRIKE)
    if span.code:
        parts.append(STYLE_CODE)
    if span.link:
        parts.append(STYLE_LINK)
    return " ".join(parts)


def _spans_fragments(spans: tuple[Span, ...]) -> list[Fragment]:
    fragments: list[Fragment] = []
    for span in spans:
        style = _span_style(span)
        fragments.append((style, span.text))
        if span.link:
            # The URL is shown after the label. Terminal hyperlinks (OSC 8) are
            # not universally supported, and rendering the target keeps it
            # useful in a scrollback buffer and when copied.
            fragments.append((STYLE_LINK_URL, f" ({span.link})"))
    return fragments


def render_block(block: Block) -> RenderedBlock:
    """Turn a parsed block into styled, wrapping-safe visual lines."""
    lines: list[RenderedLine] = []
    if block.kind == "heading":
        for line in block.lines:
            body = _spans_fragments(line.spans)
            # A bold heading with a level marker in the gutter, the terminal
            # equivalent of the h1-h6 sizes the UI gets from CSS.
            lines.append(
                RenderedLine(
                    prefix=((STYLE_HEADING_MARK, f"H{block.level} "),),
                    body=tuple((STYLE_HEADING, text) for _, text in body),
                )
            )
    elif block.kind == "code":
        for line in block.lines:
            lines.append(
                RenderedLine(
                    prefix=((STYLE_CODE_FENCE, "│ "),),
                    body=((STYLE_CODE_BLOCK, line.text),),
                    fill=STYLE_CODE_BLOCK,
                )
            )
        if block.language:
            lines.insert(
                0,
                RenderedLine(prefix=((STYLE_CODE_FENCE, f"╭─ {block.language} "),)),
            )
        if block.open:
            lines.append(RenderedLine(prefix=((STYLE_CODE_FENCE, "╰─ …"),)))
        else:
            lines.append(RenderedLine(prefix=((STYLE_CODE_FENCE, "╰─"),)))
    elif block.kind == "blockquote":
        for line in block.lines:
            lines.append(
                RenderedLine(
                    prefix=((STYLE_QUOTE_MARK, "│ "),),
                    body=tuple(
                        (f"{STYLE_QUOTE} {style}".strip(), text)
                        for style, text in _spans_fragments(line.spans)
                    ),
                    indent=2,
                )
            )
    elif block.kind == "list":
        for index, line in enumerate(block.lines):
            marker = f"{block.start + index}. " if block.ordered else "• "
            lines.append(
                RenderedLine(
                    prefix=((STYLE_BULLET, marker),),
                    body=tuple(_spans_fragments(line.spans)),
                    indent=len(marker),
                )
            )
    elif block.kind == "rule":
        lines.append(RenderedLine(body=((STYLE_RULE, "─" * 40),)))
    else:
        for line in block.lines:
            lines.append(RenderedLine(body=tuple(_spans_fragments(line.spans))))
    return RenderedBlock(block.stable_key, lines, open=block.open)


def render_markdown(text: str) -> list[RenderedBlock]:
    """Parse and render Markdown text. The single entry point for both paths."""
    return [render_block(block) for block in parse_blocks(text)]


def visible_text(block: RenderedBlock) -> str:
    """The plain text a rendered block will display (used by tests/plain fallbacks)."""
    out: list[str] = []
    for line in block.lines:
        out.append("".join(text for _, text in line.prefix) + "".join(text for _, text in line.body))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Width-aware wrapping
# ---------------------------------------------------------------------------

#: A visual row of ``(style, text)`` fragments. Rows never contain a newline and
#: are always no wider than the width passed to :func:`wrap_rendered_block`.
Row = tuple[Fragment, ...]

_ZWJ = "‍"


def char_width(ch: str) -> int:
    """Terminal cell width of one Unicode code point.

    The CLI cannot depend on prompt_toolkit's width helper in this pure module,
    and the stdlib has no wcwidth. This covers the cases that matter for message
    text: combining marks are zero-width, East Asian wide/fullwidth characters
    take two cells, and zero-width joiners are ignored. Everything else is one
    cell, which is the conservative choice for narrow-terminal safety.
    """
    if ch in {"\x00", "‍", "﻿"}:
        return 0
    if combining(ch):
        return 0
    return 2 if east_asian_width(ch) in {"W", "F"} else 1


def text_width(text: str) -> int:
    """Visible cell width of ``text`` (newlines are not expected here)."""
    width = 0
    for ch in text:
        width += char_width(ch)
    return width


def fragments_width(fragments: tuple[Fragment, ...] | list[Fragment]) -> int:
    return sum(text_width(text) for _, text in fragments)


def _prefix_width(fragments: tuple[Fragment, ...]) -> int:
    return fragments_width(fragments)


def _trim_end(fragments: list[Fragment]) -> None:
    """Drop trailing whitespace that would otherwise wrap onto its own row."""
    while fragments:
        style, text = fragments[-1]
        trimmed = text.rstrip()
        if trimmed:
            fragments[-1] = (style, trimmed)
            return
        fragments.pop()


def _take_cells(text: str, cells: int, *, avoid_punctuation: bool = False) -> str:
    """The longest prefix of ``text`` that fits in ``cells`` terminal columns.

    ``avoid_punctuation`` is used when a long token is split. Without it a URL can
    be cut immediately before its final ``.``, leaving a one-character punctuation
    row that is technically valid but looks like a rendering bug. Backing up to a
    punctuation boundary keeps the row meaningful while still guaranteeing
    forward progress for punctuation-only and unbroken inputs.
    """
    if cells <= 0:
        return ""
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > cells:
            break
        out.append(ch)
        used += w
    piece = "".join(out)
    if avoid_punctuation and len(piece) < len(text) and text[len(piece)] in ".,;:!?":
        for index in range(len(piece) - 1, 0, -1):
            if piece[index] in "/.,;:!?":
                candidate = piece[: index + 1]
                if candidate and text_width(candidate) <= cells:
                    return candidate
    return piece


def _wrap_line(
    fragments: list[Fragment],
    *,
    width: int,
    prefix: tuple[Fragment, ...] = (),
    continuation: int = 0,
    code: bool = False,
) -> list[Row]:
    """Wrap one logical line, preserving style runs and terminal cell widths.

    For prose, whitespace is a wrap opportunity and is dropped at the break,
    matching the Electron markdown CSS. For code every character (including
    repeated spaces and tabs) is significant, so the code path never coalesces
    whitespace and pads/truncates by cell instead.
    """
    width = max(width, 1)
    prefix = tuple(prefix)
    # Leave room for at least one cell of content, even on a tiny terminal.
    continuation = min(max(continuation, 0), max(width - 1, 0))
    indent_prefix: tuple[Fragment, ...] = (("", " " * continuation),) if continuation else ()

    rows: list[Row] = []
    current: list[Fragment] = list(prefix)

    def start_row() -> None:
        nonlocal current
        current = list(indent_prefix)

    if code:
        for style, fragment in fragments:
            for ch in fragment:
                if ch == "\t":
                    ch = " "
                if fragments_width(current) + char_width(ch) > width and len(current) > len(indent_prefix):
                    rows.append(tuple(current))
                    start_row()
                current.append((style, ch))
        rows.append(tuple(current))
        return rows

    # Tokenise into words with a "space before" flag, carrying whitespace across
    # style boundaries (a bold word followed by a plain word still needs one).
    tokens: list[tuple[str, str, bool]] = []
    space_pending = False
    for style, fragment in fragments:
        parts = fragment.split(" ")
        for index, part in enumerate(parts):
            if index:
                space_pending = True
            if part:
                tokens.append((style, part, space_pending))
                space_pending = False

    has_word = False
    for style, word, space_before in tokens:
        separator = " " if space_before and has_word else ""
        word_width = text_width(word) + len(separator)
        if has_word and fragments_width(current) + word_width > width:
            _trim_end(current)
            if current:
                rows.append(tuple(current))
            start_row()
            separator = ""
        if separator:
            current.append((style, separator))
        remaining = word
        while text_width(remaining) > max(width - fragments_width(current), 0):
            available = max(width - fragments_width(current), 1)
            piece = _take_cells(remaining, available, avoid_punctuation=True)
            if not piece:
                # A wide glyph next to a full row: move it to a fresh row.
                _trim_end(current)
                if current:
                    rows.append(tuple(current))
                start_row()
                continue
            current.append((style, piece))
            remaining = remaining[len(piece) :]
            _trim_end(current)
            if current:
                rows.append(tuple(current))
            start_row()
        if remaining:
            current.append((style, remaining))
        has_word = True
    _trim_end(current)
    if current:
        rows.append(tuple(current))
    return rows


def wrap_rendered_block(block: RenderedBlock, width: int) -> list[Row]:
    """Turn one rendered block into visual rows no wider than ``width``.

    ``width <= 0`` is the terminal's "unknown width" case: a conservative
    80-column layout is used, which still cannot garble a real terminal because
    the application asks prompt_toolkit for the actual size and re-wraps on
    resize. The unknown path is kept deterministic for tests and narrow UIs.
    """
    if width <= 0:
        width = 80
    rows: list[Row] = []
    for line in block.lines:
        if line.blank:
            rows.append(())
            continue
        prefix = tuple(line.prefix)
        body = list(line.body)
        if not body:
            body = [("", "")]
        if line.fill:
            wrapped = _wrap_line(body, width=width, prefix=prefix, code=True)
            padded: list[Row] = []
            for row in wrapped:
                pad = max(width - fragments_width(row), 0)
                padded.append(tuple(row) + ((line.fill, " " * pad),) if pad else tuple(row))
            rows.extend(padded)
            continue
        rows.extend(
            _wrap_line(
                body,
                width=width,
                prefix=prefix,
                continuation=line.indent or _prefix_width(prefix),
            )
        )
    return rows


def wrap_blocks(blocks: list[RenderedBlock], width: int) -> list[Row]:
    """Wrap a whole transcript, separating blocks with one blank row."""
    rows: list[Row] = []
    for block in blocks:
        if rows:
            rows.append(())
        rows.extend(wrap_rendered_block(block, width))
    return rows


# ---------------------------------------------------------------------------
# Streaming diff helper
# ---------------------------------------------------------------------------


@dataclass
class StreamMarkdown:
    """Accumulates deltas and reports the blocks that changed.

    The renderer feeds every delta here. ``feed`` returns the index of the
    first block whose rendering changed, or ``None`` when nothing did; the
    caller redraws from there. Completed blocks are stable by construction, so a
    growing reply only repaints its tail.
    """

    text: str = ""
    blocks: list[RenderedBlock] = field(default_factory=list)

    def reset(self) -> None:
        self.text = ""
        self.blocks = []

    def feed(self, delta: str) -> int | None:
        self.text += delta
        new_blocks = render_markdown(self.text)
        first_changed: int | None = None
        for index in range(max(len(self.blocks), len(new_blocks))):
            old = self.blocks[index] if index < len(self.blocks) else None
            new = new_blocks[index] if index < len(new_blocks) else None
            if old is None or new is None or old.key != new.key or old.open != new.open:
                first_changed = index
                break
        self.blocks = new_blocks
        return first_changed

    def final(self) -> list[RenderedBlock]:
        return render_markdown(self.text)