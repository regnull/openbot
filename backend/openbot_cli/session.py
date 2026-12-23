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

Failing *well* is part of the job here, because this is the one place a user meets a
broken install. Two layers, in order:

* :func:`preflight_owned_server` refuses to start at all for configurations we can
  prove will not work (currently: a Python whose SQLite cannot load extensions, which
  the vector store needs) and prints the fix instead of a traceback.
* if startup still dies, :class:`ServerStartupError` carries the real exception and the
  lifespan traceback, so the CLI reports *that* rather than a bare health timeout. A
  crash swallowed into "did not answer within 30s" sends people hunting for a network
  problem while the actual fault is in the interpreter.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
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


class ServerPreflightError(RuntimeError):
    """The owned server cannot possibly start with this interpreter/config.

    Raised *before* anything is bound or built, with a message written for the user:
    what is wrong, why it matters, and the exact commands that fix it. The CLI turns
    this into a clean ``ClickException`` rather than a traceback.
    """


# The exact incantation that rebuilds a pyenv Python with loadable SQLite extensions.
# `brew --prefix` is used rather than a literal /opt/homebrew or /usr/local so this
# works on both Apple Silicon and Intel macOS (a hard-coded path is the usual reason
# the rebuild silently does not help).
SQLITE_EXTENSION_REBUILD = """\
  brew install sqlite openssl
  PYTHON_CONFIGURE_OPTS="--enable-loadable-sqlite-extensions --with-openssl=$(brew --prefix openssl)" \\
  LDFLAGS="-L$(brew --prefix sqlite)/lib" \\
  CPPFLAGS="-I$(brew --prefix sqlite)/include" \\
  pyenv install <your-python-version>
  cd backend && uv pip install -e .   # or: pip install -e ."""

SQLITE_EXTENSION_VERIFY = """\
  python -c "import sqlite3; sqlite3.connect(':memory:').enable_load_extension(True)"
"""


def _probe_sqlite_connection() -> Any:
    """The connection the preflight probes. A module-level seam so tests can supply an
    object that stands in for a Python built without loadable-extension support
    (``delattr`` on the C type is not possible, and patching ``sqlite3`` globally would
    affect unrelated tests)."""
    return sqlite3.connect(":memory:")


def _check_sqlite_extensions() -> None:
    """Refuse to start when this Python's ``sqlite3`` cannot load extensions.

    LangGraph's SQLite store loads the bundled ``sqlite-vec`` extension whenever an
    embedding model is configured (``openbot.runtime.persistence.open_langgraph_backends``
    → ``AsyncSqliteStore.setup()`` → ``conn.enable_load_extension(True)``). A CPython
    built without ``--enable-loadable-sqlite-extensions`` — common for pyenv and the
    python.org macOS installers — has no such attribute at all, so the server dies
    inside its lifespan and the user only ever sees a health timeout. Checking here
    turns a 30-second mystery into an immediate, actionable message.

    The probe is deliberately narrow: the method's existence, then a real load of
    ``sqlite-vec``. Anything else about the database (path, permissions, migrations) is
    the server's business, and pre-empting it here would mean duplicating startup.
    """
    conn = _probe_sqlite_connection()
    try:
        if not hasattr(conn, "enable_load_extension"):
            raise ServerPreflightError(
                "this Python's sqlite3 module was built without loadable-extension support, "
                "which OpenBot's vector memory store (sqlite-vec) requires.\n"
                "Rebuild the interpreter with the feature enabled, then reinstall dependencies:\n\n"
                f"{SQLITE_EXTENSION_REBUILD}\n\n"
                "Verify it took (no output means good):\n\n"
                f"{SQLITE_EXTENSION_VERIFY}"
            )
        conn.enable_load_extension(True)
        try:
            try:
                import sqlite_vec
            except ImportError as e:
                raise ServerPreflightError(
                    f"the sqlite-vec package is missing ({e}), so OpenBot's vector memory store "
                    "cannot start. Reinstall the backend's dependencies:\n\n"
                    "  cd backend && uv sync   # or: uv pip install -e . / pip install -e ."
                ) from e
            conn.load_extension(sqlite_vec.loadable_path())
        except (AttributeError, sqlite3.Error, OSError) as e:
            raise ServerPreflightError(
                "this Python's sqlite3 module cannot load the sqlite-vec extension "
                f"({type(e).__name__}: {e}), which OpenBot's vector memory store requires.\n"
                "Rebuild the interpreter with loadable-extension support, then reinstall dependencies:\n\n"
                f"{SQLITE_EXTENSION_REBUILD}\n\n"
                "Verify it took (no output means good):\n\n"
                f"{SQLITE_EXTENSION_VERIFY}"
            ) from e
        finally:
            conn.enable_load_extension(False)
    finally:
        conn.close()


def _database_url() -> str:
    """The configured database URL, as a seam for tests.

    Imported lazily: ``openbot.config`` reads the developer's ``.env`` and builds a
    cached ``Settings``, which is wasted work in attached mode and in unit tests that
    never touch the database.
    """
    from openbot.config import Settings

    return Settings().database_url


def enter_config_directory() -> None:
    """Move to the directory of the ``.env`` the server will read, if there is one.

    The app looks for ``.env`` upwards from the working directory, but the relative paths in it
    (database, workspace, secret key) resolve against the working directory itself. Started from
    ``backend/``, that combination read the repository's ``.env`` yet created an empty database in
    ``backend/.openbot``: no bots, no provider keys. The other launchers run from the repository root.
    """
    from dotenv import find_dotenv

    dotenv = find_dotenv(usecwd=True)
    if dotenv:
        os.chdir(Path(dotenv).parent)


def check_database_not_in_use(url: str) -> None:
    """Refuse to start on a SQLite database another OpenBot server has open.

    A starting server takes every open run in its database for a leftover of a crash and fails it
    (``ActorSystem.start``), so a second server would kill the first one's live work.

    In WAL mode every open connection, even an idle one, holds a shared lock on the database file, so
    an exclusive lock can only be had when nobody else is there. It is released again at once and
    nothing is written. The LangGraph database is probed too: the server keeps that one open throughout.
    """
    from sqlalchemy.engine import make_url

    database = make_url(url).database if url.startswith("sqlite") else None
    if not database or database == ":memory:":
        return
    path = Path(database)
    for file in (path, path.with_suffix(".langgraph.db")):
        if file.is_file() and _is_locked(file):
            raise ServerPreflightError(
                f"another OpenBot server is already using {path.resolve()}.\n"
                "A second server on the same database would interrupt its running bots. Attach to it instead:\n\n"
                "  openbot_cli --server http://127.0.0.1:<port>\n\n"
                "(the desktop app's backend usually listens on 8001, `make backend` on 8000), or stop it first."
            )


def _is_locked(file: Path) -> bool:
    conn = sqlite3.connect(file, timeout=0, isolation_level=None)
    try:
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as e:
        # Any other fault (unreadable file, ...) is the server's to report.
        return "locked" in str(e)
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()
    return False


def preflight_owned_server() -> None:
    """Check everything we can prove about a to-be-started server, before starting it.

    Called by the CLI just before :func:`start_owned_server` in owned mode. Cheap and
    side-effect free apart from reading settings; raises :class:`ServerPreflightError`
    with a user-facing message when startup is doomed.

    The ``sqlite3`` check is scoped to a SQLite ``database_url``, mirroring the branch in
    :func:`openbot.runtime.persistence.open_langgraph_backends`: a Postgres deployment
    never opens the SQLite store, so ``sqlite-vec`` is not on its path and telling the
    operator to rebuild their interpreter would be a false alarm about a machine that is
    not even involved. Unlike ``embedding_model`` — a database-stored tunable, applied
    before the store opens, and therefore unknowable here — ``database_url`` resolves
    before the server starts, so this is a fact rather than a guess.

    Within SQLite the check is deliberately *not* narrowed to "an embedding model is
    configured": an embedding model may come from the database, so the check fails closed
    on the one backend where the extension is actually loaded. See the README's
    troubleshooting section.
    """
    url = _database_url()
    if not url.startswith("sqlite"):
        return
    _check_sqlite_extensions()
    check_database_not_in_use(url)


def _describe_failure(primary: BaseException | None, lifespan_error: str | None) -> str:
    """Build the user-facing explanation of a failed startup from what we captured.

    The lifespan traceback is preferred: it is Starlette's own formatted traceback of the
    exception raised inside the app's startup, which is where the real fault is. The
    thread's own exception is usually just uvicorn's ``SystemExit(3)`` wrapper, so it is
    the fallback rather than the headline.
    """
    if lifespan_error:
        return lifespan_error.strip()
    if primary is not None:
        return "".join(traceback.format_exception(primary)).strip()
    return ""


def describe_startup_failure(
    *,
    health_url: str,
    timeout: float,
    failure: BaseException | None,
    lifespan_traceback: str | None,
) -> str:
    """A user-facing report of a failed owned-server start.

    Always names the health URL that never answered; when a concrete exception was
    captured, that exception (and its traceback) is the headline. The generic
    "did not answer within Ns" wording is used *only* when nothing concrete was
    captured, so a real crash is never hidden behind a timeout message.
    """
    detail = _describe_failure(failure, lifespan_traceback)
    if not detail:
        return (
            f"the OpenBot server did not answer {health_url} within {timeout:.0f}s "
            "and reported no error"
        )
    # The last line of a traceback is the exception itself; lead with it so the cause is
    # visible before the frames, then show the whole traceback for context.
    cause = detail.splitlines()[-1]
    indented = "\n".join(f"    {line}" for line in detail.splitlines())
    return (
        f"the OpenBot server failed to start:\n"
        f"  {cause}\n"
        f"  health check that never answered: {health_url}\n"
        f"  full traceback:\n{indented}"
    )


class _LifespanFailureRecorder:
    """ASGI wrapper that captures the app's lifespan-startup failure message.

    Starlette's ``Router.lifespan`` catches the exception raised by the app's startup and
    sends ``lifespan.startup.failed`` with ``traceback.format_exc()`` before re-raising —
    and uvicorn logs that message and then ``sys.exit(3)``s the server thread. Sitting in
    front of the app is the only way to get the *original* traceback rather than
    uvicorn's wrapper, and it is deliberately transparent: every message is forwarded
    untouched, so the server's behaviour is unchanged.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self.lifespan_traceback: str | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "lifespan":
            await self.app(scope, receive, send)
            return

        async def capture(message: dict) -> None:
            if message.get("type") in ("lifespan.startup.failed", "lifespan.shutdown.failed"):
                self.lifespan_traceback = message.get("message") or self.lifespan_traceback
            await send(message)

        await self.app(scope, receive, capture)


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
    succeeds; the socket is closed before raising so a failed start leaks nothing. The
    error carries the real exception and the app's lifespan traceback whenever one was
    captured, so callers can report the cause rather than a bare timeout.

    Callers should run :func:`preflight_owned_server` first: it rejects configurations
    that are known not to work *before* a socket is bound.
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

    # The recorder wraps the app so the *original* lifespan traceback is available if
    # startup dies (uvicorn would otherwise reduce it to a logged error plus sys.exit(3)).
    recorder = _LifespanFailureRecorder(app)
    config = uvicorn.Config(recorder, host=host, port=bound_port, log_level=log_level)
    server = uvicorn.Server(config)
    failure: list[BaseException] = []

    def run() -> None:
        # uvicorn's own failure mode for a dead lifespan is sys.exit(3); catching
        # BaseException here means SystemExit is recorded rather than lost with the thread.
        try:
            server.run(sockets=[sock])
        except BaseException as e:  # noqa: BLE001 - recorded and reported to the user
            failure.append(e)

    thread = threading.Thread(target=run, name="openbot-cli-server", daemon=True)
    thread.start()

    base_url = f"http://{host}:{bound_port}"
    if not _wait_for_health(base_url, thread, startup_timeout):
        server.should_exit = True
        thread.join(timeout=SHUTDOWN_TIMEOUT_SECONDS)
        sock.close()
        raise ServerStartupError(
            describe_startup_failure(
                health_url=f"{base_url}/api/v1/health",
                timeout=startup_timeout,
                failure=failure[0] if failure else None,
                lifespan_traceback=recorder.lifespan_traceback,
            )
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
