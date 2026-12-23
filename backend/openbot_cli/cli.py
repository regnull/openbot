"""Interactive terminal client for OpenBot.

``openbot_cli`` runs exactly one thing: a single-thread interactive session. Bare,
it starts an OpenBot server in this process, opens one new thread, and drops you
into a REPL where you talk to the bots the same way you do in the Electron UI.
With ``--server URL`` it attaches to a server that is already running instead of
starting one. When you leave (``/exit``, Ctrl-C, Ctrl-D) the session ends and, in
the owned case, the server is shut down again — no orphan process or port.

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

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

# The thread the session opens. An empty title lets the server auto-name it (a
# timestamp), exactly like the UI's "New thread" button.
THREAD_TITLE = ""

HELP_EPILOG = """\
Examples:
  openbot_cli                              Start a local server and one interactive thread.
  openbot_cli --server http://host:8000    Use an existing server instead.
  openbot_cli --server http://host:8000 --api-key KEY

Exit with /exit (or Ctrl-C / Ctrl-D). A server this command started is stopped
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
def cli(server: str | None, api_key: str | None, port: int) -> None:
    """Talk to a team of OpenBot bots in one interactive terminal thread."""
    out = click.echo
    owned: OwnedServer | None = None
    code = 0

    # `--port` only means something for a server this command starts. Saying so beats
    # silently ignoring it, which would leave the user thinking they had chosen a port.
    if server is not None and port != 0:
        raise click.UsageError("--port only applies to the server this command starts; drop it when using --server")

    if server is None:
        enter_config_directory()
        # Check what we can prove before binding anything: a broken interpreter or a
        # missing sqlite-vec is knowable now, and a clear message beats a 30s timeout.
        try:
            preflight_owned_server()
        except ServerPreflightError as e:
            raise click.ClickException(str(e)) from e
        try:
            owned = start_owned_server(port=port)
        except (ServerStartupError, OSError) as e:
            raise click.ClickException(f"could not start an OpenBot server: {e}") from e
        base_url = owned.base_url
        out(f"Started a local OpenBot server at {base_url}")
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
        code = run_session(
            client,
            thread_id,
            title=thread.get("title", ""),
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
