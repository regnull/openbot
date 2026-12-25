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

The server's *logging* is the third thing owned mode has to take care of. Left alone, the
console handler ``openbot.logsetup`` installs (and uvicorn's own stderr/stdout handlers)
write every startup line, warning and HTTP error straight through the middle of the
interactive session. Owned mode redirects all of it to a file instead
(:func:`redirect_server_logging`, :func:`resolve_log_file`); attached mode touches no
logging at all — a server we did not start writes its log wherever its own operator put it.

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

import logging
import os
import socket
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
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

#: The log file used when the server's own ``Settings`` cannot be read at all (an unreadable
#: ``.env``, say). It reuses the convention that already exists rather than inventing one:
#: the same ``<state dir>/logs/openbot.log`` shape, rooted at ``~`` because no root is known.
DEFAULT_SERVER_LOG_FILE = (".openbot", "logs", "openbot.log")

#: Env override for the owned server's log file, the counterpart of the ``--log-file`` flag
#: (mirrors the ``--plain`` / ``OPENBOT_CLI_PLAIN`` pairing in ``openbot_cli.ui``).
LOG_FILE_ENV = "OPENBOT_CLI_LOG_FILE"

#: Loggers whose records must never reach the terminal in owned mode. ``openbot`` covers the
#: server's own lines; the ``uvicorn`` ones cover the server framework's (its default config
#: points ``uvicorn`` at stderr and ``uvicorn.access`` at stdout).
_SERVER_LOGGERS = ("openbot", "uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")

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


def resolve_log_file(explicit: str | None = None, env: dict[str, str] | None = None) -> Path:
    """The file an owned server's log goes to, in precedence order:

    1. the ``--log-file PATH`` flag,
    2. ``OPENBOT_CLI_LOG_FILE`` in the environment,
    3. ``LOG_FILE`` as the *server* itself resolves it — which is the convention that already
       exists for exactly this purpose: ``<state dir>/logs/openbot.log`` beside a SQLite
       database (``<root>/.openbot/logs/openbot.log``), else ``logs/openbot.log``, and
       ``LOG_FILE=`` in ``.env`` wins over both (``Settings._default_log_file``),
    4. ``~/.openbot/logs/openbot.log`` — only when the settings cannot be read at all (an
       unreadable ``.env``, say). Same ``<state dir>/logs/openbot.log`` shape as above, rooted
       at ``~`` because no root directory is known; a separate convention here would be a
       second log nobody finds.

    Delegating to ``Settings`` rather than re-deriving the path here is deliberate. The
    server writes its records to that file already, so pointing the CLI at the same place
    keeps one log per install instead of a second one nobody knows about; it also keeps the
    two in step for free when ``LOG_FILE`` or the root directory changes. ``Settings`` is
    read lazily, and a failure to read it is a fallback rather than an error — the caller is
    about to start a server and needs a log path either way.
    """
    if explicit:
        return Path(explicit).expanduser()
    environ = os.environ if env is None else env
    from_env = environ.get(LOG_FILE_ENV)
    if from_env:
        return Path(from_env).expanduser()
    try:
        from openbot.config import Settings

        return Path(Settings().log_file).expanduser()
    except Exception:  # noqa: BLE001 - any settings failure falls back to a plain default
        return Path.home().joinpath(*DEFAULT_SERVER_LOG_FILE)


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
    #: The file the server's log records are being written to (``None`` when the log file
    #: could not be opened and a warning was issued instead), and the redirect that has to be
    #: undone on shutdown.
    log_file: Path | None = None
    _log_redirect: ServerLogRedirect | None = None

    def stop(self, *, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Stop the server and release its port. Safe to call more than once.

        Order matters. The event bus is closed first: an open SSE connection never
        drains on its own, and uvicorn waits for connections to drain before it runs
        the lifespan shutdown, so without this the join below would hang until the
        timeout (the same reason ``openbot.main`` installs a uvicorn exit hook).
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
        if self._log_redirect is not None:
            self._log_redirect.restore()
            self._log_redirect = None

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


@dataclass
class ServerLogRedirect:
    """A logging redirection that can be undone.

    :func:`redirect_server_logging` rewires process-global loggers — it detaches their
    handlers and turns ``propagate`` off — and that is precisely what keeps a session clean.
    It is also why the change has to be reversible: left in place, a run that owned a server
    would permanently reconfigure logging for whatever came next in the same process. In
    practice that is a second CLI session, an embedder, or a test suite whose ``caplog``
    captures records by letting them propagate up to the root logger (which no longer
    happens once ``openbot.propagate`` is ``False``).

    Nothing detached here is closed, so every handler the server installed can be put back
    exactly as it was; only a file sink this redirect created itself is closed, and only
    after it has been detached.
    """

    #: Per logger name: the handlers and the ``propagate`` flag in place before the redirect.
    _previous: dict[str, tuple[list[logging.Handler], bool]] = field(default_factory=dict)
    #: The file sink this redirect created (and therefore owns) — ``None`` when the server's
    #: own file handler was reused instead, since that one belongs to the app.
    _owned_handler: logging.Handler | None = None

    def restore(self) -> None:
        """Put the loggers back exactly as they were. Safe to call more than once."""
        for name, (handlers, propagate) in self._previous.items():
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                if handler not in handlers:
                    logger.removeHandler(handler)
            for handler in handlers:
                if handler not in logger.handlers:
                    logger.addHandler(handler)
            logger.propagate = propagate
        self._previous.clear()
        if self._owned_handler is not None:
            try:
                self._owned_handler.close()
            except OSError:  # pragma: no cover - closing a log file is best-effort
                pass
            self._owned_handler = None


def _server_file_handler(path: Path) -> logging.Handler | None:
    """The file sink ``openbot.logsetup`` already installed for the server — but only when it
    writes to exactly ``path``.

    Reusing it is what keeps this from inventing a second log: the server's own
    ``configure_logging`` writes every record — including the DEBUG detail the file is there
    for — to ``settings.log_file``, and it already mirrors uvicorn's loggers onto the same
    handler. The console sink beside it is the one that has to go.

    The path check matters: ``--log-file`` (and ``OPENBOT_CLI_LOG_FILE``) must *win* over the
    server's configured file, so a handler aimed elsewhere is not reused — otherwise the
    override would be silently ignored and the records would land in the server's own file
    while the user watched the path they asked for stay empty.
    """
    from openbot.logsetup import _OpenBotFileHandler

    wanted = _same_file(path)
    for handler in logging.getLogger("openbot").handlers:
        if isinstance(handler, _OpenBotFileHandler) and _same_file(handler.baseFilename) == wanted:
            return handler
    return None


def _same_file(path: Path | str) -> str:
    """A comparable identity for a log path: absolute, but *not* resolved.

    ``Path.resolve()`` would follow a symlink to whatever the file currently points at,
    while the handler stores the path it was given verbatim. Comparing ``abspath`` on both
    sides keeps a relative ``--log-file`` equal to the absolute name the handler records,
    without making a symlinked log file look like a different one.
    """
    return os.path.abspath(os.fspath(path))


def _make_file_handler(path: Path) -> logging.Handler:
    """Build a rotating file sink matching the server's own, for the case where the app never
    got as far as installing one (a factory that raises before ``configure_logging``, or an
    app with no ``openbot.logsetup`` on its path).

    The rotation limits and format are taken from ``openbot.logsetup`` rather than repeated,
    so a CLI-owned log and a server-owned one look the same.
    """
    from openbot.logsetup import BACKUP_COUNT, FILE_FORMAT, MAX_BYTES

    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(FILE_FORMAT))
    return handler


def open_log_file(path: Path) -> logging.Handler:
    """Open ``path`` for appending, creating its parent directory, or raise ``OSError``.

    The point of the probe is that a missing directory or a permission problem surfaces
    *here*, while we are still in a position to print one clear line and carry on with the
    terminal intact — rather than as a traceback out of a logging call on the server's
    thread, or as the "logging is broken" silence people actually hit.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    return _make_file_handler(path)


def redirect_server_logging(path: Path) -> ServerLogRedirect:
    """Send every server log record to ``path``, and nothing to the terminal.

    Called once, after the app has been built (so its ``configure_logging`` has already run
    and installed the file sink we may want to keep) and before the server starts serving.

    * The server's own file handler is reused when it already writes to ``path``; otherwise
      one aimed at ``path`` is created, so there is always somewhere for the records to go —
      and they always go where the caller asked, never to a different file the server picked.
    * Every other handler is detaching from the ``openbot`` and ``uvicorn`` loggers. That is
      what silences the terminal: the console ``StreamHandler`` ``openbot.logsetup`` installs,
      plus uvicorn's ``default`` (stderr) and ``access`` (stdout) handlers. They are only
      *detached*, never closed: :meth:`ServerLogRedirect.restore` puts them back when the
      session ends, and closing a live ``StreamHandler`` would break the server that owns it.
    * ``propagate`` is turned off, so a record cannot escape to a root logger a host
      application may have configured for the terminal.

    The returned :class:`ServerLogRedirect` undoes all of it; :class:`OwnedServer` calls it on
    stop. Silencing the loggers without a way back would leave this process — a second CLI
    session, an embedding application, a test suite — with logging it never asked for.
    """
    redirect = ServerLogRedirect()
    keep = _server_file_handler(path)
    if keep is None:
        keep = redirect._owned_handler = _make_file_handler(path)

    for name in _SERVER_LOGGERS:
        logger = logging.getLogger(name)
        redirect._previous[name] = (list(logger.handlers), logger.propagate)
        for handler in list(logger.handlers):
            if handler is keep:
                continue
            logger.removeHandler(handler)
        if keep not in logger.handlers:
            logger.addHandler(keep)
        # Never hand a record to a root logger that may print it to the terminal.
        logger.propagate = False

    return redirect


def start_owned_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    app_factory: AppFactory | None = None,
    startup_timeout: float = STARTUP_TIMEOUT_SECONDS,
    log_level: str = "warning",
    log_file: Path | str | None = None,
    warning_stream: Any = None,
) -> OwnedServer:
    """Start an OpenBot server in a background thread and wait until it is healthy.

    Every server log record is sent to a file rather than the terminal (see
    :func:`resolve_log_file` and :func:`redirect_server_logging`), so the interactive
    session stays clean. When that file cannot be opened the server still starts: the
    failure is reported as one line on ``warning_stream`` (stderr by default) and the
    terminal simply keeps whatever the server would have written.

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

    # The app has now had its chance to install its own logging (openbot.logsetup's console
    # and file sinks). Replace the console one with the file: this is the line that keeps
    # startup warnings and every later server line out of the user's session.
    destination = Path(log_file) if log_file is not None else resolve_log_file()
    redirect: ServerLogRedirect | None = None
    try:
        # Probe the file first so an unopenable path fails here, where it is a warning, rather
        # than on the server's thread after the session has taken over the terminal. This probe
        # handler is closed immediately; redirect_server_logging opens the real one.
        probe = open_log_file(destination)
    except OSError as e:
        destination = None
        _warn_log_file(warning_stream, e)
    else:
        probe.close()
        redirect = redirect_server_logging(destination)

    # The recorder wraps the app so the *original* lifespan traceback is available if
    # startup dies (uvicorn would otherwise reduce it to a logged error plus sys.exit(3)).
    recorder = _LifespanFailureRecorder(app)
    # log_config=None: uvicorn's own config installs a stderr handler for `uvicorn` and a
    # stdout one for `uvicorn.access`, which would undo the redirect above and put server
    # lines (and every HTTP access line) back on the terminal. Its `log_level` still applies
    # to the uvicorn loggers, which now have only the file sink.
    config = uvicorn.Config(recorder, host=host, port=bound_port, log_level=log_level, log_config=None)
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
        if redirect is not None:
            redirect.restore()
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
        log_file=destination,
        _log_redirect=redirect,
    )


def _warn_log_file(stream: Any, error: OSError) -> None:
    """One line saying the server's log file could not be opened, and where it was meant to go.

    Written to stderr, never raising: this must not be able to take a working session down,
    and stdout may be carrying the plain transcript. The message names the path so the user
    can fix the directory or permissions, and says what happens meanwhile, so the (noisier)
    terminal is not a surprise.
    """
    from openbot_cli.ui import _notice

    _notice(
        stream if stream is not None else sys.stderr,
        f"could not write the server log ({error}); it will stay on the terminal",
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
