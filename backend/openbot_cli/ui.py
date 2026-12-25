"""Presentation layer for the interactive terminal session.

The session logic in :mod:`openbot_cli.repl` never prints anything itself: it talks to
one of two renderers behind a small :class:`UI` protocol.

* :class:`PlainUI` — the line-oriented renderer. This is the behaviour the client has
  always had and is what runs whenever stdin/stdout is not a terminal (pipes,
  redirection, CI, an editor's "run" pane) or when ``--plain`` is given. Its output is
  byte-for-byte the old output, so scripting and the ``--server`` attach path are
  unaffected.
* :class:`TuiUI` — the interactive renderer, built on ``prompt_toolkit``, reusing the
  exact same session loop and events. Its constructor default is ``rich=False`` —
  the older inline prompt/toolbar renderer, kept for compatibility and focused
  tests. ``make_ui`` passes ``rich=True`` for a real terminal, which makes it a
  thin facade over :class:`openbot_cli.rich.RichTuiUI`, a managed full-screen
  application with a persistent thread header, Markdown transcript, editable
  composer and an always-visible activity footer.

On startup the session calls :meth:`UI.splash`: the TUI clears the screen and draws one
of the arts in :mod:`openbot_cli.splash`, picked at random, then hands straight to the
prompt with no extra keypress. :class:`PlainUI` implements ``splash`` as a no-op — it
never clears the screen and never writes an escape sequence — so nothing changes for
pipes, redirection, CI or the ``--server`` attach path. Splash suppression is resolved in
:func:`make_ui` (``--no-splash`` / ``OPENBOT_CLI_SPLASH=0``) and reaches the TUI as a
constructor argument, so the session loop stays free of both ``isatty`` and environment
branches.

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
import random
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TextIO

from openbot_cli import __version__, splash
from openbot_cli.formatting import format_message

#: Escape hatch: set to ``1`` to force the plain renderer even on a real terminal
#: (useful when a terminal's escape handling misbehaves, or for a cut-and-paste demo).
PLAIN_ENV = "OPENBOT_CLI_PLAIN"

#: Set to ``0`` to suppress the startup splash while keeping the rich TUI. The splash is
#: on by default and only ever appears in the TUI; ``--no-splash`` is the flag form.
SPLASH_ENV = "OPENBOT_CLI_SPLASH"

# ---------------------------------------------------------------------------
# The startup splash
# ---------------------------------------------------------------------------
#
#: The startup arts live in :mod:`openbot_cli.splash` (``SPLASH_ART`` / ``pick``): eight
#: arts supplied verbatim, stored exactly as drawn, and one is chosen at random per
#: launch. The arts are data, not code, so they are kept out of this renderer — see that
#: module's docstring before editing them.
#:
#: This module only decides *when* and *how* to draw: at the top of :meth:`UI.splash`,
#: gated by :data:`SPLASH_ENV` / the ``--no-splash`` flag (resolved in :func:`make_ui`).
#: Because the arts are plain ASCII, a CJK-configured terminal cannot render them
#: double-width and wrap them, which is why the asset is ASCII rather than block/box art.

#: Drawn instead of an art when no art fits the terminal, or when its width cannot be
#: determined at all. One short line cannot wrap, so a narrow (or 0-column, e.g. some
#: multiplexer states) terminal degrades to something legible instead of a smear.
LOGO_SHORT = "OPENBOT"

#: Printed under the logo (or beside the short banner), with the client version and the
#: one command a first-time user needs.
LOGO_TAGLINE = "OpenBot Terminal Client"

#: One history file for the whole client, kept next to the user's dotfiles.
HISTORY_FILENAME = ".openbot_cli_history"

#: The core protocol methods delegated to ``RichTuiUI`` when ``rich=True``.
_RICH_DELEGATED = frozenset(
    {
        "start",
        "finish",
        "splash",
        "info",
        "user",
        "bot_started",
        "reply_delta",
        "end_reply",
        "message",
        "ask",
    }
)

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

    def splash(self) -> None:
        """Draw the startup splash. A no-op for the plain renderer."""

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

    def splash(self) -> None:
        # Deliberately empty: the plain path must stay byte-for-byte what it always was,
        # so it never clears the screen and never writes an escape sequence. The splash is
        # a TUI-only nicety (see the module docstring); a "rich" banner here would change
        # the output that pipes, redirection, CI and `--server` attach depend on.
        pass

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
        splash: bool = True,
        rng: random.Random | None = None,
        rich: bool = False,
    ) -> None:
        # The managed full-screen renderer is a separate module (and a separate
        # application); imported only when asked for, so the plain and inline paths
        # never pay for it. ``rich=False`` keeps this class's original inline
        # behaviour, which is the unit-test/backwards-compatibility path.
        if rich:
            from openbot_cli.rich import RichTuiUI

            self._rich = RichTuiUI(
                stream=stream,
                prompt_input=prompt_input,
                prompt_output=prompt_output,
                history_path=history_path,
                splash=splash,
                rng=rng,
            )
            return
        self._rich = None
        # Imported here, not at module scope: the plain renderer must not depend on the
        # library (see the module docstring).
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
        # Resolved by make_ui from --no-splash / OPENBOT_CLI_SPLASH=0, so the session loop
        # never has to look at flags or the environment itself.
        self._splash_enabled = splash
        # Injectable so a test can pin the art; None means the OS-seeded module RNG.
        self._rng = rng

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

    def __getattribute__(self, name: str) -> Any:
        """Send the core UI protocol to the managed renderer when rich=True.

        Intercepting these names keeps one protocol surface: the session does not
        know (or care) which renderer is active, and the inline implementation is
        untouched for the compatibility path.
        """
        if name in _RICH_DELEGATED:
            rich = object.__getattribute__(self, "__dict__").get("_rich")
            if rich is not None:
                return getattr(rich, name)
        return object.__getattribute__(self, name)

    def __getattr__(self, name: str) -> Any:
        """Delegate optional rich state hooks to the managed renderer.

        ``None`` is returned for hooks the inline renderer does not support, so
        the session can capability-gate calls with ``getattr(ui, name, None)``.
        """
        rich = self.__dict__.get("_rich")
        if rich is not None:
            return getattr(rich, name)
        raise AttributeError(name)

    def start(self, thread_id: str, title: str = "") -> None:
        if self._rich is not None:
            self._rich.start(thread_id, title)
            return
        self._print(("class:banner", f"OpenBot session — thread {thread_id}"))
        if title:
            self._print(("class:banner.dim", f"  {title}"))
        self._print(("class:hint", "Type a message and press Enter. /help for commands, /exit to end."))
        self._print(("class:hint", ""))
        self._status = f" thread {thread_id} · /help for commands · Ctrl-C to stop watching "

    def finish(self, message: str) -> None:
        self._print(("class:info", message))

    # -- splash ------------------------------------------------------------

    def splash(self) -> None:
        """Clear the screen and draw one randomly chosen art (rich TUI only).

        Called once by the session loop before the banner; a no-op when the splash was
        suppressed (``--no-splash`` / ``OPENBOT_CLI_SPLASH=0``). Every non-terminal path
        uses :class:`PlainUI`, whose ``splash`` is empty, so the plain output stays
        byte-for-byte what it always was (see the module docstring).

        The clear uses ``prompt_toolkit``'s own output object rather than a literal
        ``\\x1b[2J``: the same ``Vt100_Output`` already renders the prompt, so the
        escape is emitted through the one abstraction that knows the terminal, and a
        dumb/unwritable output can be survived instead of corrupted.
        """
        if not self._splash_enabled:
            return
        # A hostile or closed output must not take the session down before it starts:
        # a missing splash is a cosmetic loss, a crash here is a lost session.
        try:
            self._output.erase_screen()
            self._output.cursor_goto(0, 0)
            self._output.flush()
        except Exception:  # noqa: BLE001 - the splash is cosmetic; never fatal
            return

        self._draw_logo()

    def _draw_logo(self) -> None:
        """Draw one randomly chosen art, or the short banner if none fits."""
        version = f"v{__version__}"
        columns = terminal_columns(self._output)
        art = splash.pick(self._rng)
        # The arts vary in width (42 to ~171 columns), so the gate is per-art: an art is
        # drawn only when the terminal is at least as wide as the art's widest line. A
        # too-wide art would wrap and garble — worse than no art — so it degrades to the
        # one-line banner rather than being clipped or wrapped. An unknown width (0) never
        # qualifies, for the same reason.
        art_width = max((len(line) for line in art.split("\n")), default=0)
        if columns >= art_width:
            # Wide enough for this art: draw it line by line, unstyled so a monochrome or
            # colour-blind terminal sees the same art.
            for line in art.split("\n"):
                self._print(("class:banner", line))
            self._print(("class:banner.dim", f"{LOGO_TAGLINE} {version}"))
        else:
            # Narrow, or an art wider than the terminal: one line cannot wrap or garble.
            self._print(("class:banner", f"{LOGO_SHORT}  {LOGO_TAGLINE} {version}"))
        self._print(("class:hint", "Type /help for commands."))
        self._print(("class:hint", ""))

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


def terminal_columns(output: Any) -> int:
    """The terminal width in columns, or ``0`` when it cannot be determined.

    ``0`` is the "unknown" sentinel and it means *narrow* to every caller: an unknown
    width must never be treated as "wide enough", or the logo would wrap on exactly the
    terminal that could not answer the question. Never raises — a width probe is not
    worth failing a session over.

    The renderer's own ``get_size`` is asked first, because that is the object that will
    actually wrap the text and it is the one a test can pin; only then the process's
    terminal and the stream. (Asking ``os.get_terminal_size()`` first would make the
    result depend on fd 1 rather than on the output being drawn to, which is both less
    accurate and untestable.)
    """
    candidates = (getattr(output, "get_size", None), os.get_terminal_size)
    for probe in candidates:
        if probe is None:
            continue
        try:
            size = probe()
            columns = int(size.columns)
        except (AttributeError, TypeError, ValueError, OSError, NotImplementedError):
            continue
        if columns > 0:
            return columns
    # Last resort: the stream behind the output object, if it has a real fd.
    try:
        return max(int(os.get_terminal_size(output.stdout.fileno()).columns), 0)
    except (AttributeError, TypeError, ValueError, OSError, NotImplementedError):
        return 0


def _plain_requested(plain: bool, env: dict[str, str] | None) -> bool:
    """True when the caller explicitly asked for plain output.

    ``--plain`` and ``OPENBOT_CLI_PLAIN=1`` are the one silent fallback: the user
    chose it, so there is nothing to warn about.
    """
    if plain:
        return True
    environ = os.environ if env is None else env
    return environ.get(PLAIN_ENV) == "1"


def splash_requested(no_splash: bool, env: dict[str, str] | None) -> bool:
    """True when the startup splash should be drawn.

    The splash is on by default and only the rich TUI draws it. ``--no-splash`` turns it
    off, as does ``OPENBOT_CLI_SPLASH=0`` in the environment. Any other value of the
    variable (or none) leaves it on, so only the explicit ``0`` disables it.
    """
    if no_splash:
        return False
    environ = os.environ if env is None else env
    return environ.get(SPLASH_ENV) != "0"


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
    no_splash: bool = False,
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

    ``no_splash`` / ``OPENBOT_CLI_SPLASH=0`` are resolved here, once, and passed to the
    TUI: the renderer decides nothing about flags or the environment, and the session
    loop does not either.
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
        return TuiUI(
            stream=stdout if stdout is not None else sys.stdout,
            splash=splash_requested(no_splash, None),
            rich=True,
        )
    except Exception as e:  # noqa: BLE001 - a broken TUI library must not break the session
        detail = str(e).strip() or "(no message)"
        _notice(stderr, f"rich UI unavailable ({type(e).__name__}: {detail}); using plain output")
        return PlainUI(input_fn=input_fn, output=output)
