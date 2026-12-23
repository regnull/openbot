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
    if plain:
        return False
    environ = os.environ if env is None else env
    if environ.get(PLAIN_ENV) == "1":
        return False
    return is_a_tty(stdin if stdin is not None else sys.stdin) and is_a_tty(
        stdout if stdout is not None else sys.stdout
    )


def make_ui(
    *,
    plain: bool = False,
    stdin: Any = None,
    stdout: Any = None,
    input_fn: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
) -> UI:
    """Return the renderer for this run: the TUI on a terminal, else the plain fallback.

    A ``prompt_toolkit`` that is missing or fails to initialise degrades to the plain
    renderer instead of taking the session down with it — the fallback is the contract.
    """
    if not should_use_tui(stdin, stdout, plain=plain):
        return PlainUI(input_fn=input_fn, output=output)
    try:
        return TuiUI(stream=stdout)
    except Exception:  # noqa: BLE001 - a broken TUI library must not break the session
        return PlainUI(input_fn=input_fn, output=output)
