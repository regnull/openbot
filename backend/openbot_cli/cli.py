"""Interactive terminal client for OpenBot.

``openbot_cli`` runs exactly one thing: a single-thread interactive session. Bare,
it starts an OpenBot server in this process, opens one new thread, and drops you
into an interactive session where you talk to the bots the same way you do in the
Electron UI. With ``--server URL`` it attaches to a server that is already running
instead of starting one. When you leave (``/exit``, Ctrl-C, Ctrl-D) the session ends
and, in the owned case, the server is shut down again — no orphan process or port.

The session uses an interactive TUI (``prompt_toolkit``) when stdin and stdout are a
terminal, and the original plain line output otherwise (pipes, redirection, CI, or
``--plain``) — see :mod:`openbot_cli.ui`. An unexpected downgrade (half a terminal, or a
TUI that cannot build) prints one reason to stderr instead of silently going plain.

The console script is ``openbot_cli``; the plain ``openbot`` command belongs to the
repository-root Electron launcher and must not be shadowed (see backend/pyproject.toml).
"""

from __future__ import annotations

import sys

import click

from openbot_cli.client import OpenBotClient, OpenBotClientError
from openbot_cli.repl import run_session
from openbot_cli.session import (
    OwnedServer,
    ServerPreflightError,
    ServerStartupError,
    check_attached_server,
    enter_config_directory,
    preflight_owned_server,
    start_owned_server,
)
from openbot_cli.ui import make_ui

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

# The thread the session opens. An empty title lets the server auto-name it (a
# timestamp), exactly like the UI's "New thread" button.
THREAD_TITLE = ""

HELP_EPILOG = """\
Examples:
  openbot_cli                              Start a local server and one interactive thread.
  openbot_cli --server http://host:8000    Use an existing server instead.
  openbot_cli --server http://host:8000 --api-key KEY
  openbot_cli --plain                      Force plain line output (no TUI).
  openbot_cli --no-splash                  Keep the TUI but skip the startup splash.

When stdin and stdout are a terminal, the interactive session is a managed
full-screen TUI: a persistent thread/usage header, a scrollable Markdown transcript,
an editable composer with history, and an always-visible activity footer that reports
live status and event-stream health. PgUp/PgDn scroll the transcript; Ctrl-C at the
composer ends the session, while Ctrl-C during a turn stops following that reply. It
opens with an ASCII-art splash — one of several arts, chosen at random each launch;
--no-splash (or OPENBOT_CLI_SPLASH=0) turns that off. Piped, redirected or run in CI
the session falls back to plain line output, so scripting is unaffected; --plain forces
that fallback, as does OPENBOT_CLI_PLAIN=1.

The plain fallback is quiet for those intended cases. If the TUI was expected but could
not be used — only one of stdin/stdout is a terminal, or prompt_toolkit is missing or
fails to start — one line explaining why is written to stderr, so a downgrade is never
silent.

The server this command starts writes its log to a file instead of the terminal, so the
session is never interleaved with server output. The file is the server's own LOG_FILE
(<state dir>/logs/openbot.log beside the SQLite database by default); --log-file PATH or
OPENBOT_CLI_LOG_FILE overrides it, and the path that was used is printed at startup.

Exit with /exit or Ctrl-D, or Ctrl-C while the composer is at a prompt (an idle
Ctrl-C between turns also ends the session). A server this command started is stopped
again on exit; a server given with --server is left running.
"""


@click.command(context_settings=CONTEXT_SETTINGS, epilog=HELP_EPILOG)
@click.option(
    "--server",
    "server",
    metavar="URL",
    default=None,
    help="Attach to a server already running at URL instead of starting one.",
)
@click.option(
    "--api-key",
    "api_key",
    default=None,
    help="API key for the server (only needed when the server requires one).",
)
@click.option(
    "--port",
    "port",
    type=int,
    default=0,
    show_default=True,
    help="Port for the server this command starts (0 = pick a free one). Not allowed with --server.",
)
@click.option(
    "--plain",
    "plain",
    is_flag=True,
    default=False,
    help="Force plain line output instead of the interactive TUI (default when not a terminal).",
)
@click.option(
    "--no-splash",
    "no_splash",
    is_flag=True,
    default=False,
    help="Skip the startup ASCII-art splash (rich TUI only; the splash is on by default).",
)
@click.option(
    "--log-file",
    "log_file",
    metavar="PATH",
    default=None,
    help=(
        "Where the server this command starts writes its log "
        "(default: the server's own LOG_FILE, <state dir>/logs/openbot.log). "
        "OPENBOT_CLI_LOG_FILE sets the same thing. Not allowed with --server."
    ),
)
def cli(
    server: str | None,
    api_key: str | None,
    port: int,
    plain: bool,
    no_splash: bool,
    log_file: str | None,
) -> None:
    """Talk to a team of OpenBot bots in one interactive terminal thread."""
    out = click.echo
    owned: OwnedServer | None = None
    code = 0

    # `--port` only means something for a server this command starts. Saying so beats
    # silently ignoring it, which would leave the user thinking they had chosen a port.
    if server is not None and port != 0:
        raise click.UsageError("--port only applies to the server this command starts; drop it when using --server")
    # Same reasoning for --log-file: attached mode starts nothing, so there is no server log
    # of ours to redirect -- the server we attached to writes wherever its operator put it.
    if server is not None and log_file is not None:
        raise click.UsageError(
            "--log-file only applies to the server this command starts; drop it when using --server"
        )

    if server is None:
        enter_config_directory()
        # Check what we can prove before binding anything: a broken interpreter or a
        # missing sqlite-vec is knowable now, and a clear message beats a 30s timeout.
        try:
            preflight_owned_server()
        except ServerPreflightError as e:
            raise click.ClickException(str(e)) from e
        try:
            owned = start_owned_server(port=port, log_file=log_file)
        except (ServerStartupError, OSError) as e:
            raise click.ClickException(f"could not start an OpenBot server: {e}") from e
        base_url = owned.base_url
        out(f"Started a local OpenBot server at {base_url}")
        # Say where the server's log went. Owned mode sends every server record to a file
        # (that is what keeps this terminal clean), so the path has to be discoverable
        # without reading session.py -- and a failure to open it is already reported on
        # stderr by start_owned_server, which leaves log_file None.
        if owned.log_file is not None:
            out(f"Server log: {owned.log_file}")
    else:
        base_url = server.rstrip("/")
        try:
            check_attached_server(base_url, api_key)
        except ServerStartupError as e:
            raise click.ClickException(str(e)) from e

    try:
        client = OpenBotClient(base_url=base_url, api_key=api_key)
        try:
            thread = client.create_thread(title=THREAD_TITLE, handles=[])
        except OpenBotClientError as e:
            raise click.ClickException(f"could not open a new thread: {e}") from e
        thread_id = thread["id"]
        if owned is not None:
            out(f"Owned server: {base_url} (stopped when you exit)")
        out(f"Thread: {thread_id}\n")
        # The renderer is chosen here, once: the TUI when both streams are a terminal,
        # the plain line output otherwise (see openbot_cli.ui.make_ui). `input_fn` and
        # `output` are still handed to run_session so a caller that injects them — and
        # the plain fallback — keep working unchanged.
        ui = make_ui(plain=plain, no_splash=no_splash, input_fn=input, output=out)
        code = run_session(
            client,
            thread_id,
            title=thread.get("title", ""),
            ui=ui,
            input_fn=input,
            output=out,
        )
    finally:
        if owned is not None:
            owned.stop()
            out("Local server stopped.")
    sys.exit(code)


if __name__ == "__main__":  # pragma: no cover - `python -m openbot_cli.cli`
    cli()
