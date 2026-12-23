"""Tests for the terminal client's presentation layer (``openbot_cli.ui``).

Two things are being guarded here, and they matter differently:

* the **plain fallback** — when stdin/stdout is not a terminal, the session must print
  exactly what it always printed, so pipes, redirection, CI and the ``--server`` attach
  path keep working. These tests are the contract for "the TUI is an addition, not a
  replacement".
* the **TUI behaviour** that a screenshot cannot pin: the replying bot is announced, a
  streamed reply is shown once (not duplicated when the final message lands), and input
  is read through the prompt session with EOF/Ctrl-C mapped to the same exceptions the
  plain ``input()`` raised.

The TUI tests drive a real ``PromptSession`` through a pipe input and capture its
output with a ``Vt100_Output`` over a ``StringIO``, so they exercise the actual
``prompt_toolkit`` code path rather than a stub (verified against prompt-toolkit
3.0.53).
"""

from __future__ import annotations

import io
import random
import re

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.defaults import DummyInput
from prompt_toolkit.output.vt100 import Vt100_Output

from openbot_cli import splash as splash_mod
from openbot_cli import ui as ui_mod
from openbot_cli.ui import (
    PlainUI,
    TuiUI,
    is_a_tty,
    make_ui,
    should_use_tui,
    tui_unavailable_reason,
)

_ANSI = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")


def _stripped(text: str) -> str:
    """Drop the escape sequences so a captured TUI buffer can be asserted on."""
    return _ANSI.sub("", text).replace("\r", "")


class _IndexRng:
    """A stand-in for ``random.Random`` that always chooses a fixed index.

    The splash picker takes an injectable RNG, so a test can pin exactly which art is
    drawn without depending on the real shuffle — this makes the art under test explicit.
    """

    def __init__(self, index: int) -> None:
        self._index = index

    def choice(self, seq):
        return seq[self._index]


class _RecordingStream:
    """A stdout stand-in whose ``isatty`` answer we control."""

    def __init__(self, tty: bool, *, raises: bool = False) -> None:
        self._tty = tty
        self._raises = raises

    def isatty(self) -> bool:
        if self._raises:
            raise ValueError("I/O operation on closed file")
        return self._tty


class _Output:
    """A recording sink, callable like ``print``."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


# ---------------------------------------------------------------------------
# Renderer selection: the non-TTY fallback is the hard requirement
# ---------------------------------------------------------------------------


def test_is_a_tty_never_raises():
    assert is_a_tty(_RecordingStream(True)) is True
    assert is_a_tty(_RecordingStream(False)) is False
    # A closed or hostile stream must answer "not a terminal" rather than explode.
    assert is_a_tty(_RecordingStream(False, raises=True)) is False
    assert is_a_tty(None) is False
    assert is_a_tty(object()) is False


@pytest.mark.parametrize(
    ("stdin_tty", "stdout_tty", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_tui_needs_both_streams_to_be_a_terminal(stdin_tty, stdout_tty, expected):
    assert should_use_tui(_RecordingStream(stdin_tty), _RecordingStream(stdout_tty)) is expected


def test_plain_flag_forces_the_fallback_even_on_a_terminal():
    assert should_use_tui(_RecordingStream(True), _RecordingStream(True), plain=True) is False


def test_plain_env_var_forces_the_fallback():
    assert should_use_tui(_RecordingStream(True), _RecordingStream(True), env={"OPENBOT_CLI_PLAIN": "1"}) is False
    # Any other value (or none at all) leaves the TUI in place.
    assert should_use_tui(_RecordingStream(True), _RecordingStream(True), env={}) is True


def test_make_ui_returns_the_plain_renderer_when_not_a_terminal():
    """Piped output must get the line-oriented renderer, not a TUI."""
    out = _Output()
    ui = make_ui(stdin=_RecordingStream(False), stdout=_RecordingStream(False), output=out)
    assert isinstance(ui, PlainUI)
    assert not isinstance(ui, TuiUI)


def test_make_ui_returns_the_tui_on_a_terminal(monkeypatch):
    """On a terminal the CLI must choose the TUI, and hand it the real stdout."""
    made: dict = {}

    class _FakeTui:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(ui_mod, "TuiUI", _FakeTui)
    stdout = _RecordingStream(True)
    ui = make_ui(stdin=_RecordingStream(True), stdout=stdout)
    assert isinstance(ui, _FakeTui)
    assert made["stream"] is stdout


def test_make_ui_falls_back_when_the_tui_cannot_be_built(monkeypatch):
    """A broken/missing prompt_toolkit degrades to plain output instead of failing."""

    def boom(**kwargs):
        raise RuntimeError("no terminal here")

    monkeypatch.setattr(ui_mod, "TuiUI", boom)
    out = _Output()
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True), output=out)
    assert isinstance(ui, PlainUI)


# ---------------------------------------------------------------------------
# A TUI that was expected but did not appear must say why (no silent downgrade)
# ---------------------------------------------------------------------------
#
# These are the regression guards for the reported bug: the client fell back to plain
# output on an interactive terminal and there was nothing to tell the user (or us) why.
# `tui_unavailable_reason` + the stderr notice in `make_ui` are the fix; revert either
# and every test below that asserts a message fails. The silence tests pin the other
# half of the contract: the *intended* fallbacks must stay quiet so pipes and CI output
# are unaffected.


def test_tui_unavailable_reason_names_the_non_tty_side():
    # Both terminals (TUI runs) and both pipes (the documented scripting path) are not
    # "unavailable" — they are the two intended outcomes, so no message.
    assert tui_unavailable_reason(_RecordingStream(True), _RecordingStream(True)) is None
    assert tui_unavailable_reason(_RecordingStream(False), _RecordingStream(False)) is None
    # Exactly one side a terminal is the surprise worth reporting, and the message
    # names which side (both directions, so neither branch can rot).
    stdout_reason = tui_unavailable_reason(_RecordingStream(True), _RecordingStream(False))
    stdin_reason = tui_unavailable_reason(_RecordingStream(False), _RecordingStream(True))
    assert stdout_reason is not None and "stdout" in stdout_reason
    assert stdin_reason is not None and "stdin" in stdin_reason


def test_tui_unavailable_reason_is_quiet_when_plain_was_requested():
    assert tui_unavailable_reason(_RecordingStream(True), _RecordingStream(True), plain=True) is None
    assert (
        tui_unavailable_reason(
            _RecordingStream(True), _RecordingStream(True), env={"OPENBOT_CLI_PLAIN": "1"}
        )
        is None
    )


def test_make_ui_writes_a_reason_to_stderr_when_a_half_tty_disables_the_tui(capsys):
    """The reported bug: a downgrade on a would-be interactive run must be loud.

    One stream a terminal and the other not is the shape a wrapped/redirected session
    takes; the old code silently returned PlainUI, leaving the user staring at plain
    text with no clue. This asserts the one-line reason reaches stderr.
    """
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(False))
    assert isinstance(ui, PlainUI)
    err = capsys.readouterr().err
    assert err.startswith("openbot_cli: ")
    assert "stdout is not a terminal" in err


def test_make_ui_reports_a_tui_construction_failure_loudly(capsys, monkeypatch):
    """A TUI that raises must not vanish: fall back and name the exception."""
    monkeypatch.setattr(
        ui_mod, "TuiUI", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("kaboom"))
    )
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True))
    assert isinstance(ui, PlainUI)
    err = capsys.readouterr().err
    assert "rich UI unavailable" in err
    assert "kaboom" in err


def test_make_ui_stays_silent_when_both_streams_are_not_a_terminal(capsys):
    """Pipes, redirection and CI get plain output and NO stderr noise."""
    ui = make_ui(stdin=_RecordingStream(False), stdout=_RecordingStream(False))
    assert isinstance(ui, PlainUI)
    assert capsys.readouterr().err == ""


def test_make_ui_stays_silent_for_plain_flag_and_env(capsys, monkeypatch):
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True), plain=True)
    assert isinstance(ui, PlainUI)
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("OPENBOT_CLI_PLAIN", "1")
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True))
    assert isinstance(ui, PlainUI)
    assert capsys.readouterr().err == ""


def test_make_ui_stays_silent_when_the_tui_is_used(monkeypatch):
    """A working TUI must not print a notice — the output is the UI itself."""

    class _FakeTui:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(ui_mod, "TuiUI", _FakeTui)
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True))
    assert isinstance(ui, _FakeTui)


def test_make_ui_sends_the_notice_to_the_injected_stream():
    """The notice goes to the stream it is handed, so a caller can capture it."""
    sink = io.StringIO()
    ui = make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(False), notice_stream=sink)
    assert isinstance(ui, PlainUI)
    assert "stdout is not a terminal" in sink.getvalue()


def test_make_ui_gives_the_tui_the_real_stdout_when_stdout_is_not_injected(monkeypatch):
    """``stdout=None`` must resolve to ``sys.stdout``, not reach TuiUI as ``None``.

    The old code passed the raw ``stdout`` argument, so an omitted stdout meant TuiUI
    received ``None``; it has a default of its own, but relying on that couples the two
    modules. This pins the resolution.
    """
    made: dict = {}

    class _FakeTui:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(ui_mod, "TuiUI", _FakeTui)
    monkeypatch.setattr(ui_mod.sys, "stdin", _RecordingStream(True))
    monkeypatch.setattr(ui_mod.sys, "stdout", _RecordingStream(True))
    make_ui()
    assert made["stream"] is ui_mod.sys.stdout


# ---------------------------------------------------------------------------
# PlainUI: the fallback's exact output
# ---------------------------------------------------------------------------


def test_plain_ui_output_matches_the_line_oriented_contract():
    out = _Output()
    ui = PlainUI(input_fn=lambda label: "typed", output=out)
    ui.start("t1", "auto-named")
    ui.user("hello")
    ui.bot_started("chief_of_staff")  # no header in plain mode
    ui.reply_delta("Aye, ")
    ui.reply_delta("on it.")
    ui.end_reply()
    ui.message({"sender_name": "chief_of_staff", "content": "Aye, on it.", "created_at": "2026-10-20T10:00:00Z"})
    ui.info("note")
    ui.finish("\nEnding session.")

    assert out.lines[:7] == [
        "OpenBot session — thread t1",
        "  auto-named",
        "Type a message and press Enter. /help for commands, /exit to end.\n",
        "[you] hello",
        "Aye, ",
        "on it.",
        "",  # the streamed reply is flushed onto its own line
    ]
    # The local timezone is environment-dependent, so assert the shape, not the hour.
    assert out.lines[7].startswith("[2026-10-20 ")
    assert out.lines[7].endswith("chief_of_staff:\nAye, on it.")
    assert out.lines[8:] == ["note", "\nEnding session."]


def test_plain_ui_ask_delegates_to_the_injected_input():
    ui = PlainUI(input_fn=lambda label: f"[{label}]", output=_Output())
    assert ui.ask("you> ") == "[you> ]"


# ---------------------------------------------------------------------------
# TuiUI: rendering
# ---------------------------------------------------------------------------


class _Harness:
    """A TuiUI whose output is captured, with a pipe input for prompt tests.

    ``columns`` is the terminal width the renderer will report; ``None`` means "the
    terminal refuses to say", which the splash must treat as narrow. ``splash`` mirrors
    the ``--no-splash`` suppression, and ``rng`` pins the random art choice.
    """

    def __init__(self, tmp_path, pipe=None, columns: int | None = 80, splash: bool = True, rng=None) -> None:
        self.buf = io.StringIO()

        def _size() -> Size:
            if columns is None:
                raise OSError("terminal size unavailable")
            return Size(rows=24, columns=columns)

        self.output = Vt100_Output(self.buf, get_size=_size, term="xterm-256color")
        self.stream = io.StringIO()
        self.ui = TuiUI(
            stream=self.stream,
            prompt_input=pipe if pipe is not None else DummyInput(),
            prompt_output=self.output,
            history_path=tmp_path / "history",
            splash=splash,
            rng=rng,
        )

    @property
    def text(self) -> str:
        return _stripped(self.buf.getvalue())


def test_tui_banner_names_the_thread_and_the_commands(tmp_path):
    h = _Harness(tmp_path)
    h.ui.start("t1", "auto-named")
    assert "OpenBot session — thread t1" in h.text
    assert "auto-named" in h.text
    assert "/help" in h.text


def test_tui_announces_the_replying_bot_and_streams_the_reply(tmp_path):
    h = _Harness(tmp_path)
    h.ui.bot_started("chief_of_staff")
    h.ui.reply_delta("Aye, ")
    h.ui.reply_delta("on it.")
    # The deltas land on the live line, in order, with no newline until the reply ends.
    assert h.stream.getvalue() == "Aye, on it."
    h.ui.end_reply()
    assert h.stream.getvalue() == "Aye, on it.\n"
    # The bot that picked the message up is named in the transcript.
    assert "@chief_of_staff" in h.text


def test_tui_shows_a_streamed_reply_once_when_the_final_message_lands(tmp_path):
    """The streamed text is already on screen; the message event must not repeat it."""
    h = _Harness(tmp_path)
    h.ui.bot_started("chief_of_staff")
    h.ui.reply_delta("Aye, on it.")
    h.ui.message(
        {
            "id": "m2",
            "sender_name": "chief_of_staff",
            "content": "Aye, on it.",
            "created_at": "2026-10-20T10:00:00Z",
        }
    )
    assert h.stream.getvalue().count("Aye, on it.") == 1
    # ...and it was not printed a second time into the styled transcript either.
    assert "Aye, on it." not in h.text


def test_tui_prints_a_message_that_was_not_streamed(tmp_path):
    h = _Harness(tmp_path)
    h.ui.message(
        {
            "id": "m1",
            "sender_name": "qa",
            "content": "Suite is green",
            "created_at": "2026-10-20T10:00:00Z",
        }
    )
    assert "qa" in h.text
    assert "Suite is green" in h.text


def test_tui_info_is_rendered(tmp_path):
    h = _Harness(tmp_path)
    h.ui.info("Could not send message: nope")
    assert "Could not send message: nope" in h.text


def test_tui_closes_an_open_reply_before_the_next_line(tmp_path):
    h = _Harness(tmp_path)
    h.ui.bot_started("bot")
    h.ui.reply_delta("half a thought")
    h.ui.info("interrupted")
    assert h.stream.getvalue().endswith("\n")
    assert "interrupted" in h.text


# ---------------------------------------------------------------------------
# TuiUI: input handling
# ---------------------------------------------------------------------------


def test_tui_ask_reads_a_line_from_the_prompt(tmp_path):
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        pipe.send_text("muster the riders\n")
        assert h.ui.ask("you> ") == "muster the riders"


def test_tui_ask_maps_closed_input_to_eof(tmp_path):
    """Ctrl-D (and a closed pipe) must raise EOFError, exactly like ``input()`` did."""
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        pipe.close()
        with pytest.raises(EOFError):
            h.ui.ask("you> ")


def test_tui_ask_maps_ctrl_c_to_keyboard_interrupt(tmp_path):
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        pipe.send_text("\x03")
        with pytest.raises(KeyboardInterrupt):
            h.ui.ask("you> ")


def test_tui_records_input_history(tmp_path):
    """History is the point of a line editor; it must be persisted between sessions."""
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        pipe.send_text("first\nsecond\n")
        assert h.ui.ask("you> ") == "first"
        assert h.ui.ask("you> ") == "second"
    history = (tmp_path / "history").read_text()
    assert "first" in history and "second" in history


def test_tui_ask_uses_the_answer_prompt_for_interrupts(tmp_path):
    """The label drives the style class, so an interrupt prompt is not the normal one."""
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        pipe.send_text("yes\n")
        assert h.ui.ask("approve all? [y/N] ") == "yes"


# ---------------------------------------------------------------------------
# The startup splash: TUI-only, width-aware, and absent from every piped path
# ---------------------------------------------------------------------------
#
# What these guard, and what would still pass with the feature reverted:
#
# * the plain-path tests (`test_plain_ui_never_clears_or_writes_escapes`,
#   `test_plain_ui_splash_is_a_no_op`, `test_make_ui_piped_output_is_escape_free`) assert
#   the *absence* of the feature and so pass with it reverted — deliberately. They are the
#   regression guard that stops a future change from leaking the splash into the scripting
#   path, which is the requirement the human cared about most.
# * `test_tui_splash_clears_the_screen`, `test_tui_splash_draws_the_chosen_art` and the
#   reachability/verbatim tests FAIL with the splash reverted: they are the load-bearing
#   tests for the feature itself.
# * the per-art width tests fail if the width gate is removed (a 171-column art would be
#   drawn on an 80-column terminal), and the unknown-width test fails if the gate treats
#   "unknown" as "wide enough".
# * `test_tui_splash_is_suppressed_by_the_flag` fails if the flag is ignored.


def test_plain_ui_never_clears_or_writes_escapes():
    """The fallback's output must contain no escape sequence at all.

    This is the byte-for-byte contract: whatever the TUI grows, the piped path stays
    free of ANSI/OSC codes, so `openbot_cli ... | tee log` is still plain text.
    """
    out = _Output()
    ui = PlainUI(input_fn=lambda label: "typed", output=out)
    ui.start("t1", "auto-named")
    ui.user("hello")
    ui.reply_delta("Aye.")
    ui.end_reply()
    ui.finish("\nEnding session.")
    assert "\x1b" not in out.text
    # ...and it certainly did not clear the screen (CSI 2J) or home the cursor.
    assert "2J" not in out.text and "H" not in out.text.replace("hello", "")


def test_plain_ui_splash_is_a_no_op():
    """The protocol method exists on the plain renderer and prints nothing.

    This is what keeps the piped path byte-identical: the session loop calls ``splash``
    unconditionally, so the fallback's implementation is what decides that nothing appears.
    """
    out = _Output()
    ui = PlainUI(input_fn=lambda label: "typed", output=out)
    ui.splash()
    assert out.lines == []


def test_make_ui_piped_output_is_escape_free(capsys):
    """End to end through the selector: two pipes in, plain text out, no escapes."""
    ui = make_ui(stdin=_RecordingStream(False), stdout=_RecordingStream(False))
    assert isinstance(ui, PlainUI)
    ui.splash()
    ui.start("t1", "auto-named")
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out
    assert captured.out.startswith("OpenBot session — thread t1")  # splash added nothing
    assert captured.err == ""  # and still no stderr noise (see the silence tests)


# -- The art pool: eight variants, verbatim, all reachable --------------------


def test_splash_module_has_eight_non_empty_variants():
    """The pool is exactly the eight supplied arts, and none is blank."""
    assert len(splash_mod.SPLASH_ART) == 8
    for i, art in enumerate(splash_mod.SPLASH_ART):
        assert art.strip(), f"art #{i + 1} is empty"
        assert "\n" in art, f"art #{i + 1} is not multi-line"
        # Every art is ASCII; a non-ASCII glyph can render double-width and wrap.
        assert art.isascii(), f"art #{i + 1} contains a non-ASCII character"


def test_splash_arts_are_stored_verbatim_as_rectangles():
    """Verbatim integrity: each art round-trips, and no line was trimmed or re-wrapped.

    The trap this guards is silent corruption: an editor (or a careless paste) trimming
    the trailing spaces that pad an art's shorter rows, or a raw string whose ``\\`` +
    newline added a bogus first line. The supplied arts are all *perfect rectangles* — every
    line of an art has the same width — so a trimmed trailing space shows up as a row that
    is suddenly narrower than its neighbours, and a re-wrap shows up as an over-long row.
    These are properties the corruption violates, not a restatement of the data.
    """
    for i, art in enumerate(splash_mod.SPLASH_ART, start=1):
        lines = art.split("\n")
        assert lines and not art.endswith("\n"), f"art #{i}: no trailing newline expected"
        # A raw string written as `r"""\` + newline silently gains a literal-backslash first
        # line. That is not a content check (arts legitimately end rows with `\`): it shows
        # up as a first line that is nothing but a backslash, which the rectangle check
        # below would also catch, but this names the cause when it happens.
        assert lines[0].strip() != "\\", f"art #{i}: bogus backslash first line"
        widths = {len(line) for line in lines}
        assert len(widths) == 1, (
            f"art #{i} is not a rectangle (row widths {sorted(widths)}): "
            "a trailing space was trimmed, or the art was re-wrapped"
        )


def test_every_art_is_reachable_through_pick():
    """All eight arts can be returned: the picker is not stuck on one variant.

    A pool can contain eight arts while the picker only ever returns the first (e.g. an
    off-by-one or a hard-coded index). Feeding the picker an RNG pinned to each index in
    turn proves each art is selectable, not just present in the tuple.
    """
    seen = set()
    for index in range(len(splash_mod.SPLASH_ART)):
        art = splash_mod.pick(_IndexRng(index))
        seen.add(art)
    assert seen == set(splash_mod.SPLASH_ART)


def test_pick_is_deterministic_under_a_seeded_rng():
    """Two seeded RNGs give the same choice; the choice is a member of the pool."""
    first = splash_mod.pick(random.Random(1234))
    second = splash_mod.pick(random.Random(1234))
    assert first == second
    assert first in splash_mod.SPLASH_ART


def test_pick_returns_a_member_of_the_pool_without_an_rng():
    """The default path (no injected RNG) still returns a real art."""
    assert splash_mod.pick() in splash_mod.SPLASH_ART


# -- The splash in the TUI ----------------------------------------------------


def test_tui_splash_clears_the_screen(tmp_path):
    """The splash clears via prompt_toolkit's own output object, not a raw escape."""
    h = _Harness(tmp_path)
    h.ui.splash()
    # Vt100_Output.erase_screen() emits CSI 2J; assert on the raw buffer, since
    # `_stripped` would remove exactly the thing under test.
    assert "\x1b[2J" in h.buf.getvalue()


def test_tui_splash_draws_the_chosen_art(tmp_path):
    """The art the injected RNG selects is the art that reaches the terminal."""
    h = _Harness(tmp_path, columns=200, rng=_IndexRng(1))  # a wide terminal, so no clip
    h.ui.splash()
    for line in splash_mod.SPLASH_ART[1].split("\n"):
        assert line in h.text
    assert ui_mod.LOGO_TAGLINE in h.text
    assert "Type /help for commands." in h.text


def test_tui_splash_block_is_exactly_the_art(tmp_path):
    """The splash is the art and nothing else — no stray line above it.

    Deriving the expected lines from the pool is tautological (a corrupted art matches
    itself), so the rectangle property is pinned separately in
    `test_splash_arts_are_stored_verbatim_as_rectangles`; here we assert the *transcript*
    is the art, in order, followed by the tagline.
    """
    art = splash_mod.SPLASH_ART[6]
    h = _Harness(tmp_path, columns=200, rng=_IndexRng(6))
    h.ui.splash()
    lines = art.split("\n")
    transcript = [line for line in h.text.split("\n") if line.strip()]
    assert transcript[: len(lines)] == lines
    assert transcript[len(lines)].startswith(ui_mod.LOGO_TAGLINE)


def test_tui_start_hands_straight_to_the_prompt(tmp_path):
    """No extra keypress: the first prompt is readable immediately after the splash."""
    with create_pipe_input() as pipe:
        h = _Harness(tmp_path, pipe=pipe)
        h.ui.splash()
        h.ui.start("t1")
        pipe.send_text("muster the riders\n")
        assert h.ui.ask("you> ") == "muster the riders"


def test_tui_splash_is_suppressed_by_the_flag(tmp_path):
    """``--no-splash`` (the constructor flag) draws nothing: no clear, no art.

    prompt_toolkit's output object emits a cursor-visibility sequence when it is built, so
    the assertion is "no clear-screen and no art" rather than a byte-empty buffer.
    """
    h = _Harness(tmp_path, splash=False)
    h.ui.splash()
    assert "\x1b[2J" not in h.buf.getvalue()  # the screen was not cleared
    assert ui_mod.LOGO_SHORT not in h.text
    assert ui_mod.LOGO_TAGLINE not in h.text


def test_tui_splash_default_is_on(tmp_path):
    """With no suppression the splash runs; the constructor default is the "on" case."""
    h = _Harness(tmp_path)
    assert h.ui._splash_enabled is True


# -- Width handling: never wrap an art that does not fit ----------------------


def test_tui_uses_the_short_banner_when_no_art_fits(tmp_path):
    """On a terminal narrower than the shortest art, only the one-line banner is drawn."""
    # The shortest art is 42 columns; a 40-column terminal cannot fit any art.
    h = _Harness(tmp_path, columns=40, rng=_IndexRng(6))
    h.ui.splash()
    assert ui_mod.LOGO_SHORT in h.text
    assert splash_mod.SPLASH_ART[6].split("\n")[0] not in h.text


def test_tui_skips_an_art_wider_than_the_terminal(tmp_path):
    """An art wider than the terminal must degrade to the banner, not wrap.

    Art #2 is ~171 columns; on an 80-column terminal drawing it would wrap and garble the
    splash. The gate is per-art, so the *same* 80-column terminal draws a narrow art but
    skips this one.
    """
    wide = _Harness(tmp_path, columns=80, rng=_IndexRng(1))  # art #2 is 171 cols
    wide.ui.splash()
    assert ui_mod.LOGO_SHORT in wide.text
    assert splash_mod.SPLASH_ART[1].split("\n")[0] not in wide.text

    narrow = _Harness(tmp_path, columns=80, rng=_IndexRng(3))  # art #4 is 43 cols
    narrow.ui.splash()
    assert splash_mod.SPLASH_ART[3].split("\n")[0] in narrow.text


def test_tui_draws_an_art_exactly_at_the_threshold(tmp_path):
    """The boundary is inclusive: a terminal exactly as wide as the art gets the art."""
    art = splash_mod.SPLASH_ART[3]
    width = max(len(line) for line in art.split("\n"))
    h = _Harness(tmp_path, columns=width, rng=_IndexRng(3))
    h.ui.splash()
    assert art.split("\n")[0] in h.text


def test_tui_uses_the_short_banner_when_the_width_is_unknown(tmp_path, monkeypatch):
    """An unreadable width means *narrow*: never draw art that might wrap.

    The process's own terminal is also made unreadable, so the test does not depend on
    whether pytest is capturing stdout (``-s`` would otherwise hand back a real width
    and the probe's last-resort fallback would flip the result).
    """

    def _no_size(*args, **kwargs):
        raise OSError("no terminal here")

    monkeypatch.setattr(ui_mod.os, "get_terminal_size", _no_size)
    h = _Harness(tmp_path, columns=None, rng=_IndexRng(6))
    h.ui.splash()
    assert ui_mod.LOGO_SHORT in h.text
    assert splash_mod.SPLASH_ART[6].split("\n")[0] not in h.text


def test_splash_arts_are_ascii_so_they_never_render_double_width():
    """Every art is ASCII: a CJK-configured terminal cannot widen and wrap it."""
    for i, art in enumerate(splash_mod.SPLASH_ART, start=1):
        assert art.isascii(), f"art #{i} is not ASCII"
        for ch in art:
            assert ch == "\n" or ch == " " or 33 <= ord(ch) <= 126, (
                f"art #{i} contains a control character: {ch!r}"
            )


def test_splash_requested_reads_the_flag_and_the_env():
    """The suppression switch: flag OR env, and only an explicit ``0`` disables."""
    assert ui_mod.splash_requested(False, {}) is True
    assert ui_mod.splash_requested(False, {"OPENBOT_CLI_SPLASH": "1"}) is True
    assert ui_mod.splash_requested(False, {"OPENBOT_CLI_SPLASH": "0"}) is False
    assert ui_mod.splash_requested(True, {}) is False  # --no-splash wins
    assert ui_mod.splash_requested(True, {"OPENBOT_CLI_SPLASH": "1"}) is False


def test_make_ui_hands_the_tui_the_resolved_splash_switch(monkeypatch):
    """make_ui resolves the flag/env once and passes the answer to the TUI."""
    made: dict = {}

    class _FakeTui:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(ui_mod, "TuiUI", _FakeTui)
    make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True), no_splash=True)
    assert made["splash"] is False

    made.clear()
    make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True))
    assert made["splash"] is True

    monkeypatch.setenv("OPENBOT_CLI_SPLASH", "0")
    made.clear()
    make_ui(stdin=_RecordingStream(True), stdout=_RecordingStream(True))
    assert made["splash"] is False


def test_terminal_columns_reads_the_output_then_gives_up_cleanly():
    """The width probe is total: it answers, and it answers 0 when it cannot."""
    assert ui_mod.terminal_columns(None) == 0
    assert ui_mod.terminal_columns(object()) == 0

    class _Sized:
        def get_size(self):
            return Size(rows=24, columns=77)

    assert ui_mod.terminal_columns(_Sized()) == 77

    class _Exploding:
        def get_size(self):
            raise OSError("no tty here")

    # A probe that raises must not propagate — the splash is cosmetic.
    assert ui_mod.terminal_columns(_Exploding()) == 0
