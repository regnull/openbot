"""The managed full-screen terminal interface.

This is the production interactive renderer, used by :func:`openbot_cli.ui.make_ui`
when both streams are a terminal. It mirrors the useful structure of the Electron
thread screen rather than a scrolling line of text:

* a persistent header (thread title, participants, cwd, usage);
* a scrollable Markdown transcript (the main area, following new output unless the
  person has scrolled back);
* an editable composer with the same history file as the inline TUI;
* an always-visible activity/connection footer.

The managed screen is one ``prompt_toolkit`` :class:`~prompt_toolkit.Application`.
The application runs on a daemon thread and owns the composer; the session loop
continues to run on the main thread and feeds it state through thread-safe methods.
Input submitted in the composer is put on a queue, so there is exactly one input
source and never a competing ``PromptSession``.

The inline renderer in :mod:`openbot_cli.ui` remains intentionally intact. It is the
compatibility and unit-test path (and the implementation used when a caller asks
for ``TuiUI(rich=False)``). Plain output is a different renderer again and never
imports this module.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from openbot_cli import __version__
from openbot_cli.markdown import (
    RenderedBlock,
    Row,
    StreamMarkdown,
    char_width,
    render_markdown,
    text_width,
    wrap_blocks,
)
from openbot_cli.state import Activity, FooterStatus, HeaderState

# Style names used by markdown.py, resolved for the managed screen. Named ANSI
# colours follow the terminal's theme; semantic styles (bold/italic/reverse) do
# not assume a particular palette.
RICH_STYLE = {
    "header.title": "bold",
    "header.meta": "ansibrightblack",
    "header.rule": "ansibrightblack",
    "header.value": "bold",
    "transcript": "",
    "user": "bold ansicyan",
    "user.body": "",
    "bot.header": "bold ansigreen",
    "bot.sender": "ansibrightblack",
    "info": "ansibrightblack",
    "error": "ansired",
    "prompt": "bold ansicyan",
    "prompt.answer": "bold ansimagenta",
    "composer": "",
    "footer": "reverse",
    "footer.activity": "bold",
    "footer.key": "ansibrightblack",
    "md.heading": "bold",
    "md.heading.mark": "ansibrightblack",
    "md.bold": "bold",
    "md.italic": "italic",
    "md.strike": "strike",
    "md.code": "reverse",
    "md.codeblock": "",
    "md.codefence": "ansibrightblack",
    "md.quote": "italic",
    "md.quote.mark": "ansibrightblack",
    "md.list.mark": "ansicyan",
    "md.link": "underline ansicyan",
    "md.link.url": "ansibrightblack",
    "md.rule": "ansibrightblack",
}

#: The useful, non-scrolling part of the footer. Activity is prepended by the
#: state projection, so a narrow terminal always keeps the exit/help hint when
#: possible rather than letting a long bot name push it off-screen.
FOOTER_HINT = "Enter send · PgUp/PgDn scroll · Ctrl-C interrupt · /help"

#: Opening status shown while the first thread fetch is in flight. The footer
#: must say something useful before the session has seeded its state.
CONNECTING_DETAIL = "connecting"


def tool_label(name: str, args: Any = None) -> str:
    """The compact ``$ name(args)`` line Electron shows for a tool call.

    Argument values come from the server verbatim; only the display is
    compacted to one line so a large argument cannot blow out the transcript.
    """
    if not name:
        return "$ tool"
    if isinstance(args, dict):
        try:
            import json

            rendered = json.dumps(args, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):  # pragma: no cover - exotic tool args
            rendered = str(args)
    elif args in (None, ""):
        rendered = ""
    else:
        rendered = str(args)
    rendered = " ".join(rendered.split())
    if len(rendered) > 160:
        rendered = rendered[:157] + "..."
    return f"$ {name}({rendered})"


def _clip(text: str, width: int) -> str:
    """Clip ``text`` to at most ``width`` terminal cells, with an ellipsis when cut."""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for char in text:
        w = char_width(char)
        if used + w > width - 1:
            break
        out.append(char)
        used += w
    return "".join(out) + "…"


def _format_number(value: float) -> str:
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.1f}"
    return f"{int(value):,}"


def _usage_cells(header: HeaderState) -> list[str]:
    """The four Electron odometers, but only when the endpoint supplied them.

    Loading and unavailable are both ``—`` (not zero), matching the Electron
    odometer's loading state and the API's "no usage for this thread" case.
    """
    calls = header.usage_value("model_calls")
    tokens_in = header.usage_value("prompt_tokens")
    tokens_out = header.usage_value("completion_tokens")
    cost = header.usage_value("cost_usd")
    return [
        f"calls {'—' if calls is None else _format_number(calls)}",
        f"in {'—' if tokens_in is None else _format_number(tokens_in)} tok",
        f"out {'—' if tokens_out is None else _format_number(tokens_out)} tok",
        f"${'—' if cost is None else f'{float(cost):.4f}'}",
    ]


class _Transcript:
    """One logical entry in the scrollback.

    Streaming entries own a :class:`StreamMarkdown` accumulator so several
    concurrent bot runs cannot corrupt one another's text. A completed message
    replaces its matching stream entry, which is also how the final-message
    de-duplication works.
    """

    __slots__ = (
        "blocks",
        "kind",
        "message_id",
        "run_id",
        "sender",
        "stream",
        "text",
        "tool_call_id",
        "tool_result",
        "tool_status",
    )

    def __init__(
        self,
        kind: str,
        text: str = "",
        *,
        sender: str = "",
        run_id: str | None = None,
        message_id: str | None = None,
        tool_call_id: str | None = None,
        tool_status: str | None = None,
        tool_result: str = "",
        blocks: Sequence[RenderedBlock] | None = None,
    ) -> None:
        self.kind = kind
        self.text = text
        self.sender = sender
        self.run_id = run_id
        self.message_id = message_id
        self.tool_call_id = tool_call_id
        self.tool_status = tool_status
        self.tool_result = tool_result
        self.stream: StreamMarkdown | None = StreamMarkdown() if kind == "stream" else None
        self.blocks: Sequence[RenderedBlock] = (
            list(blocks)
            if blocks is not None
            else (render_markdown(text) if text and kind != "stream" else [])
        )
        if self.stream is not None:
            self.stream.feed(text)

    def append(self, delta: str) -> None:
        self.text += delta
        assert self.stream is not None
        self.stream.feed(delta)

    def rendered_blocks(self) -> Sequence[RenderedBlock]:
        if self.stream is not None:
            return self.stream.blocks
        return self.blocks


def _rows_control_class() -> type:
    """Build the UIControl class lazily, like the rest of the rich renderer.

    Subclassing is required, not just implementing ``create_content``: ``Window``
    calls ``reset`` and the other control hooks directly. Keeping the import in a
    factory means importing :mod:`openbot_cli.rich` does not require the terminal
    library until a managed screen is actually built.
    """
    from prompt_toolkit.layout.controls import UIControl

    class RowsControl(UIControl):
        """A small virtualised control for a callback of visual rows.

        ``prompt_toolkit`` passes the actual render width here, which is what
        makes wrapping and resize handling use the same source of truth as the
        terminal.
        """

        def __init__(self, rows: Callable[[int, int], list[Row]], *, follow: bool = False) -> None:
            self._rows = rows
            self._follow = follow
            self._rows_snapshot: list[Row] = []
            self._line_count = 0

        def create_content(self, width: int, height: int) -> Any:
            from prompt_toolkit.data_structures import Point
            from prompt_toolkit.layout.controls import UIContent

            rows = self._rows(width, height)
            self._rows_snapshot = rows
            self._line_count = len(rows)
            return UIContent(
                get_line=lambda i: list(rows[i]) if 0 <= i < len(rows) else [],
                line_count=len(rows),
                cursor_position=Point(x=0, y=max(0, len(rows) - 1)) if self._follow else None,
                show_cursor=False,
            )

    return RowsControl


_RowsControl = _rows_control_class()


class RichScreen:
    """State and layout for the managed terminal screen.

    All public mutation methods are safe to call from the session thread, the SSE
    reader thread, or the application thread; they only change plain Python state
    and ask the application to redraw through ``Application.invalidate()``.
    """

    def __init__(
        self,
        *,
        stream: Any,
        prompt_input: Any = None,
        prompt_output: Any = None,
        history: Any = None,
        splash_art: str | None = None,
        splash_tagline: str = "",
    ) -> None:
        self._stream = stream
        self._prompt_input = prompt_input
        self._prompt_output = prompt_output
        self._history = history
        self._splash_art = splash_art
        self._splash_tagline = splash_tagline
        self._lock = threading.RLock()
        self._header = HeaderState()
        self._footer = FooterStatus(hint=FOOTER_HINT)
        self._footer.activity = Activity(kind="ready", detail=CONNECTING_DETAIL)
        self._entries: list[_Transcript] = []
        self._streams: dict[str | None, _Transcript] = {}
        self._message_ids: set[str] = set()
        # Server messages always have ids; this is a reconnect guard for synthetic
        # or older history rows that do not. The timestamp, when present, keeps two
        # genuinely separate identical messages distinct.
        self._history_keys: set[tuple[str, str, str]] = set()
        self._rows_width = -1
        self._rows_cache: list[Row] = []
        self._dirty = True
        self._scroll_y = 0
        self._stick = True
        self._last_line_count = 0
        self._last_height = 0
        self._label = "you> "
        self._input_queue: queue.Queue[str | BaseException] = queue.Queue()
        # Terminal-side interrupt state. ``_at_prompt`` is true only while ask()
        # is waiting; ``_turn_active`` is set by the session around a watched turn.
        # Together they let Ctrl-C mean "stop watching" during a turn and "end the
        # session" at a prompt, without leaving a stale queued sentinel behind.
        self._at_prompt = False
        self._turn_active = False
        self._app: Any = None
        self._app_thread: threading.Thread | None = None
        self._app_started = threading.Event()
        # Set by close() when it arrives before the application has finished
        # starting. ``pre_run`` is the first moment ``app.exit()`` can succeed
        # (prompt_toolkit sets the run future before calling it), so the
        # startup path checks this flag there and exits at once.
        self._close_requested = threading.Event()
        self._app_error: BaseException | None = None
        self._input_area: Any = None
        self._finished = False
        self._parting_written = False
        self._build()

    # -- construction ----------------------------------------------------

    def _build(self) -> None:
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import HSplit, Window
        from prompt_toolkit.styles import Style
        from prompt_toolkit.widgets import TextArea

        self._style = Style.from_dict(RICH_STYLE)
        self._input_area = TextArea(
            multiline=False,
            history=self._history,
            prompt=self._prompt_fragments,
            style="class:composer",
            height=1,
            wrap_lines=False,
            scrollbar=False,
            accept_handler=self._accept,
        )
        self._input_area.buffer.name = "openbot-composer"

        transcript_window = Window(
            content=_RowsControl(self._transcript_rows, follow=True),
            wrap_lines=False,
            allow_scroll_beyond_bottom=False,
            get_vertical_scroll=lambda _window: self._vertical_scroll(),
        )
        header_window = Window(
            content=_RowsControl(self._header_rows),
            height=3,
            wrap_lines=False,
            style="class:header.title",
        )
        footer_window = Window(
            content=_RowsControl(self._footer_rows),
            height=1,
            wrap_lines=False,
            style="class:footer",
        )
        root = HSplit([header_window, transcript_window, self._input_area, footer_window])

        bindings = KeyBindings()

        @bindings.add("c-c")
        def _interrupt(event: Any) -> None:
            self._interrupt_from_terminal()

        @bindings.add("c-d")
        def _eof(event: Any) -> None:
            self._eof_from_terminal(event)

        @bindings.add("pageup")
        def _page_up(event: Any) -> None:
            self.scroll_up(max(1, self._last_height - 1))

        @bindings.add("pagedown")
        def _page_down(event: Any) -> None:
            self.scroll_down(max(1, self._last_height - 1))

        @bindings.add("c-home")
        def _top(event: Any) -> None:
            self.scroll_to_top()

        @bindings.add("c-end")
        def _bottom(event: Any) -> None:
            self.scroll_to_bottom()

        self._app = Application(
            layout=Layout(root, focused_element=self._input_area.control),
            key_bindings=bindings,
            style=self._style,
            input=self._prompt_input,
            output=self._prompt_output,
            full_screen=True,
            mouse_support=True,
        )

    def _prompt_fragments(self) -> list[tuple[str, str]]:
        """Live prompt label (the ask() label changes per question)."""
        label = self._label
        style = "class:prompt.answer" if label.startswith(("answer", "approve")) else "class:prompt"
        return [(style, label)]

    def _accept(self, buffer: Any) -> bool:
        self._put_input(buffer.text)
        return False  # Buffer resets and appends to history for us.

    def _put_input(self, value: str | BaseException) -> None:
        self._input_queue.put(value)

    def _interrupt_from_terminal(self) -> None:
        """Route Ctrl-C to the place that can act on it.

        * At a prompt: queue the interrupt for :meth:`ask`, which is already
          blocked on the queue. No process-wide signal is needed, so the loop
          ends the session cleanly through its normal ``KeyboardInterrupt`` path.
        * While a turn is being watched: interrupt the main thread, exactly like
          the terminal's SIGINT. Nothing is queued, so the next prompt cannot be
          killed by a stale sentinel.
        * Between turns (neither state): queue it. The next prompt will consume it
          and end the session; interrupting the main thread there could hit
          unrelated code and escape as a traceback.
        """
        if self._at_prompt:
            self._put_input(KeyboardInterrupt())
            return
        if self._turn_active:
            self._interrupt_main()
            return
        self._put_input(KeyboardInterrupt())

    def _interrupt_main(self) -> None:
        """Signal the session thread; kept as a method so tests can observe it."""
        import _thread

        _thread.interrupt_main()

    def _eof_from_terminal(self, event: Any) -> None:
        """Ctrl-D edits a non-empty composer and otherwise acts at a prompt.

        The edit is readline's: delete the character *at* the cursor, or — the
        state a composer is normally in, right after typing — the one before it
        when the cursor sits at the end of the line. Using the buffer's forward
        ``delete()`` alone was wrong exactly there: it removes nothing at end of
        line, so Ctrl-D silently did nothing in the common case.

        During a watched turn there is no prompt to end, so an empty-composer
        Ctrl-D is ignored rather than queued to kill the next prompt. Text the
        user already typed is never discarded; only the terminal event is.
        """
        buffer = event.current_buffer
        if buffer.text:
            if buffer.cursor_position >= len(buffer.text):
                buffer.delete_before_cursor(count=1)
            else:
                buffer.delete(count=1)
            return
        if self._turn_active and not self._at_prompt:
            return
        self._put_input(EOFError())

    def turn_active(self, active: bool) -> None:
        """Tell the input binding whether the session is watching a turn."""
        self._turn_active = bool(active)

    def invalidate(self) -> None:
        app = self._app
        if app is None:
            return
        try:
            app.invalidate()
        except Exception:  # noqa: BLE001,S110 - a closing terminal must not kill the session
            pass

    def _run_app(self) -> None:
        # prompt_toolkit stores the running application in an AppSession that is
        # shared by the process unless a fresh one is installed. Leaving the
        # stopped application in the *default* session makes every later
        # ``print_formatted_text`` believe a TUI is still running and route its
        # output into a dead event loop (output silently disappears). This thread
        # therefore owns a private session, with the same input/output attached.
        # The context manager restores whatever was active on this thread.
        from prompt_toolkit.application.current import create_app_session

        def _pre_run() -> None:
            # The run future exists by now (prompt_toolkit sets it before
            # calling this), so an exit requested during startup can finally
            # be honoured; without this check the application would start
            # anyway and sit in its run loop forever. Signal first so a
            # waiting close() unblocks even if exit() surprises us.
            self._app_started.set()
            if self._close_requested.is_set():
                self._app.exit()

        try:
            with create_app_session(input=self._app.input, output=self._app.output):
                self._app.run(
                    set_exception_handler=False,
                    pre_run=_pre_run,
                )
        except BaseException as exc:  # noqa: BLE001 - surfaced to ask(), not swallowed
            self._app_error = exc
            self._input_queue.put(exc)
        finally:
            self._app_started.set()

    def ensure_started(self) -> None:
        with self._lock:
            if self._app_thread is not None or self._finished:
                return
            self._app_thread = threading.Thread(
                target=self._run_app, name="openbot-cli-ui", daemon=True
            )
            self._app_thread.start()
        self._app_started.wait(timeout=2.0)

    # -- public state ----------------------------------------------------

    def set_header(self, header: HeaderState) -> None:
        with self._lock:
            self._header = header
            self._footer.thread_id = header.thread_id
        self.invalidate()

    def update_title(self, title: str) -> None:
        with self._lock:
            self._header.title = title
        self.invalidate()

    def update_usage(self, usage: dict[str, Any]) -> None:
        with self._lock:
            self._header.usage = dict(usage)
            self._header.usage_loaded = True
        self.invalidate()

    def set_activity(self, activity: Activity) -> None:
        with self._lock:
            self._footer.activity = activity
        self.invalidate()

    def set_connected(self, connected: bool) -> None:
        with self._lock:
            self._footer.connected = connected
            self._header.connected = connected
        self.invalidate()

    def add_info(self, text: str, *, error: bool = False) -> None:
        with self._lock:
            self._entries.append(_Transcript("error" if error else "info", text))
            self._dirty = True
        self.invalidate()

    def add_user(self, text: str) -> None:
        with self._lock:
            self._entries.append(_Transcript("user", text, sender="you"))
            self._dirty = True
        self.invalidate()

    def start_run(self, run_id: str | None, handle: str) -> None:
        with self._lock:
            key = run_id if run_id is not None else self._default_stream_key()
            entry = self._streams.get(key)
            if entry is None:
                entry = _Transcript("stream", sender=handle, run_id=run_id)
                self._streams[key] = entry
                self._entries.append(entry)
            elif handle and entry.sender in {"", "bot"}:
                entry.sender = handle
            # This hook is also used to adopt already-open runs during thread
            # hydration. Only an empty stream should advertise "thinking"; a
            # run that has content is already responding. Do not downgrade a
            # live tool/responding footer merely because a reconnect snapshot
            # passed through.
            if not entry.text:
                self._footer.activity = Activity.waiting(entry.sender or handle)
            elif self._footer.activity.kind in {"ready", "interrupted", "error"}:
                self._footer.activity = Activity.responding(entry.sender or handle)
            self._dirty = True
        self.invalidate()

    def _default_stream_key(self) -> str:
        # A key that cannot collide with server run ids, for the compatibility
        # `bot_started`/`reply_delta` methods used by direct callers.
        return "__current__"

    def append_delta(self, text: str, run_id: str | None = None) -> None:
        with self._lock:
            key = run_id if run_id is not None else self._default_stream_key()
            entry = self._streams.get(key)
            if entry is None:
                entry = _Transcript("stream", sender="bot", run_id=run_id)
                self._streams[key] = entry
                self._entries.append(entry)
            entry.append(text)
            handle = entry.sender if entry.sender != "bot" else None
            self._footer.activity = Activity.responding(handle)
            self._dirty = True
        self.invalidate()

    def finish_run(self, run_id: str | None, status: str | None = None) -> None:
        with self._lock:
            # Keep the entry for final-message de-duplication; only its activity
            # state changes. A later final message may still claim it.
            if status == "failed":
                self._footer.activity = Activity.failed("run failed")
        self.invalidate()

    def add_tool(
        self,
        run_id: str | None,
        name: str,
        args: Any = None,
        *,
        tool_call_id: str | None = None,
        status: str = "running",
        content: str = "",
    ) -> None:
        """Add or update one tool call in the transcript.

        Calls and results arrive as separate ``run.event`` payloads, matched by
        ``tool_call_id``. A result updates the existing line's marker instead of
        appending a second line, which is how the Electron RunCard pairs them.
        """
        if not name:
            return
        key = run_id if run_id is not None else self._default_stream_key()
        label = tool_label(name, args)
        with self._lock:
            entry = self._streams.get(key)
            if tool_call_id:
                existing = self._find_tool_entry(tool_call_id)
            else:
                existing = None
            if existing is not None:
                existing.tool_status = status
                if content:
                    existing.tool_result = content
                self._footer.activity = Activity.responding(
                    entry.sender if entry is not None else None,
                    tool=name,
                )
            else:
                tool_entry = _Transcript(
                    "tool",
                    label,
                    run_id=run_id,
                    tool_call_id=tool_call_id,
                    tool_status=status,
                    tool_result=content,
                )
                self._entries.append(tool_entry)
                self._footer.activity = Activity.responding(
                    entry.sender if entry is not None else None,
                    tool=name,
                )
            self._dirty = True
        self.invalidate()

    def _find_tool_entry(self, tool_call_id: str) -> _Transcript | None:
        for entry in reversed(self._entries):
            if entry.kind == "tool" and entry.tool_call_id == tool_call_id:
                return entry
        return None

    def add_message(self, message: dict[str, Any]) -> None:
        content = str(message.get("content") or "")
        if not content:
            return
        message_id = str(message.get("id") or "")
        run_id = message.get("run_id")
        sender = str(message.get("sender_name") or message.get("sender_actor_id") or "bot")
        with self._lock:
            if message_id:
                if message_id in self._message_ids:
                    return
                self._message_ids.add(message_id)
            entry = self._streams.get(run_id) if run_id is not None else None
            if entry is None and len(self._streams) == 1:
                entry = next(iter(self._streams.values()))
            if entry is not None and entry.text.strip() == content.strip():
                # The streamed version is already the final content. Preserve
                # any sender/message metadata the stream lacked, then leave
                # exactly one copy in the transcript.
                if sender and sender != entry.sender:
                    entry.sender = sender
                entry.message_id = message_id or entry.message_id
                self._dirty = True
                # Keep the already-streamed entry and force the redraw that
                # replaces any partial Markdown rendering with the final text.
                self.invalidate()
                return
            blocks = self._render_blocks(content)
            self._entries.append(
                _Transcript(
                    "message",
                    content,
                    sender=sender,
                    run_id=run_id,
                    message_id=message_id or None,
                    blocks=blocks,
                )
            )
            self._dirty = True
        self.invalidate()

    def history_message(self, message: dict[str, Any]) -> None:
        """Seed a historical message exactly once, keyed by server message id."""
        content = str(message.get("content") or "")
        if not content:
            return
        message_id = str(message.get("id") or "")
        sender = str(message.get("sender_name") or message.get("sender_actor_id") or "bot")
        kind = "user" if str(message.get("sender_kind") or "") == "human" else "message"
        with self._lock:
            if message_id:
                if message_id in self._message_ids:
                    return
                self._message_ids.add(message_id)
            else:
                key = (sender, content, str(message.get("created_at") or ""))
                if key in self._history_keys:
                    return
                self._history_keys.add(key)
            self._entries.append(
                _Transcript(
                    kind,
                    content,
                    sender=sender,
                    message_id=message_id or None,
                    blocks=self._render_blocks(content),
                )
            )
            self._dirty = True
        self.invalidate()

    def header_from_detail(self, detail: dict[str, Any]) -> None:
        """Apply a thread fetch to the persistent header, preserving startup data."""
        with self._lock:
            current = self._header
            thread_id = str(detail.get("id") or current.thread_id)
            header = HeaderState.from_detail(thread_id, detail)
            if not header.title:
                header.title = current.title
            header.usage = current.usage
            header.usage_loaded = current.usage_loaded
            header.connected = current.connected
            self._header = header
            self._footer.thread_id = header.thread_id
        self.invalidate()

    @staticmethod
    def _render_blocks(text: str) -> Sequence[RenderedBlock]:
        from openbot_cli.markdown import render_markdown

        return render_markdown(text)

    def set_label(self, label: str) -> None:
        with self._lock:
            self._label = label
            if label.startswith("answer"):
                self._footer.activity = Activity.approval(None, "answer the bot's question")
            elif label.startswith("approve"):
                self._footer.activity = Activity.approval(None, "approve or reject the tool call")
            else:
                self._footer.activity = Activity.ready()
        self.invalidate()

    def ask(self, label: str) -> str:
        self.set_label(label)
        self._at_prompt = True
        try:
            # Strict FIFO: a line submitted between prompts is real input, and a
            # pending Ctrl-C/Ctrl-D must never be swallowed or reordered behind an
            # application error. The queue is the terminal's event stream, so read it
            # first — input already waiting does not need the application started.
            try:
                value = self._input_queue.get_nowait()
            except queue.Empty:
                self.ensure_started()
            else:
                if isinstance(value, BaseException):
                    raise value
                return value
            while True:
                try:
                    value = self._input_queue.get(timeout=0.2)
                except queue.Empty:
                    if self._app_error is not None:
                        raise EOFError(str(self._app_error))
                    if self._app_thread is not None and not self._app_thread.is_alive():
                        raise EOFError("the terminal UI stopped") from None
                    continue
                if isinstance(value, BaseException):
                    raise value
                return value
        finally:
            self._at_prompt = False

    def close(self) -> None:
        """Shut the managed application down without writing to the tty.

        The session calls this on every exit path (including ``/exit`` and an
        unexpected exception), so the alternate screen and input thread never
        outlive the process. Idempotent with :meth:`finish`.
        """
        with self._lock:
            self._finished = True
        app = self._app
        thread = self._app_thread
        if app is None or thread is None or not thread.is_alive():
            return
        # Record the request first: if the application is still starting, the
        # exit cannot be delivered yet (no run future), so the startup path
        # honours the flag from its pre_run hook. Note there is deliberately
        # no "_finished, return" shortcut above: a close that arrived too
        # early leaves the thread alive, and a later close must be able to
        # finish the job (the thread-alive check is the idempotence guard).
        self._close_requested.set()
        self._signal_app_exit(app)
        # Give startup a bounded chance to reach pre_run, then signal again in
        # case the first signal raced the future into existence.
        deadline = time.monotonic() + 2.0
        while thread.is_alive() and not self._app_started.is_set() and time.monotonic() < deadline:
            self._app_started.wait(timeout=0.05)
        self._signal_app_exit(app)
        if thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if thread.is_alive():
            # One more signal and wait: a wedged or just-starting application
            # gets a second chance rather than being reported closed while it
            # is still painting into the alternate screen.
            self._signal_app_exit(app)
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)

    def _signal_app_exit(self, app: Any) -> None:
        """Best-effort exit signal to the application thread.

        ``app.exit()`` raises when there is no live run future (before startup
        completes around ``pre_run``, or once the run has already resolved).
        With a live loop the call is only *scheduled*, so the swallow has to sit
        inside the callback as well as around the scheduling call: an exception
        raised by a scheduled callback reaches asyncio's default handler, not
        this method's caller, and would print a traceback on the ordinary exit
        path. Both paths therefore swallow, and a resolved run future (the exact
        "Return value already set" case) is skipped before scheduling.
        """

        def _exit() -> None:
            # The swallow has to live *inside* the callback too: with a live
            # loop ``app.exit`` is only *scheduled*, so it runs later, past the
            # ``try`` below, and an already-resolved run future would otherwise
            # raise straight into asyncio's default handler — printing a
            # traceback on the ordinary exit path (``/exit`` or Ctrl-D).
            try:
                app.exit()
            except Exception:  # noqa: BLE001,S110 - shutdown must be best-effort
                pass

        try:
            # Nothing to signal once the run future has resolved: a repeat
            # ``exit()`` is the exact case that raises "Return value already
            # set". Skipping it here keeps close() from scheduling dead work.
            if getattr(app, "is_done", False):
                return
            loop = getattr(app, "loop", None)
            if loop is not None:
                loop.call_soon_threadsafe(_exit)
            else:
                _exit()
        except Exception:  # noqa: BLE001,S110 - shutdown must be best-effort
            pass

    def finish(self, message: str) -> None:
        self.close()
        if self._parting_written:
            return
        self._parting_written = True
        # The alternate screen is now gone. Leave the parting line in the
        # user's normal scrollback, just as the inline TUI did.
        try:
            self._stream.write(f"{message}\n")
            self._stream.flush()
        except (OSError, ValueError):  # pragma: no cover - closed stdout
            pass

    # -- rendering -------------------------------------------------------

    def _header_rows(self, width: int, height: int) -> list[Row]:
        del height
        with self._lock:
            header = self._header
            title = header.display_title
            default = f"  default @{header.default_bot_handle}" if header.default_bot_handle else ""
            first = _clip(f"{title}{default}", width)
            context = f"{header.participant_list}  cwd {header.cwd}"
            second = _clip(context, width)
            counters = "  ".join(_usage_cells(header))
            third = _clip(counters, width)
            rule = "─" * max(0, width)
            return [
                [("class:header.title", first)],
                [("class:header.meta", second)],
                [
                    ("class:header.value", third),
                    ("class:header.rule", rule[text_width(third) :]),
                ],
            ]

    def _footer_rows(self, width: int, height: int) -> list[Row]:
        del height
        with self._lock:
            footer = self._footer
            left = footer.activity.detail or footer.activity.kind
            right = FOOTER_HINT
            if footer.thread_id:
                right = f"thread {footer.thread_id} · {right}"
            if not footer.connected:
                right = f"disconnected · {right}"
            # The activity is the load-bearing state; preserve it first, then
            # give the remaining cells to the key hint and thread id.
            left_width = min(text_width(left), max(1, width // 2))
            left_text = _clip(left, left_width)
            remaining = max(0, width - text_width(left_text) - 3)
            right_text = _clip(right, remaining)
            separator = " · " if left_text and right_text else " " * max(0, width - text_width(left_text) - text_width(right_text))
            row = left_text + separator + right_text
            return [[("class:footer", row)]]

    def _transcript_rows(self, width: int, height: int) -> list[Row]:
        with self._lock:
            rows = self._rows_for_width(width)
            self._last_line_count = len(rows)
            self._last_height = max(1, height)
            if self._stick:
                self._scroll_y = max(0, len(rows) - self._last_height)
            else:
                self._scroll_y = min(self._scroll_y, max(0, len(rows) - self._last_height))
            return rows

    def _rows_for_width(self, width: int) -> list[Row]:
        width = max(int(width), 1)
        if not self._dirty and width == self._rows_width:
            return self._rows_cache
        rows: list[Row] = []
        if self._splash_art:
            for line in self._splash_art.splitlines() or [""]:
                rows.append([("class:header.title", line)])
            if self._splash_tagline:
                rows.append([("class:header.meta", self._splash_tagline)])
            rows.append([])
        for entry in self._entries:
            if entry.kind == "user":
                rows.append([("class:user", "▌ you")])
                rows.extend(self._wrapped(entry.rendered_blocks(), width, indent=2))
                rows.append([])
            elif entry.kind == "info":
                for line in entry.text.splitlines() or [""]:
                    rows.extend(self._wrap_plain(line, width, style="class:info", indent=2))
                rows.append([])
            elif entry.kind == "error":
                for line in entry.text.splitlines() or [""]:
                    rows.extend(self._wrap_plain(line, width, style="class:error", indent=2))
                rows.append([])
            elif entry.kind == "tool":
                marker = "…" if entry.tool_status == "running" else "✗" if entry.tool_status == "error" else "✓"
                style = "class:error" if entry.tool_status == "error" else "class:md.code"
                label = f"{entry.text}  {marker}"
                if text_width(label) > width - 2:
                    label = _clip(label, max(1, width - 2))
                rows.append([("", "  "), (style, label)])
                if entry.tool_result:
                    for line in entry.tool_result.splitlines() or [""]:
                        rows.extend(self._wrap_literal(line, width, style="class:info", indent=4))
                rows.append([])
            else:
                label = entry.sender or "bot"
                rows.append([("class:bot.header", f"▌ @{label.lstrip('@')}")])
                rows.extend(self._wrapped(entry.rendered_blocks(), width, indent=2))
                rows.append([])
        self._rows_cache = rows
        self._rows_width = width
        self._dirty = False
        return rows

    @staticmethod
    def _wrapped(blocks: Sequence[RenderedBlock], width: int, *, indent: int) -> list[Row]:
        rows = wrap_blocks(blocks, max(1, width - indent))
        return [tuple([("", " " * indent)] + list(row)) for row in rows]

    @staticmethod
    def _wrap_literal(text: str, width: int, *, style: str, indent: int) -> list[Row]:
        """Wrap text without parsing it as Markdown (tool output is literal)."""
        available = max(1, width - indent)
        rows: list[Row] = []
        line = ""
        used = 0
        for char in text:
            w = char_width(char)
            if line and used + w > available:
                rows.append((("", " " * indent), (style, line)))
                line = ""
                used = 0
            line += char
            used += w
        rows.append((("", " " * indent), (style, line)))
        return rows

    @staticmethod
    def _wrap_plain(text: str, width: int, *, style: str, indent: int) -> list[Row]:
        # Plain system/help text still needs to fit the terminal; reuse the
        # Markdown wrapper's cell-aware splitting rather than implementing a
        # second, subtly different wrapper. ``text`` may itself contain Markdown.
        from openbot_cli.markdown import render_markdown

        blocks = render_markdown(text)
        rows = wrap_blocks(blocks, max(1, width - indent))
        return [
            tuple([("", " " * indent)] + [(style, fragment) for _, fragment in row])
            for row in rows
        ]

    def _vertical_scroll(self) -> int:
        with self._lock:
            if self._stick:
                return max(0, self._last_line_count - self._last_height)
            return max(0, min(self._scroll_y, max(0, self._last_line_count - self._last_height)))

    def scroll_up(self, lines: int) -> None:
        with self._lock:
            if self._stick:
                self._scroll_y = max(0, self._last_line_count - self._last_height)
            self._stick = False
            self._scroll_y = max(0, self._scroll_y - max(1, lines))
        self.invalidate()

    def scroll_down(self, lines: int) -> None:
        with self._lock:
            bottom = max(0, self._last_line_count - self._last_height)
            self._scroll_y = min(bottom, self._scroll_y + max(1, lines))
            if self._scroll_y >= bottom:
                self._stick = True
        self.invalidate()

    def scroll_to_top(self) -> None:
        with self._lock:
            self._stick = False
            self._scroll_y = 0
        self.invalidate()

    def scroll_to_bottom(self) -> None:
        with self._lock:
            self._stick = True
        self.invalidate()


class RichTuiUI:
    """The full terminal UI protocol, backed by a :class:`RichScreen`.

    This is returned by ``TuiUI(..., rich=True)`` so the session sees the same
    protocol as the inline renderer plus optional rich state hooks.
    """

    def __init__(
        self,
        *,
        stream: Any = None,
        prompt_input: Any = None,
        prompt_output: Any = None,
        history_path: Any = None,
        splash: bool = True,
        rng: Any = None,
        history: Any = None,
        splash_art: str | None = None,
        splash_tagline: str | None = None,
    ) -> None:
        import sys

        from prompt_toolkit.history import FileHistory, InMemoryHistory
        from prompt_toolkit.output import create_output

        from openbot_cli import splash as splash_mod
        from openbot_cli.ui import HISTORY_FILENAME, LOGO_SHORT, LOGO_TAGLINE, terminal_columns

        self._stream = stream if stream is not None else sys.stdout
        self._output = prompt_output if prompt_output is not None else create_output(stdout=self._stream)
        self._splash_enabled = splash
        self._rng = rng
        if history is None:
            if history_path is None:
                from pathlib import Path

                history_path = Path.home() / HISTORY_FILENAME
            try:
                history = FileHistory(str(history_path))
            except OSError:  # pragma: no cover - an unwritable HOME must not end the session
                history = InMemoryHistory()
        art: str | None = None
        tagline = ""
        if splash:
            art = splash_mod.pick(rng)
            version = f"v{__version__}"
            if splash_art is not None:
                art = splash_art
            if art is not None:
                width = max((len(line) for line in art.split("\n")), default=0)
                if terminal_columns(self._output) >= width:
                    tagline = f"{LOGO_TAGLINE} {version}"
                else:
                    art = LOGO_SHORT
                    tagline = f"{LOGO_TAGLINE} {version}"
            if splash_tagline is not None:
                tagline = splash_tagline
        self._screen = RichScreen(
            stream=self._stream,
            prompt_input=prompt_input,
            prompt_output=self._output,
            history=history,
            splash_art=art if splash else None,
            splash_tagline=tagline,
        )

    def start(self, thread_id: str, title: str = "") -> None:
        from openbot_cli.state import HeaderState

        header = HeaderState(thread_id=thread_id, title=title)
        self._screen.set_header(header)
        self._screen.ensure_started()

    def splash(self) -> None:
        # The art was captured at construction and is drawn as the first
        # transcript entry, so the managed alternate screen shows it without a
        # separate timed splash that would fight the application for the tty.
        pass

    def finish(self, message: str) -> None:
        self._screen.finish(message)

    def info(self, text: str) -> None:
        self._screen.add_info(text)

    def user(self, text: str) -> None:
        self._screen.add_user(text)

    def bot_started(self, handle: str) -> None:
        self._screen.start_run(None, handle)

    def reply_delta(self, text: str) -> None:
        self._screen.append_delta(text)

    def end_reply(self) -> None:
        # Kept for protocol compatibility. The live Markdown entry stays in the
        # transcript; there is no raw mid-line cursor to close in a managed screen.
        pass

    def message(self, m: dict[str, Any]) -> None:
        self._screen.add_message(m)

    def ask(self, label: str) -> str:
        return self._screen.ask(label)

    def turn_active(self, active: bool) -> None:
        self._screen.turn_active(active)

    # -- optional rich hooks (the session calls these only when present) ---

    def thread_state(self, detail: dict[str, Any]) -> None:
        self._screen.header_from_detail(detail)
        for message in detail.get("messages", []) or []:
            if isinstance(message, dict):
                self._screen.history_message(message)

    def thread_title(self, title: str) -> None:
        self._screen.update_title(title)

    def usage(self, usage: dict[str, Any]) -> None:
        self._screen.update_usage(usage)

    def connection(self, connected: bool) -> None:
        self._screen.set_connected(connected)

    def activity(self, activity: Activity) -> None:
        self._screen.set_activity(activity)

    def run_started(self, run_id: str, handle: str) -> None:
        self._screen.start_run(run_id, handle)

    def run_delta(self, run_id: str, text: str) -> None:
        self._screen.append_delta(text, run_id)

    def run_finished(self, run_id: str, status: str | None = None) -> None:
        self._screen.finish_run(run_id, status)

    def run_tool(
        self,
        run_id: str,
        name: str,
        args: Any = None,
        *,
        tool_call_id: str | None = None,
        status: str = "running",
        content: str = "",
    ) -> None:
        self._screen.add_tool(
            run_id,
            name,
            args,
            tool_call_id=tool_call_id,
            status=status,
            content=content,
        )

    def close(self) -> None:
        self._screen.close()