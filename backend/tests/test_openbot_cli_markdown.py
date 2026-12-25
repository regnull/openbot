"""Tests for the pure Markdown/state layer behind the rich terminal UI.

These tests are deliberately independent of prompt_toolkit and terminals: they pin
what a message looks like, how it wraps at a given cell width, and that arbitrary
stream chunking converges to the same rendering as the final message. The rich
screen's terminal lifecycle is covered separately; a regression here would make a
readable transcript impossible even if that screen works.
"""

from __future__ import annotations

import random

import pytest

from openbot_cli import markdown as md
from openbot_cli import state as st


def _text(rows: list[md.Row]) -> str:
    return "\n".join("".join(text for _, text in row) for row in rows)


def _width(row: md.Row) -> int:
    return md.fragments_width(row)


# -- Inline and block parsing -------------------------------------------------


def test_parses_the_inline_constructs_the_electron_markdown_renders():
    spans = md.parse_blocks("A **bold** and *italic* and ~~gone~~ and `code`.")[0].lines[0].spans
    assert [s.text for s in spans] == ["A ", "bold", " and ", "italic", " and ", "gone", " and ", "code", "."]
    assert [s.bold for s in spans] == [False, True, False, False, False, False, False, False, False]
    assert [s.italic for s in spans] == [False, False, False, True, False, False, False, False, False]
    assert [s.strike for s in spans] == [False, False, False, False, False, True, False, False, False]
    assert [s.code for s in spans] == [False, False, False, False, False, False, False, True, False]


def test_nested_emphasis_and_escaped_markers():
    spans = md.parse_blocks("***both*** and \\*literal\\*")[0].lines[0].spans
    assert spans[0].text == "both"
    assert spans[0].bold and spans[0].italic
    assert "*literal*" in "".join(s.text for s in spans)


def test_links_and_images_keep_their_useful_text():
    spans = md.parse_blocks("[docs](https://example.test) ![diagram](img.png) <https://x.test>")[0].lines[0].spans
    assert [s.text for s in spans if s.link] == ["docs", "https://x.test"]
    assert "diagram" in [s.text for s in spans]
    assert "https://x.test" in [s.text for s in spans]


def test_block_structure_mirrors_gfm_basics():
    blocks = md.parse_blocks(
        "# Heading\n\n"
        "- one\n- two\n\n"
        "3. three\n4. four\n\n"
        "> quoted\n> lines\n\n"
        "```python\nprint('x')\n```\n\n"
        "---"
    )
    assert [b.kind for b in blocks] == ["heading", "list", "list", "blockquote", "code", "rule"]
    assert blocks[0].level == 1
    assert blocks[1].lines[0].text == "one" and not blocks[1].ordered
    assert blocks[2].ordered and blocks[2].start == 3
    assert blocks[3].lines[1].text == "lines"
    assert blocks[4].language == "python" and blocks[4].text == "print('x')"
    assert blocks[4].open is False


def test_open_fence_stays_code_until_the_closing_fence_arrives():
    blocks = md.parse_blocks("```sh\nls -la")
    assert blocks[0].kind == "code"
    assert blocks[0].open is True
    assert blocks[0].lines[0].text == "ls -la"
    closed = md.parse_blocks("```sh\nls -la\n```")
    assert closed[0].open is False
    assert closed[0].text == "ls -la"


# -- Streaming equivalence ----------------------------------------------------


def _stream_with_chunks(text: str, chunks: list[str]) -> list[md.RenderedBlock]:
    stream = md.StreamMarkdown()
    for chunk in chunks:
        stream.feed(chunk)
    return stream.final()


def test_arbitrary_delta_boundaries_converge_to_the_same_blocks():
    text = (
        "# Plan\n\n"
        "A **bold** reply with `inline code` and a [link](https://example.test).\n\n"
        "```python\ndef f(x):\n    return x + 1\n```\n\n"
        "- one\n- two\n"
    )
    expected = md.render_markdown(text)
    rng = random.Random(42)
    for _ in range(30):
        chunks: list[str] = []
        pos = 0
        while pos < len(text):
            size = rng.randint(1, 11)
            chunks.append(text[pos : pos + size])
            pos += size
        # Same block identity and the same rendered lines, independent of chunking.
        assert [b.key for b in _stream_with_chunks(text, chunks)] == [b.key for b in expected]
        assert [[(line.prefix, line.body, line.fill) for line in b.lines]
                for b in _stream_with_chunks(text, chunks)] == [
            [(line.prefix, line.body, line.fill) for line in b.lines] for b in expected
        ]


def test_streaming_never_differs_from_final_at_width_20():
    text = "A paragraph with **bold words** and a very long URL https://example.test/a/b/c/d?x=1"
    stream = md.StreamMarkdown()
    for char in text:
        stream.feed(char)
    live = md.wrap_blocks(stream.blocks, 20)
    final = md.wrap_blocks(md.render_markdown(text), 20)
    assert _text(live) == _text(final)


def test_stream_marks_only_the_changed_tail_dirty():
    stream = md.StreamMarkdown()
    assert stream.feed("first paragraph") == 0
    assert stream.feed(" continues") == 0
    assert stream.feed("\n\nsecond") == 1
    # Extending the second paragraph does not re-dirty the stable first one.
    assert stream.feed(" paragraph") == 1


# -- Width-aware wrapping -----------------------------------------------------


@pytest.mark.parametrize("width", [20, 40, 79, 80])
def test_every_visual_row_fits_the_requested_cell_width(width):
    text = (
        "# Heading with several words\n\n"
        "Normal prose with **bold text** that wraps. "
        "An extremely long token: 1234567890123456789012345678901234567890.\n\n"
        "- a list item with enough words to wrap over two rows\n\n"
        "> a quote that is also long enough to wrap\n\n"
        "```python\ndef f():\n    return 'a  b'  # two spaces matter\n```"
    )
    rows = md.wrap_blocks(md.render_markdown(text), width)
    assert rows, "rendering should produce at least one row"
    assert all(_width(row) <= width for row in rows)


def test_prose_wraps_at_word_boundaries_and_long_tokens_are_split():
    rows = md.wrap_blocks(md.render_markdown("ordinary words here 123456789012345678901234567890"), 12)
    text = _text(rows)
    assert "ordinary" in text
    assert "123456789012" in text
    assert max(_width(row) for row in rows) <= 12
    # The whole long token is still present when the rows are re-joined.
    assert "123456789012345678901234567890" in text.replace("\n", "")


def test_narrow_url_does_not_leave_a_single_punctuation_row():
    rows = md.wrap_blocks(md.render_markdown("https://example.com/very/long/path/that/continues."), 20)
    assert _text(rows).splitlines()[-1] != "."
    assert _text(rows).replace("\n", "").endswith("continues.")


def test_code_preserves_whitespace_and_is_padded_to_width():
    rows = md.wrap_blocks(md.render_markdown("```python\ndef f():\n    return 'a  b'  # two spaces matter\n```"), 20)
    code_rows = [row for row in rows if any("md.codeblock" in style for style, _ in row)]
    assert code_rows
    assert any("    return 'a  b'" in "".join(text for _, text in row) for row in code_rows)
    assert all(_width(row) == 20 for row in code_rows)


def test_wrapped_list_continuation_aligns_after_the_marker():
    rows = md.wrap_blocks(md.render_markdown("- one two three four five"), 14)
    lines = _text(rows).splitlines()
    assert len(lines) >= 2
    assert lines[0].startswith("• ")
    assert lines[1].startswith("  ") and not lines[1].startswith("• ")


def test_unknown_width_is_deterministic_and_eighty_columns():
    expected = md.wrap_blocks(md.render_markdown("word " * 40), 80)
    for width in (0, -1):
        rows = md.wrap_blocks(md.render_markdown("word " * 40), width)
        # Word wrapping can leave the last column unused; the important contract is
        # that an unknown width behaves exactly like the documented 80-column fallback.
        assert rows == expected
        assert max(_width(row) for row in rows) <= 80


def test_wide_and_combining_codepoints_are_measured_in_cells():
    assert md.text_width("abc") == 3
    assert md.text_width("你好") == 4
    assert md.text_width("é") == 1  # e + combining acute
    rows = md.wrap_blocks(md.render_markdown("你好世界你好世界"), 5)
    assert all(_width(row) <= 5 for row in rows)
    assert "".join("".join(text for _, text in row) for row in rows) == "你好世界你好世界"


def test_visible_text_and_rule_are_purely_rendered():
    [rule] = md.render_markdown("---")
    assert set(md.visible_text(rule)) == {"─"}


# -- Header / activity / footer projections ----------------------------------


def test_header_projects_electron_thread_metadata_without_fabricating_values():
    detail = {
        "title": "A thread",
        "participants": [
            {"actor_id": "a1", "kind": "bot", "handle": "engineer", "name": "Engineer"},
            {"actor_id": "h1", "kind": "human", "handle": "you", "name": "You"},
        ],
        "default_bot_handle": "engineer",
        "working_directory": None,
    }
    header = st.HeaderState.from_detail("t1", detail)
    assert header.display_title == "A thread"
    assert header.participant_list == "@engineer @you"
    assert header.cwd == "."
    assert header.default_bot_handle == "engineer"
    # Usage is unavailable until loaded, not a plausible zero.
    assert header.usage_value("model_calls") is None
    header.usage_loaded = True
    header.usage = {"model_calls": 3, "prompt_tokens": 0}
    assert header.usage_value("model_calls") == 3
    assert header.usage_value("prompt_tokens") == 0
    assert header.usage_value("cost_usd") is None


def test_header_handles_empty_and_missing_fields():
    header = st.HeaderState.from_detail("t1", {})
    assert header.display_title == "Untitled thread"
    assert header.participant_list == "No participants yet"
    assert header.cwd == "."
    assert header.usage_value("model_calls") is None


def test_activity_states_name_the_bot_and_tool():
    assert st.Activity.waiting("engineer").detail == "@engineer is thinking"
    assert st.Activity.responding("engineer").kind == "responding"
    tool = st.Activity.responding("engineer", tool="run_shell")
    assert tool.tool == "run_shell" and "run_shell" in tool.detail
    assert st.Activity.approval("engineer", "approve run_shell").kind == "approval"
    assert st.Activity.failed("boom").error == "boom"


def test_footer_combines_state_thread_and_connection_honestly():
    footer = st.FooterStatus(st.Activity.responding("engineer"), thread_id="t1", connected=False)
    assert "responding" in footer.text
    assert "thread t1" in footer.text
    assert "disconnected" in footer.text
    footer.connected = True
    assert "disconnected" not in footer.text


def test_usage_refresh_matches_electron_invalidation_semantics():
    assert st.usage_refresh_reason("run.updated", {})
    assert st.usage_refresh_reason("message.created", {})
    assert not st.usage_refresh_reason("waiters.updated", {"waiters": []})
    assert st.usage_refresh_reason("run.event", {"status": "running"})
    assert not st.usage_refresh_reason("run.event", {"type": "text_delta"})
    assert st.bot_label("engineer") == "@engineer"
    assert st.bot_label(None) == "bot"
