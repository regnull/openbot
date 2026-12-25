"""Tests for the managed rich terminal screen and its session integration.

The layout/state tests drive the real ``prompt_toolkit`` application through a pipe
input and a ``Vt100_Output`` over ``StringIO`` — no terminal needed.  They assert the
things a screenshot cannot pin: one persistent header/transcript/footer, tool calls
paired with results, no duplicate final messages, run-scoped streams, and shutdown on
every session exit path.
"""

from __future__ import annotations

import io
from typing import Any

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.defaults import DummyInput
from prompt_toolkit.output.vt100 import Vt100_Output

from openbot_cli.rich import RICH_STYLE, RichScreen, RichTuiUI, tool_label
from openbot_cli.state import Activity, HeaderState


class _Size:
    def __init__(self, rows: int = 24, columns: int = 80) -> None:
        self.rows = rows
        self.columns = columns

    def __call__(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)


class _Screen:
    """A RichScreen with controlled terminal size and captured output."""

    def __init__(
        self,
        *,
        rows: int = 24,
        columns: int = 80,
        pipe: Any = None,
        history: Any = None,
        splash: str | None = None,
    ) -> None:
        self.buf = io.StringIO()
        self.size = _Size(rows, columns)
        self.output = Vt100_Output(self.buf, get_size=self.size, term="xterm-256color")
        self.stream = io.StringIO()
        self.screen = RichScreen(
            stream=self.stream,
            prompt_input=pipe if pipe is not None else DummyInput(),
            prompt_output=self.output,
            history=history,
            splash_art=splash,
            splash_tagline="OpenBot Terminal Client v1" if splash else "",
        )
        self.screen.set_header(
            HeaderState(
                thread_id="t1",
                title="A useful title",
                default_bot_handle="chief_of_staff",
                working_directory="/tmp/work",
            )
        )

    @property
    def text(self) -> str:
        return self.buf.getvalue()

    def rows_at(self, width: int | None = None) -> list[list[tuple[str, str]]]:
        return self.screen._rows_for_width(width or self.size.columns)

    def fragments(self, width: int | None = None) -> str:
        return "".join(fragment for row in self.rows_at(width) for _style, fragment in row)


def test_tool_label_is_compact_and_bounded():
    assert tool_label("run_shell", {"command": "pytest -q"}) == '$ run_shell({"command": "pytest -q"})'
    assert tool_label("read_file", None) == "$ read_file()"
    long = "x" * 500
    assert len(tool_label("search", {"query": long})) < 200


def test_header_keeps_usage_when_a_thread_fetch_updates_it():
    s = _Screen()
    s.screen.update_usage(
        {
            "model_calls": 2,
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "cost_usd": 0.125,
        }
    )
    s.screen.header_from_detail(
        {
            "id": "t1",
            "title": "renamed",
            "default_bot_handle": "gauss",
            "participants": [{"handle": "gauss", "actor_id": "a1", "kind": "bot", "name": "Gauss"}],
            "working_directory": "/work",
        }
    )
    header = s.screen._header
    assert header.title == "renamed"
    assert header.default_bot_handle == "gauss"
    assert header.participant_list == "@gauss"
    assert header.cwd == "/work"
    assert header.usage == {"model_calls": 2, "prompt_tokens": 120, "completion_tokens": 45, "cost_usd": 0.125}
    assert header.usage_loaded is True


def test_header_rendering_shows_real_zero_and_loading_dash_distinctly():
    s = _Screen()
    rendered = " ".join(fragment for row in s.screen._header_rows(120, 3) for _style, fragment in row)
    assert "calls —" in rendered  # never fetched: loading, not a plausible zero
    assert "$—" in rendered

    s.screen.update_usage({"model_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0})
    rendered = " ".join(fragment for row in s.screen._header_rows(120, 3) for _style, fragment in row)
    assert "calls 0" in rendered
    assert "$0.0000" in rendered


def test_tool_call_and_result_pair_into_one_compact_row_with_status():
    s = _Screen()
    s.screen.add_tool("r1", "read_file", {"path": "README.md"}, tool_call_id="c1", status="running")
    s.screen.add_tool(
        "r1",
        "read_file",
        tool_call_id="c1",
        status="success",
        content="# OpenBot\n",
    )
    rows = s.rows_at()
    text = "\n".join("".join(fragment for _style, fragment in row) for row in rows)
    assert text.count("$ read_file") == 1
    assert "README.md" in text
    assert "✓" in text
    assert "…" not in text
    assert "OpenBot" in text  # tool results are wrapped literally, not parsed as Markdown
    assert RICH_STYLE  # style table is present

    s.screen.add_tool(
        "r1", "run_shell", tool_call_id="c2", status="error", content="boom"
    )
    text = s.fragments()
    assert "$ run_shell()" in text
    assert "✗" in text
    assert "boom" in text


def test_tool_labels_are_clipped_to_the_terminal_width():
    s = _Screen(columns=24)
    s.screen.add_tool("r1", "search", {"query": "x" * 200}, tool_call_id="c1")
    row = s.rows_at(24)[0]
    line = "".join(fragment for _style, fragment in row)
    assert line.startswith("  $ search(")
    assert line.endswith("…")
    assert len(line) <= 24
    assert "x" * 40 not in line


def test_tool_result_without_a_call_still_renders():
    s = _Screen()
    s.screen.add_tool("r1", "search", {"q": "x"}, tool_call_id="orphan", status="success", content="ok")
    assert "$ search" in s.fragments()
    assert "ok" in s.fragments()


def test_streams_are_scoped_by_run_and_final_messages_do_not_duplicate():
    s = _Screen()
    s.screen.start_run("r1", "alpha")
    s.screen.start_run("r2", "beta")
    s.screen.append_delta("hello from alpha", "r1")
    s.screen.append_delta("hello from beta", "r2")
    s.screen.add_message(
        {"id": "m1", "run_id": "r1", "sender_name": "alpha", "content": "hello from alpha"}
    )
    s.screen.add_message(
        {"id": "m2", "run_id": "r2", "sender_name": "beta", "content": "hello from beta"}
    )
    text = s.fragments()
    assert text.count("hello from alpha") == 1
    assert text.count("hello from beta") == 1
    assert "@alpha" in text and "@beta" in text


def test_final_message_with_no_matching_stream_is_appended_once():
    s = _Screen()
    message = {"id": "m1", "sender_name": "alpha", "content": "standalone"}
    s.screen.add_message(message)
    s.screen.add_message(message)
    assert s.fragments().count("standalone") == 1


def test_history_seeding_is_idempotent_and_does_not_erase_live_stream():
    s = _Screen()
    detail = {
        "id": "t1",
        "title": "seeded",
        "participants": [{"handle": "alpha", "actor_id": "a1", "kind": "bot", "name": "Alpha"}],
        "messages": [
            {"id": "m0", "sender_kind": "human", "sender_name": "you", "content": "hi"},
            {"id": "m1", "sender_name": "alpha", "content": "hello"},
        ],
    }
    s.screen.header_from_detail(detail)
    s.screen.history_message(detail["messages"][0])
    s.screen.history_message(detail["messages"][1])
    s.screen.header_from_detail(detail)
    s.screen.history_message(detail["messages"][0])
    s.screen.history_message(detail["messages"][1])
    assert s.fragments().count("hi") == 1
    assert s.fragments().count("hello") == 1
    s.screen.start_run("r1", "alpha")
    s.screen.append_delta("streaming", "r1")
    assert "streaming" in s.fragments()


def test_footer_shows_activity_thread_and_disconnection():
    s = _Screen()
    s.screen.set_activity(Activity.responding("reviewer", tool="run_shell"))
    rendered = " ".join(fragment for row in s.screen._footer_rows(120, 1) for _style, fragment in row)
    assert "@reviewer is using run_shell" in rendered
    assert "thread t1" in rendered

    s.screen.set_connected(False)
    rendered = " ".join(fragment for row in s.screen._footer_rows(120, 1) for _style, fragment in row)
    assert "disconnected" in rendered
    assert "@reviewer is using run_shell" in rendered


def test_scroll_sticks_to_bottom_until_the_user_scrolls_up():
    s = _Screen(rows=10, columns=60)
    for i in range(40):
        s.screen.add_info(f"line {i}")
    rows = s.screen._transcript_rows(60, 5)
    assert len(rows) > 5
    assert s.screen._stick is True
    assert s.screen._scroll_y == len(rows) - 5

    s.screen.scroll_up(3)
    assert s.screen._stick is False
    assert s.screen._scroll_y == len(rows) - 5 - 3
    s.screen.add_info("a new line")
    s.screen._transcript_rows(60, 5)
    assert s.screen._stick is False  # does not yank the reader back down

    s.screen.scroll_to_bottom()
    assert s.screen._stick is True


def test_managed_application_starts_accepts_input_and_closes():
    with create_pipe_input() as pipe:
        s = _Screen(pipe=pipe)
        s.screen.start_run("r1", "gauss")
        s.screen.append_delta("**hello**", "r1")
        s.screen.ensure_started()
        try:
            pipe.send_text("muster the riders\n")
            assert s.screen.ask("you> ") == "muster the riders"
            pipe.send_text("second line\n")
            assert s.screen.ask("you> ") == "second line"
            # The frame really was rendered through the managed application.
            assert "hello" in s.text
        finally:
            s.screen.close()
        assert s.screen._finished is True
        assert s.screen._app_thread is not None
        assert not s.screen._app_thread.is_alive()


def test_composer_prompt_label_changes_for_questions_and_approvals():
    s = _Screen()
    s.screen.set_label("you> ")
    assert s.screen._prompt_fragments() == [("class:prompt", "you> ")]
    s.screen.set_label("answer> ")
    assert s.screen._prompt_fragments() == [("class:prompt.answer", "answer> ")]
    assert s.screen._footer.activity.kind == "approval"
    s.screen.set_label("approve all? [y/N] ")
    assert s.screen._prompt_fragments() == [("class:prompt.answer", "approve all? [y/N] ")]


def test_finish_is_idempotent_and_prints_to_the_normal_stream():
    with create_pipe_input() as pipe:
        s = _Screen(pipe=pipe)
        s.screen.ensure_started()
        s.screen.finish("\nEnding session.")
        first = s.stream.getvalue()
        s.screen.finish("again")
        assert s.stream.getvalue() == first
        assert "Ending session." in first


def test_ask_returns_submitted_lines_in_order():
    s = _Screen()
    s.screen._input_queue.put("first")
    s.screen._input_queue.put("second")
    assert s.screen.ask("you> ") == "first"
    assert s.screen.ask("you> ") == "second"


def test_ask_raises_a_queued_interrupt():
    s = _Screen()
    s.screen._input_queue.put(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        s.screen.ask("you> ")


def test_ctrl_c_at_a_prompt_is_queued_and_ask_consumes_it(monkeypatch):
    """At a prompt Ctrl-C is a terminal event for ask(), not a process signal."""
    s = _Screen()
    main: list[str] = []
    monkeypatch.setattr(s.screen, "_interrupt_main", lambda: main.append("interrupted"))
    s.screen._at_prompt = True
    s.screen._interrupt_from_terminal()
    with pytest.raises(KeyboardInterrupt):
        s.screen.ask("you> ")
    assert main == []
    assert s.screen._at_prompt is False


def test_ctrl_c_routing_does_not_leak_into_the_next_prompt(monkeypatch):
    """Ctrl-C while watching must not queue a sentinel for the next prompt.

    The managed binding's decision is tested directly because it is the real
    routing method; the key binding itself is just a thin wrapper around it.
    """
    s = _Screen()
    main: list[str] = []
    monkeypatch.setattr(s.screen, "_interrupt_main", lambda: main.append("interrupted"))

    s.screen.turn_active(True)
    s.screen._interrupt_from_terminal()
    assert main == ["interrupted"]
    assert s.screen._input_queue.empty()  # no stale queued Ctrl-C

    s.screen.turn_active(False)
    s.screen._at_prompt = True
    s.screen._interrupt_from_terminal()
    with pytest.raises(KeyboardInterrupt):
        s.screen.ask("you> ")
    assert main == ["interrupted"]


def _real_buffer(text: str, cursor: int | None = None) -> Any:
    """A real ``prompt_toolkit`` Buffer, positioned like a composer.

    A hand-written fake is exactly what let the forward-delete bug through: it
    modelled ``delete()`` as backspace, so a no-op at end of line looked like a
    successful edit. Only the real Buffer pins the semantics.
    """
    from prompt_toolkit.buffer import Buffer

    buffer = Buffer()
    buffer.insert_text(text)  # leaves the cursor at the end, as typing does
    if cursor is not None:
        buffer.cursor_position = cursor
    return buffer


def _eof_event(buffer: Any) -> Any:
    return type("E", (), {"current_buffer": buffer})()


def test_ctrl_d_deletes_a_character_at_end_of_line():
    """Ctrl-D right after typing must really remove a character.

    The composer's normal state is "cursor at end of line", where the buffer's
    forward ``delete()`` removes nothing — the bug this pins. Driving a real
    Buffer means the regression cannot hide behind a lenient fake again.
    """
    s = _Screen()
    s.screen._at_prompt = True
    buffer = _real_buffer("abc")
    assert buffer.cursor_position == 3  # as after typing "abc"
    s.screen._eof_from_terminal(_eof_event(buffer))
    assert buffer.text == "ab"
    assert buffer.cursor_position == 2
    assert s.screen._input_queue.empty()


def test_ctrl_d_mid_line_deletes_the_character_under_the_cursor():
    """Readline semantics: mid-line Ctrl-D removes forward, not backwards."""
    s = _Screen()
    s.screen._at_prompt = True
    buffer = _real_buffer("abc", cursor=1)
    s.screen._eof_from_terminal(_eof_event(buffer))
    assert buffer.text == "ac"


def test_ctrl_d_edits_during_a_turn_and_only_ends_an_empty_prompt():
    """Ctrl-D during a turn must not end the next prompt.

    It keeps its readline meaning while editing (delete one character), and an
    empty-composer Ctrl-D is only a terminal event when a prompt can consume it.
    """
    s = _Screen()
    buffer = _real_buffer("abc")

    s.screen.turn_active(True)
    s.screen._eof_from_terminal(_eof_event(buffer))
    assert buffer.text == "ab"
    assert s.screen._input_queue.empty()

    empty = _real_buffer("")
    s.screen._eof_from_terminal(_eof_event(empty))
    assert s.screen._input_queue.empty()  # no stale EOF

    s.screen.turn_active(False)
    s.screen._at_prompt = True
    s.screen._eof_from_terminal(_eof_event(empty))
    with pytest.raises(EOFError):
        s.screen.ask("you> ")


def test_history_without_server_ids_is_deduplicated_on_reseed():
    """Reconnects re-seed the latest window; no-ID rows must not multiply."""
    s = _Screen()
    message = {
        "sender_kind": "human",
        "sender_name": "you",
        "content": "same text",
        "created_at": "2026-12-24T10:00:00Z",
    }
    s.screen.history_message(message)
    s.screen.history_message(dict(message))
    first = s.fragments()
    # A genuinely different message can repeat the same text at another time.
    s.screen.history_message({**message, "created_at": "2026-12-24T10:01:00Z"})
    assert first.count("same text") == 1
    assert s.fragments().count("same text") == 2


def test_rich_tui_is_lazy_and_plain_never_imports_it():
    import subprocess
    import sys

    code = (
        "import sys; "
        "from openbot_cli.ui import PlainUI, make_ui; "
        "PlainUI(); "
        "make_ui(plain=True); "
        "print('openbot_cli.rich' in sys.modules)"
    )
    out = subprocess.check_output([sys.executable, "-c", code], text=True)
    assert out.strip() == "False"


def test_close_immediately_after_start_wins_the_startup_race():
    """A caller may exit during startup without leaving the app loop running."""
    with create_pipe_input() as pipe:
        s = _Screen(pipe=pipe)
        s.screen.ensure_started()
        s.screen.close()
        assert s.screen._app.is_running is False
        assert s.screen._app_thread is not None
        assert not s.screen._app_thread.is_alive()


def test_close_reports_no_unhandled_loop_error_on_the_normal_path():
    """Closing a running app must not schedule an ``exit()`` that raises.

    ``app.exit()`` raises "Return value already set" once the run future has
    resolved, and with a live loop the call is only *scheduled* — so the
    exception lands inside the loop callback, past any caller-side ``try``, and
    asyncio's default handler prints a traceback on the ordinary exit path
    (``/exit`` or Ctrl-D at the prompt).  A recording exception handler makes
    that deterministic: it must stay empty across the whole close.
    """
    with create_pipe_input() as pipe:
        s = _Screen(pipe=pipe)
        s.screen.ensure_started()
        app = s.screen._app
        assert app.is_running is True

        loop = app.loop
        reported: list[dict[str, Any]] = []
        loop.set_exception_handler(lambda _loop, context: reported.append(context))

        s.screen.close()
        # The app thread owns the loop; it has drained its callbacks by the time
        # close() returns (the thread is joined inside), so a scheduled exit
        # that raised would already be recorded.
        assert reported == [], f"close() leaked an unhandled loop error: {reported}"
        assert s.screen._app_thread is not None
        assert not s.screen._app_thread.is_alive()


def test_close_before_pre_run_does_not_leave_a_live_application(monkeypatch):
    """A close() that arrives before startup finishes must still stop the app.

    ``close()`` used to return as soon as it had signalled, but ``app.exit()``
    cannot work before prompt_toolkit has created its run future, and the
    application then started anyway and sat in its run loop forever. Here the
    application is held at the very door of ``run()`` while ``close()`` is
    called, so the flag has to be honoured from inside startup.
    """
    import threading

    from prompt_toolkit.application import Application

    real_run = Application.run
    entered = threading.Event()
    gate = threading.Event()

    def _gated_run(self, *args, **kwargs):
        entered.set()
        assert gate.wait(5.0)  # released by the timer below, never by run()
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(Application, "run", _gated_run)

    with create_pipe_input() as pipe:
        s = _Screen(pipe=pipe)
        thread = threading.Thread(target=s.screen._run_app, name="openbot-cli-ui", daemon=True)
        s.screen._app_thread = thread
        thread.start()
        assert entered.wait(5.0)

        # close() while the application has not reached pre_run yet.
        threading.Timer(0.2, gate.set).start()
        s.screen.close()

        assert not thread.is_alive(), "the application thread survived close()"
        assert s.screen._app.is_running is False

        # Double close is safe and cannot resurrect anything.
        s.screen.close()
        assert not thread.is_alive()
        assert s.screen._app.is_running is False


def test_finished_rich_app_does_not_capture_later_prompt_toolkit_output(tmp_path):
    """A stopped managed app must not stay in prompt_toolkit's default AppSession.

    ``Application.run()`` records itself in the active AppSession. Our managed
    app runs on a background thread, so if it used the process-wide default
    session, its stopped Application would remain globally "current" and later
    ``print_formatted_text`` calls (for example, the inline renderer) would be
    diverted into a dead event loop. The private app session prevents that
    leak; this test pins it directly.
    """
    from prompt_toolkit.application.current import get_app_or_none, get_app_session

    with create_pipe_input() as pipe:
        output = Vt100_Output(io.StringIO(), get_size=_Size(24, 90), term="xterm-256color")
        ui = RichTuiUI(
            stream=io.StringIO(),
            prompt_input=pipe,
            prompt_output=output,
            history_path=tmp_path / "history",
            splash=False,
        )
        ui.start("t1", "Thread title")
        ui.close()
        assert ui._screen._app.is_running is False

    assert get_app_or_none() is None
    assert get_app_session().app is None


def test_rich_tui_delegates_header_and_stream_hooks(tmp_path):
    with create_pipe_input() as pipe:
        output = Vt100_Output(io.StringIO(), get_size=_Size(24, 90), term="xterm-256color")
        ui = RichTuiUI(
            stream=io.StringIO(),
            prompt_input=pipe,
            prompt_output=output,
            history_path=tmp_path / "history",
            splash=False,
        )
        ui.start("t1", "Thread title")
        ui.thread_state(
            {
                "id": "t1",
                "title": "Thread title",
                "participants": [{"handle": "gauss", "actor_id": "a1", "kind": "bot", "name": "Gauss"}],
                "messages": [{"id": "h1", "sender_kind": "human", "sender_name": "you", "content": "hi"}],
            }
        )
        ui.usage({"model_calls": 1, "prompt_tokens": 3, "completion_tokens": 2, "cost_usd": 0.01})
        ui.run_started("r1", "gauss")
        ui.run_delta("r1", "a **bold** word")
        ui.run_tool("r1", "run_shell", {"cmd": "ls"}, tool_call_id="c1", status="running")
        ui.run_tool("r1", "run_shell", tool_call_id="c1", status="success", content="ok")
        ui.run_finished("r1", "completed")
        ui.message(
            {"id": "m1", "run_id": "r1", "sender_name": "gauss", "content": "a **bold** word"}
        )
        ui.finish("\nEnding session.")
        text = "".join(
            fragment
            for row in ui._screen._rows_for_width(90)
            for _style, fragment in row
        )
        header_text = " ".join(
            fragment for row in ui._screen._header_rows(90, 3) for _style, fragment in row
        )
        assert "Thread title" in header_text
        assert "@gauss" in header_text
        assert "a bold word" in text
        assert "$ run_shell" in text
        assert "✓" in text
        assert "Ending session." in ui._stream.getvalue()
        assert ui._screen._footer.activity.detail  # final state settled
