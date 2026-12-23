"""Server lifecycle for the terminal client's single-thread session.

The client has exactly two modes, and this module owns both:

* **Owned** (the default): the client starts an OpenBot server *in its own process*
  and shuts it down again when the session ends. It reuses the server the repository
  already ships — the same ASGI app the Electron launcher and ``make dev`` serve
  (``openbot.main:create_app``) — rather than reinventing a launcher. The app is run
  by uvicorn on a background thread, bound to a socket this module pre-binds so the
  port is known before the server starts and is released again on shutdown.

* **Attached** (``--server URL``): the client talks to a server that is already
  running and never touches its lifecycle. Nothing here starts or stops anything in
  that mode.

Why a pre-bound socket rather than ``port=0``: uvicorn would otherwise choose the
port itself, and the client could not build a base URL until the server had already
finished starting. Binding first also means a port collision surfaces as a plain
``OSError`` before any server thread exists, and — because the listening socket is
handed to uvicorn — closing it on shutdown releases the port deterministically.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn

# How long to wait for a freshly started server to answer /api/v1/health.
STARTUP_TIMEOUT_SECONDS = 30.0
# How long to wait for the server thread to finish after should_exit is set.
SHUTDOWN_TIMEOUT_SECONDS = 20.0
# How long a single health probe may take while we wait for startup.
PROBE_TIMEOUT_SECONDS = 1.0

# The app factory is injectable so tests can build an app from a throwaway Settings
# (create_app() otherwise reads the developer's .env and a cached global Settings).
AppFactory = Callable[[], Any]


class ServerStartupError(RuntimeError):
    """The owned server never became healthy (or died while starting)."""


def _default_app_factory() -> Any:
    """Build the real OpenBot ASGI app.

    Imported lazily: importing ``openbot.main`` runs ``load_dotenv`` and builds the
    module-level app, which is wasted work in attached mode and in unit tests that
    inject their own factory.
    """
    from openbot.main import create_app

    return create_app()


def bind_local_socket(host: str = "127.0.0.1", port: int = 0) -> socket.socket:
    """Bind and listen on ``host:port`` (0 = any free port) and return the socket.

    ``SO_REUSEADDR`` is set so a restart in the same session is not blocked by a
    socket in TIME_WAIT, and the socket is non-blocking because uvicorn's event loop
    expects to own the accept loop.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.setblocking(False)
    return sock


@dataclass
class OwnedServer:
    """A server this process started and is therefore responsible for stopping."""

    base_url: str
    host: str
    port: int
    _socket: socket.socket
    _server: uvicorn.Server
    _thread: threading.Thread
    _app: Any

    def stop(self, *, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Stop the server and release its port. Safe to call more than once.

        Order matters. The event bus is closed first: an open SSE connection never
        drains on its own, and uvicorn waits for connections to drain before it runs
        the lifespan shutdown, so without this the join below would hang until the
        timeout (the same reason ``openbot.main`` installs its uvicorn exit hook).
        """
        services = getattr(getattr(self._app, "state", None), "services", None)
        bus = getattr(services, "bus", None)
        if bus is not None:
            bus.close()
        self._server.should_exit = True
        self._thread.join(timeout=timeout)
        # uvicorn closes the sockets it was handed, but a socket that never reached
        # the server (startup failed) would otherwise leak the port for this process.
        try:
            self._socket.close()
        except OSError:  # pragma: no cover - already closed by uvicorn
            pass

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


def start_owned_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    app_factory: AppFactory | None = None,
    startup_timeout: float = STARTUP_TIMEOUT_SECONDS,
    log_level: str = "warning",
) -> OwnedServer:
    """Start an OpenBot server in a background thread and wait until it is healthy.

    Raises :class:`ServerStartupError` if the thread dies or the health probe never
    succeeds; the socket is closed before raising so a failed start leaks nothing.
    """
    factory = app_factory or _default_app_factory
    sock = bind_local_socket(host, port)
    bound_port = sock.getsockname()[1]

    # Settings reads this to make a local PUBLIC_URL follow the port this server
    # actually listens on (config.Settings._local_public_url_follows_listen_port). It is
    # only needed while the app is being built, so it does not leak into the caller's
    # environment (which would, e.g., affect a server attached to later in the same
    # process).
    previous = os.environ.get("OPENBOT_LISTEN_PORT")
    os.environ["OPENBOT_LISTEN_PORT"] = str(bound_port)
    try:
        app = factory()
    finally:
        if previous is None:
            os.environ.pop("OPENBOT_LISTEN_PORT", None)
        else:
            os.environ["OPENBOT_LISTEN_PORT"] = previous

    config = uvicorn.Config(app, host=host, port=bound_port, log_level=log_level)
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run,
        kwargs={"sockets": [sock]},
        name="openbot-cli-server",
        daemon=True,
    )
    thread.start()

    base_url = f"http://{host}:{bound_port}"
    if not _wait_for_health(base_url, thread, startup_timeout):
        server.should_exit = True
        thread.join(timeout=SHUTDOWN_TIMEOUT_SECONDS)
        sock.close()
        raise ServerStartupError(
            f"the OpenBot server did not answer {base_url}/api/v1/health "
            f"within {startup_timeout:.0f}s"
        )
    return OwnedServer(
        base_url=base_url,
        host=host,
        port=bound_port,
        _socket=sock,
        _server=server,
        _thread=thread,
        _app=app,
    )


def _wait_for_health(base_url: str, thread: threading.Thread, timeout: float) -> bool:
    """Poll ``/api/v1/health`` until it answers, the thread dies, or we time out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return False
        try:
            resp = httpx.get(f"{base_url}/api/v1/health", timeout=PROBE_TIMEOUT_SECONDS)
        except httpx.HTTPError:
            time.sleep(0.1)
            continue
        if resp.status_code == 200:
            return True
        time.sleep(0.1)
    return False


def check_attached_server(base_url: str, api_key: str | None = None) -> None:
    """Verify an attached server answers, so a bad URL fails before the REPL opens.

    Only the public ``/api/v1/health`` route is probed: it needs no API key, so this
    distinguishes "wrong URL / nothing listening" from "the key is wrong", and the
    latter surfaces as a normal request error once a message is sent.
    """
    from openbot_cli.client import OpenBotClient, OpenBotClientError

    try:
        OpenBotClient(base_url=base_url, api_key=api_key).ping()
    except (OpenBotClientError, httpx.HTTPError) as e:
        raise ServerStartupError(f"could not reach the OpenBot server at {base_url}: {e}") from e
