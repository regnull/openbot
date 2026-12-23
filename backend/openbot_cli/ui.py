"""Presentation layer for the interactive terminal session.

The session logic in :mod:`openbot_cli.repl` never prints anything itself: it talks to
one of two renderers behind a small :class:`UI` protocol.

* :class:`PlainUI` — the line-oriented renderer. This is the behaviour the client has
  always had and is what runs whenever stdin/stdout is not a terminal (pipes,
  redirection, CI, an editor's "run" pane) or when ``--plain`` is given. Its output is
  byte-for-byte the old output, so scripting and the ``--server`` attach path are
  unaffected.
* :class:`TuiUI` — the interactive renderer, built on ``prompt_toolkit``. It adds
  editable input with history, a styled prompt, a per-bot turn header and a status
  toolbar, while reusing the exact same session loop and events.

Keeping both behind one protocol is the point: the fallback and the TUI are driven by
the same events, so they cannot drift, and the session code has no ``isatty`` branches
sprinkled through it.

``prompt_toolkit`` is imported lazily (inside :class:`TuiUI`), so the plain renderer —
and therefore every non-interactive caller — works even if the library is missing or
broken. ``make_ui`` falls back to :class:`PlainUI` in that case rather than failing.

That fallback is deliberately silent in exactly two cases, because neither is a fault:
``--plain`` / ``OPENBOT_CLI_PLAIN=1`` (the user asked for plain) and *neither* stream
being a terminal (the documented scripting path). Every other way the rich UI can fail
to appear — a TUI that will not construct, or exactly one of stdin/stdout being a
terminal, i.e. a half-redirected session — prints one line to stderr. A silent
degradation is impossible to diagnose; the notice is what makes it a two-second fix.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TextIO

from openbot_cli.formatting import format_message

#: Escape hatch: set to ``1`` to force the plain renderer even on a real terminal
#: (useful when a terminal's escape handling misbehaves, or for a cut-and-paste demo).
PLAIN_ENV = "OPENBOT_CLI_PLAIN"

#: One history file for the whole client, kept next to the user's dotfiles.
HISTORY_FILENAME = ".openbot_cli_history"

#: prompt_toolkit style classes. Colours are named ANSI values so they follow the
#: terminal's theme instead of hard-coding hex values.
TUI_STYLE = {
    "banner": "bold",
    "banner.dim": "ansibrightblack",
    "hint": "ansibrightblack",
    "info": "",
    "user": "bold ansicyan",
    "bot.header": "bold ansigreen",
    "bot": "",
    "prompt": "bold ansicyan",
    "prompt.answer": "bold ansimagenta",
    "toolbar": "reverse",
}


class UI(Protocol):
    """What :func:`openbot_cli.repl.run_session` needs from a renderer."""

    def start(self, thread_id: str, title: str = "") -> None:
        """Print the session banner (thread id, one-line hint)."""

    def finish(self, message: str) -> None:
        """Print the parting line when the session ends (EOF / Ctrl-C)."""

    def info(self, text: str) -> None:
        """Print a system line: help, bot list, a warning, an error."""

    def user(self, text: str) -> None:
        """Echo a message the person just sent."""

    def bot_started(self, handle: str) -> None:
        """A bot has picked the message up: open its turn."""

    def reply_delta(self, text: str) -> None:
        """Append a streamed fragment of a bot's reply."""

    def end_reply(self) -> None:
        """Close the streamed reply line, if one is open."""

    def message(self, m: dict[str, Any]) -> None:
        """Render a complete message as it lands on the thread."""

    def ask(self, label: str) -> str:
        """Read one line of input. May raise ``EOFError`` / ``KeyboardInterrupt``."""


class PlainUI:
    """The line-oriented fallback: plain text through the ``output``/``input_fn`` seams.

    This is the pre-TUI behaviour, unchanged. It is deliberately free of any terminal
    capability: every method is a thin write, so it is safe under redirection and in
    tests, and it is what ``make_ui`` returns whenever a TTY is not available.
    """

    def __init__(
        self,
        *,
        input_fn: Callable[[str], str] = input,
        output: Callable[[str], None] = print,
    ) -> None:
        self._input = input_fn
        self._output = output
        # Tracks whether a streamed reply left the cursor mid-line, so the close is
        # emitted exactly once (the old `TurnState.mid_line`).
        self._mid_line = False

    def start(self, thread_id: str, title: str = "") -> None:
        self._output(f"OpenBot session — thread {thread_id}")
        if title:
            self._output(f"  {title}")
        self._output("Type a message and press Enter. /help for commands, /exit to end.\n")

    def finish(self, message: str) -> None:
        self._output(message)

    def info(self, text: str) -> None:
        self._output(text)

    def user(self, text: str) -> None:
        self._output(f"[you] {text}")

    def bot_started(self, handle: str) -> None:
        # Plain output stays line-oriented: the reply itself carries the sender, so
        # there is no separate header to print.
        pass

    def reply_delta(self, text: str) -> None:
        self._output(text)
        self._mid_line = True

    def end_reply(self) -> None:
        if self._mid_line:
            self._output("")
            self._mid_line = False

    def message(self, m: dict[str, Any]) -> None:
        if self._mid_line:
            self._output("")
            self._mid_line = False
        self._output(format_message(m))

    def ask(self, label: str) -> str:
        return self._input(label)


class TuiUI:
    """Interactive renderer built on ``prompt_toolkit``.

    The session loop still runs on the main thread, so no locking is needed: the SSE
    reader only enqueues events and this renderer is only ever touched from the loop.
    """

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        prompt_input: Any = None,
        prompt_output: Any = None,
        history_path: Path | None = None,
    ) -> None:
        # Imported here, not at module scope: the plain renderer must not depend on the
        # library (see the module docstring). Tests pass their own input/output.
        from prompt_toolkit.history import FileHistory, InMemoryHistory
        from prompt_toolkit.output import create_output
        from prompt_toolkit.shortcuts import PromptSession
        from prompt_toolkit.styles import Style

        self._stream = stream if stream is not None else sys.stdout
        self._output = prompt_output if prompt_output is not None else create_output(stdout=self._stream)
        self._style = Style.from_dict(TUI_STYLE)
        self._mid_line = False
        # The text of the reply currently being streamed, so a final message that is
        # just the assembled reply is not printed twice.
        self._streamed = ""
        self._status = ""

        if history_path is None:
            history_path = Path.home() / HISTORY_FILENAME
        try:
            self._history = FileHistory(str(history_path))
        except OSError:  # pragma: no cover - an unwritable HOME must not end the session
            self._history = InMemoryHistory()

        self._session = PromptSession(
            input=prompt_input,
            output=self._output,
            history=self._history,
            style=self._style,
            bottom_toolbar=self._toolbar,
            enable_open_in_editor=False,  # no surprise $EDITOR, and no temp files
        )

    # -- session lifecycle -------------------------------------------------

    def start(self, thread_id: str, title: str = "") -> None:
        self._print(("class:banner", f"OpenBot session — thread {thread_id}"))
        if title:
            self._print(("class:banner.dim", f"  {title}"))
        self._print(("class:hint", "Type a message and press Enter. /help for commands, /exit to end."))
        self._print(("class:hint", ""))
        self._status = f" thread {thread_id} · /help for commands · Ctrl-C to stop watching "

    def finish(self, message: str) -> None:
        self._print(("class:info", message))

    # -- output ------------------------------------------------------------

    def info(self, text: str) -> None:
        self.end_reply()
        self._print(("class:info", text))

    def user(self, text: str) -> None:
        self.end_reply()
        self._print(("class:user", f"[you] {text}"))

    def bot_started(self, handle: str) -> None:
        self.end_reply()
        self._streamed = ""
        self._print(("class:bot.header", f"▌ @{handle}"))

    def reply_delta(self, text: str) -> None:
        # Written raw rather than through print_formatted_text: the fragment must land
        # on the current line, not start a new one, so the reply appears to grow.
        self._streamed += text
        self._write(text)
        self._mid_line = True

    def end_reply(self) -> None:
        if self._mid_line:
            self._write("\n")
            self._mid_line = False

    def message(self, m: dict[str, Any]) -> None:
        content = m.get("content", "")
        self.end_reply()
        if content and self._streamed and content.strip() == self._streamed.strip():
            # The reply was already shown live; printing it again would just duplicate
            # the text on screen. The header above already named the sender.
            self._streamed = ""
            return
        self._streamed = ""
        self._print(("class:bot", format_message(m)))

    # -- input -------------------------------------------------------------

    def ask(self, label: str) -> str:
        from prompt_toolkit.formatted_text import FormattedText

        style_class = "class:prompt.answer" if label.startswith("answer") else "class:prompt"
        return self._session.prompt(FormattedText([(style_class, label)]))

    # -- internals ---------------------------------------------------------

    def _toolbar(self) -> Any:
        from prompt_toolkit.formatted_text import FormattedText

        return FormattedText([("class:toolbar", self._status)])

    def _write(self, text: str) -> None:
        self._stream.write(text)
        try:
            self._stream.flush()
        except (ValueError, OSError):  # pragma: no cover - a closed stdout must not raise
            pass

    def _print(self, *fragments: tuple[str, str]) -> None:
        from prompt_toolkit import print_formatted_text
        from prompt_toolkit.formatted_text import FormattedText

        print_formatted_text(
            FormattedText(list(fragments)),
            output=self._output,
            style=self._style,
            flush=True,
        )


def is_a_tty(stream: Any) -> bool:
    """True when ``stream`` is an interactive terminal. Never raises."""
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        # AttributeError: not a stream at all. ValueError: "I/O operation on closed file".
        # OSError: a stream that refuses the question. Any of these means "not a TTY".
        return False


def _plain_requested(plain: bool, env: dict[str, str] | None) -> bool:
    """True when the caller explicitly asked for plain output.

    ``--plain`` and ``OPENBOT_CLI_PLAIN=1`` are the one silent fallback: the user
    chose it, so there is nothing to warn about.
    """
    if plain:
        return True
    environ = os.environ if env is None else env
    return environ.get(PLAIN_ENV) == "1"


def should_use_tui(
    stdin: Any = None,
    stdout: Any = None,
    *,
    plain: bool = False,
    env: dict[str, str] | None = None,
) -> bool:
    """Decide between the TUI and the plain renderer.

    The TUI needs both streams to be a terminal: a non-tty stdout (a pipe, a file, CI)
    cannot render styled output usefully, and a non-tty stdin cannot do line editing.
    ``--plain`` and ``OPENBOT_CLI_PLAIN=1`` force the fallback.
    """
    if _plain_requested(plain, env):
        return False
    return is_a_tty(stdin if stdin is not None else sys.stdin) and is_a_tty(
        stdout if stdout is not None else sys.stdout
    )


def tui_unavailable_reason(
    stdin: Any = None,
    stdout: Any = None,
    *,
    plain: bool = False,
    env: dict[str, str] | None = None,
) -> str | None:
    """Why the rich UI was not used, or ``None`` when it was (or ''plain' was asked for).

    This exists so a silent degradation cannot happen: :func:`make_ui` turns a non-empty
    answer into a one-line notice on stderr. The decision mirrors :func:`should_use_tui`
    exactly, but names the specific cause:

    * an explicit plain request (``--plain`` / ``OPENBOT_CLI_PLAIN=1``) returns ``None``
      — the caller asked for plain, so there is nothing to report;
    * neither stream being a terminal returns ``None`` — that is the documented
      scripting path (pipes, redirection, CI), which must stay byte-for-byte quiet;
    * exactly one stream being a terminal is reported, because that is almost always a
      surprise (e.g. stdout piped but stdin still the keyboard) and not what the user
      intended;
    * the construction failure itself is reported by :func:`make_ui`, which is the only
      place that can observe the exception.
    """
    if _plain_requested(plain, env):
        return None
    stdin_stream = stdin if stdin is not None else sys.stdin
    stdout_stream = stdout if stdout is not None else sys.stdout
    stdin_tty = is_a_tty(stdin_stream)
    stdout_tty = is_a_tty(stdout_stream)
    if stdin_tty and stdout_tty:
        return None
    if not stdin_tty and not stdout_tty:
        # Both non-tty: the documented fallback. Silence is the contract here, so
        # pipes, redirection and CI keep producing the plain output with no extra noise.
        return None
    if not stdout_tty:
        return "rich UI disabled: stdout is not a terminal (output is piped or redirected)"
    return "rich UI disabled: stdin is not a terminal (input is piped or redirected)"


def _notice(stream: Any, message: str) -> None:
    """Write one ``openbot_cli:`` notice line to stderr, never raising.

    stderr is used deliberately: stdout may be carrying the plain transcript (or a
    pipe), so a warning there would corrupt it. A write that fails is not worth
    killing a working session over, hence the swallow.
    """
    try:
        stream.write(f"openbot_cli: {message}\n")
        stream.flush()
    except (AttributeError, ValueError, OSError):  # pragma: no cover - hostile stderr
        pass


def make_ui(
    *,
    plain: bool = False,
    stdin: Any = None,
    stdout: Any = None,
    input_fn: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    notice_stream: Any = None,
) -> UI:
    """Return the renderer for this run: the TUI on a terminal, else the plain fallback.

    A ``prompt_toolkit`` that is missing or fails to initialise degrades to the plain
    renderer instead of taking the session down with it — the fallback is the contract.
    It is, however, never *silent* about an unexpected degradation: whenever the rich UI
    was expected but could not be used, one line goes to stderr (see
    :func:`tui_unavailable_reason`). The two intended fallbacks — ``--plain`` and both
    streams not a terminal — stay quiet, so scripting output is unchanged.
    """
    stderr = notice_stream if notice_stream is not None else sys.stderr
    reason = tui_unavailable_reason(stdin, stdout, plain=plain)
    if reason is not None:
        # An unexpected degradation (a half-redirected session, or a TUI that will not
        # build below): fall back, but say why so the next run is diagnosable.
        _notice(stderr, reason)
        return PlainUI(input_fn=input_fn, output=output)
    if not should_use_tui(stdin, stdout, plain=plain):
        # The intended, silent fallback: --plain / OPENBOT_CLI_PLAIN=1, or neither
        # stream a terminal (pipes, redirection, CI).
        return PlainUI(input_fn=input_fn, output=output)
    try:
        return TuiUI(stream=stdout if stdout is not None else sys.stdout)
    except Exception as e:  # noqa: BLE001 - a broken TUI library must not break the session
        detail = str(e).strip() or "(no message)"
        _notice(stderr, f"rich UI unavailable ({type(e).__name__}: {detail}); using plain output")
        return PlainUI(input_fn=input_fn, output=output)
