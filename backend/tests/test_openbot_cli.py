"""Tests for the OpenBot terminal client.

Two flavours of test live here:

* the HTTP client and the REPL are driven with a mocked transport
  (``httpx.MockTransport``) or a fake client object, so nothing needs a real server;
* the server lifecycle (``openbot_cli.session``) is exercised for real: a small ASGI
  app is run by uvicorn on a pre-bound socket on a background thread, and the
  assertions cover health, shutdown and — the point of the exercise — that the port
  is released and no thread is left behind.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from click.testing import CliRunner
from httpx import SyncByteStream

from openbot_cli import cli as cli_mod
from openbot_cli import session as session_mod
from openbot_cli.client import OpenBotClient, OpenBotClientError
from openbot_cli.formatting import format_message, format_ts
from openbot_cli.repl import HELP_TEXT, run_session
from openbot_cli.session import (
    ServerPreflightError,
    ServerStartupError,
    bind_local_socket,
    check_attached_server,
    check_database_not_in_use,
    enter_config_directory,
    preflight_owned_server,
    start_owned_server,
)


class _SS(SyncByteStream):
    """Wrap a byte iterator as an httpx SyncByteStream for mocked streams."""

    def __init__(self, it):
        self._it = it

    def __iter__(self):
        return iter(self._it)


def _client(handler) -> OpenBotClient:
    # MockTransport responses aren't bound to their request, which makes httpx's
    # cookie extraction blow up ("unknown url type"). Bind it so the responses
    # behave like real ones — production code never hits this path. The injected
    # httpx.Client must carry base_url so relative paths resolve, mirroring how
    # OpenBotClient configures the client it builds itself.
    def _wrap(req: httpx.Request):
        resp = handler(req)
        resp.request = req
        return resp

    transport = httpx.MockTransport(_wrap)
    http_client = httpx.Client(base_url="http://test", transport=transport)
    return OpenBotClient(base_url="http://test", api_key="k", client=http_client)


def _json_response(payload, status=200):
    return httpx.Response(status, json=payload)


# ---------------------------------------------------------------------------
# Client unit tests
# ---------------------------------------------------------------------------

def test_list_threads_parses_payload():
    sample = [
        {
            "id": "thread_abc",
            "title": "Plan Rome trip",
            "last_message_at": "2026-10-20T10:00:00Z",
            "default_bot_handle": "eng",
            "active": True,
        }
    ]
    c = _client(lambda req: _json_response(sample) if req.url.path == "/api/v1/threads" else _json_response({}))
    assert c.list_threads() == sample


def test_get_thread_uses_limit_param():
    captured = {}

    def handler(req):
        if req.url.path == "/api/v1/threads/t1" and req.method == "GET":
            captured["params"] = dict(req.url.params)
            return _json_response({"id": "t1", "messages": [], "participants": []})
        return _json_response({}, status=404)

    c = _client(handler)
    detail = c.get_thread("t1", limit=12)
    assert detail["id"] == "t1"
    assert captured["params"]["limit"] == "12"


def test_get_thread_usage_uses_the_thread_usage_endpoint():
    captured = {}

    def handler(req):
        if req.url.path == "/api/v1/threads/t1/usage" and req.method == "GET":
            captured["path"] = req.url.path
            return _json_response(
                {"model_calls": 2, "prompt_tokens": 10, "completion_tokens": 4, "cost_usd": 0.25}
            )
        return _json_response({}, status=404)

    c = _client(handler)
    assert c.get_thread_usage("t1") == {
        "model_calls": 2,
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "cost_usd": 0.25,
    }
    assert captured["path"] == "/api/v1/threads/t1/usage"


def test_create_thread_posts_title_and_handles():
    captured = {}

    def handler(req):
        if req.url.path == "/api/v1/threads" and req.method == "POST":
            captured["body"] = json.loads(req.content)
            return _json_response({"id": "t1", "title": "auto"}, status=201)
        return _json_response({}, status=404)

    c = _client(handler)
    thread = c.create_thread(title="", handles=[])
    assert captured["body"] == {"title": "", "handles": []}
    assert thread["id"] == "t1"


def test_send_message_posts_body_and_returns_addressed():
    captured = {}

    def handler(req):
        if req.url.path.endswith("/messages") and req.method == "POST":
            captured["body"] = json.loads(req.content)
            return _json_response(
                {
                    "message": {"id": "m1", "sender_name": "you", "content": "hi", "created_at": "2026-10-20T10:00:00Z"},
                    "addressed": ["eng"],
                    "unaddressed": False,
                },
                status=201,
            )
        return _json_response({}, status=404)

    c = _client(handler)
    res = c.send_message("t1", "hi", to=["eng"], sender="you")
    assert captured["body"] == {"content": "hi", "to": ["eng"], "from": "you"}
    assert res["addressed"] == ["eng"]


def test_send_message_defaults_sender_to_human():
    captured = {}

    def handler(req):
        if req.url.path.endswith("/messages"):
            captured["body"] = json.loads(req.content)
            return _json_response({"message": {"id": "m1"}, "addressed": [], "unaddressed": True}, status=201)
        return _json_response({}, status=404)

    c = _client(handler)
    c.send_message("t1", "hi")
    assert "from" not in captured["body"]


def test_list_bots_and_runs():
    bots = [{"id": "b1", "handle": "eng", "name": "Engineer", "enabled": True, "active": True}]
    runs = [{"id": "r1", "actor_id": "a1", "thread_id": "t1", "status": "completed", "total_tokens": 10}]

    def handler(req):
        if req.url.path == "/api/v1/bots":
            return _json_response(bots)
        if req.url.path == "/api/v1/runs" and req.method == "GET":
            assert dict(req.url.params).get("thread_id") == "t1"
            return _json_response(runs)
        return _json_response({}, status=404)

    c = _client(handler)
    assert c.list_bots() == bots
    assert c.list_runs("t1") == runs


def test_resume_run_posts_answer_and_decisions():
    captured = {}

    def handler(req):
        if req.url.path == "/api/v1/runs/r1/resume" and req.method == "POST":
            captured["body"] = json.loads(req.content)
            return _json_response({"id": "r1", "status": "running"})
        return _json_response({}, status=404)

    c = _client(handler)
    c.resume_run("r1", answer="yes")
    assert captured["body"] == {"answer": "yes"}
    c.resume_run("r1", decisions=["approve", "reject"])
    assert captured["body"] == {"decisions": ["approve", "reject"]}
    c.resume_run("r1", answer="yes", interrupt_id="i1")
    assert captured["body"] == {"answer": "yes", "interrupt_id": "i1"}


def test_health_probe_is_public_path():
    captured = {}

    def handler(req):
        captured["path"] = req.url.path
        return _json_response({"status": "ok"})
    c = _client(handler)
    c.ping()
    assert captured["path"] == "/api/v1/health"


def test_stream_events_yields_parsed_events():
    def sse_body() -> Iterator[bytes]:
        yield b": connected\n\n"
        yield b"event: message.created\ndata: " + json.dumps({"id": "m1"}).encode() + b"\n\n"
        yield b"data: " + json.dumps({"plain": True}).encode() + b"\n\n"

    captured = {}

    def handler(req):
        captured["path"] = req.url.path
        captured["params"] = dict(req.url.params)
        return httpx.Response(200, stream=_SS(sse_body()), headers={"content-type": "text/event-stream"})

    c = _client(handler)
    events = list(c.stream_events(thread_id="t1"))
    assert captured["path"] == "/api/v1/events"
    assert captured["params"]["thread_id"] == "t1"
    assert events[0] == {"event": "message.created", "id": "m1"}
    assert events[1] == {"event": "message", "plain": True}


def test_client_error_on_4xx():
    c = _client(lambda req: _json_response({"detail": "nope"}, status=404))
    with pytest.raises(OpenBotClientError):
        c.list_threads()


# ---------------------------------------------------------------------------
# Formatting (pure helpers)
# ---------------------------------------------------------------------------

def test_format_message_includes_mentions_and_truncates():
    text = format_message(
        {
            "sender_name": "you",
            "created_at": "2026-10-20T10:00:00Z",
            "content": "x" * 600,
            "mentions": ["eng"],
        }
    )
    assert "you → @eng:" in text
    assert "more chars]" in text


def test_format_ts_handles_missing_and_bad_values():
    assert format_ts(None) == "—"
    assert format_ts("not-a-timestamp") == "not-a-timestamp"


# ---------------------------------------------------------------------------
# Arg parsing: one command, no subcommands, no removed flags
# ---------------------------------------------------------------------------

def _invoke(args):
    return CliRunner().invoke(cli_mod.cli, args)


def test_help_lists_the_two_modes_and_no_subcommands():
    result = _invoke(["--help"])
    assert result.exit_code == 0, result.output
    assert "--server" in result.output
    assert "--api-key" in result.output
    assert "--port" in result.output
    for gone in ("connect", "threads", "watch", "issues", "--json"):
        assert gone not in result.output


@pytest.mark.parametrize("removed", ["connect", "threads", "send", "bots", "runs", "run", "issues"])
def test_removed_subcommands_are_gone(removed):
    """Every old subcommand is gone: click now sees them as stray arguments."""
    result = _invoke([removed])
    assert result.exit_code == 2, result.output
    assert "No such command" in result.output or "Got unexpected extra argument" in result.output


@pytest.mark.parametrize("flag", ["--json", "--base-url", "--config"])
def test_removed_flags_are_gone(flag):
    result = _invoke([flag, "x"])
    assert result.exit_code == 2, result.output


# ---------------------------------------------------------------------------
# cli command: owned vs attached lifecycle (all seams faked)
# ---------------------------------------------------------------------------

class _FakeOwned:
    def __init__(self, base_url="http://127.0.0.1:9999", log_file=None):
        self.base_url = base_url
        # Mirrors OwnedServer.log_file: the file the server's records went to, or None when it
        # could not be opened (the real starter warns on stderr and leaves this None).
        self.log_file = log_file
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1


class _FakeClient:
    """Stands in for OpenBotClient: records calls, answers the few endpoints used."""

    instances: ClassVar[list[_FakeClient]] = []

    def __init__(self, base_url, api_key=None):
        self.base_url = base_url
        self.api_key = api_key
        self.threads = []
        type(self).instances.append(self)

    def create_thread(self, title="", handles=None, default_bot=None):
        self.threads.append({"title": title, "handles": handles or []})
        return {"id": "t-new", "title": "auto-named"}

    def list_bots(self):
        return []


@pytest.fixture
def seams(monkeypatch):
    """Wire the cli module to fakes and expose the recorders."""
    record: dict = {}

    _FakeClient.instances = []

    def fake_starter(*, port=0, log_file=None):
        record["started_port"] = port
        record["started_log_file"] = log_file
        record.setdefault("order", []).append("start")
        owned = _FakeOwned(log_file=Path(log_file) if log_file is not None else "/fake/server.log")
        record["owned"] = owned
        return owned

    def fake_session(client, thread_id, **kwargs):
        record["session"] = {"client": client, "thread_id": thread_id, **kwargs}
        return 0

    def fake_preflight():
        record.setdefault("order", []).append("preflight")

    # The real one changes this process's working directory.
    monkeypatch.setattr(cli_mod, "enter_config_directory", lambda: record.setdefault("order", []).append("chdir"))
    monkeypatch.setattr(cli_mod, "start_owned_server", fake_starter)
    monkeypatch.setattr(cli_mod, "OpenBotClient", _FakeClient)
    monkeypatch.setattr(cli_mod, "run_session", fake_session)
    monkeypatch.setattr(cli_mod, "check_attached_server", lambda url, key=None: record.setdefault("checked", (url, key)))
    # The real preflight inspects this interpreter; owned-mode tests that are not about
    # the preflight stub it out so they exercise the lifecycle, not the host's Python.
    monkeypatch.setattr(cli_mod, "preflight_owned_server", fake_preflight)
    return record


def test_owned_mode_starts_a_server_and_stops_it_on_exit(seams):
    result = _invoke([])
    assert result.exit_code == 0, result.output
    assert "Started a local OpenBot server at http://127.0.0.1:9999" in result.output
    assert "Thread: t-new" in result.output
    assert "Local server stopped." in result.output
    # Started once, stopped once — and the session ran against the new thread.
    assert seams["started_port"] == 0
    assert seams["owned"].stop_calls == 1
    assert seams["session"]["thread_id"] == "t-new"
    assert seams["session"]["input_fn"] is input
    # The thread is created empty, exactly like the UI's "New thread" button.
    assert _FakeClient.instances[0].threads == [{"title": "", "handles": []}]
    assert _FakeClient.instances[0].base_url == "http://127.0.0.1:9999"


def test_owned_mode_forwards_the_port_and_uses_the_preset_title(seams):
    result = _invoke(["--port", "8123"])
    assert result.exit_code == 0, result.output
    assert seams["started_port"] == 8123
    assert seams["session"]["title"] == "auto-named"


def test_port_with_attach_mode_is_a_usage_error(seams):
    """`--port` cannot mean anything for a server the CLI did not start, so the pair is
    rejected instead of the flag being silently dropped."""
    result = _invoke(["--server", "http://remote.test:8000", "--port", "8123"])
    assert result.exit_code != 0
    assert "--port only applies" in result.output
    assert "started_port" not in seams  # nothing was started
    assert _FakeClient.instances == []


def test_owned_mode_stops_the_server_even_when_the_session_blows_up(seams, monkeypatch):
    def boom(client, thread_id, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_mod, "run_session", boom)
    result = _invoke([])
    # The server must be torn down despite the failure; the exit is non-zero.
    assert seams["owned"].stop_calls == 1
    assert result.exit_code != 0


def test_attached_mode_never_starts_or_stops_a_server(seams, monkeypatch):
    def explode(*, port=0, log_file=None):
        raise AssertionError("attached mode must not start a server")

    monkeypatch.setattr(cli_mod, "start_owned_server", explode)
    result = _invoke(["--server", "http://remote.test:8000/"])
    assert result.exit_code == 0, result.output
    assert "Local server stopped." not in result.output
    assert "Started a local OpenBot server" not in result.output
    # The trailing slash is normalised, and the health probe saw the same URL.
    assert _FakeClient.instances[0].base_url == "http://remote.test:8000"
    assert seams["checked"] == ("http://remote.test:8000", None)
    assert seams["session"]["thread_id"] == "t-new"


def test_attached_mode_passes_the_api_key_to_probe_and_client(seams):
    result = _invoke(["--server", "http://remote.test:8000", "--api-key", "sek"])
    assert result.exit_code == 0, result.output
    assert seams["checked"] == ("http://remote.test:8000", "sek")
    assert _FakeClient.instances[0].api_key == "sek"


def test_attached_mode_fails_fast_on_an_unreachable_server(seams, monkeypatch):
    def unreachable(url, key=None):
        raise ServerStartupError(f"could not reach the OpenBot server at {url}")

    monkeypatch.setattr(cli_mod, "check_attached_server", unreachable)
    result = _invoke(["--server", "http://nope.test:1"])
    assert result.exit_code == 1, result.output
    assert "could not reach the OpenBot server" in result.output
    assert "session" not in seams  # the REPL never opened


def test_owned_mode_reports_a_startup_failure(seams, monkeypatch):
    def fail(*, port=0, log_file=None):
        raise ServerStartupError("boom")

    monkeypatch.setattr(cli_mod, "start_owned_server", fail)
    result = _invoke([])
    assert result.exit_code == 1, result.output
    assert "could not start an OpenBot server: boom" in result.output


def test_owned_mode_reports_a_port_collision(seams, monkeypatch):
    def fail(*, port=0, log_file=None):
        raise OSError(48, "Address already in use")

    monkeypatch.setattr(cli_mod, "start_owned_server", fail)
    result = _invoke(["--port", "8000"])
    assert result.exit_code == 1, result.output
    assert "Address already in use" in result.output


def test_thread_creation_failure_still_stops_an_owned_server(seams, monkeypatch):
    class FailingClient(_FakeClient):
        def create_thread(self, title="", handles=None, default_bot=None):
            raise OpenBotClientError("POST /api/v1/threads -> 500: nope")

    monkeypatch.setattr(cli_mod, "OpenBotClient", FailingClient)
    result = _invoke([])
    assert result.exit_code == 1, result.output
    assert "could not open a new thread" in result.output
    assert seams["owned"].stop_calls == 1


# ---------------------------------------------------------------------------
# Startup diagnostics: a crash must surface as itself, not as a health timeout
# ---------------------------------------------------------------------------

def test_owned_mode_preflights_before_starting_anything(seams):
    """The preflight runs before any socket is bound, so a doomed interpreter fails
    without leaving a port or a thread behind."""
    result = _invoke([])
    assert result.exit_code == 0, result.output
    # The directory comes first: the preflight resolves the relative database path against it.
    assert seams["order"] == ["chdir", "preflight", "start"]


def test_attached_mode_leaves_the_working_directory_alone(seams):
    assert _invoke(["--server", "http://127.0.0.1:8000"]).exit_code == 0
    assert "order" not in seams


def test_enter_config_directory_moves_to_the_env_file_it_reads(monkeypatch, tmp_path):
    """Run from backend/, ../.env is read but its ./.openbot/openbot.db pointed at backend/.openbot:
    a new, empty database with no bots, instead of the one the desktop app uses."""
    (tmp_path / ".env").write_text("DATABASE_URL=sqlite+aiosqlite:///./.openbot/openbot.db\n")
    sub = tmp_path / "backend"
    sub.mkdir()
    monkeypatch.chdir(sub)
    enter_config_directory()
    assert Path.cwd() == tmp_path.resolve()


def test_enter_config_directory_stays_put_without_an_env_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dotenv.find_dotenv", lambda usecwd=False: "")
    enter_config_directory()
    assert Path.cwd() == tmp_path.resolve()


@pytest.mark.parametrize("name", ["openbot.db", "openbot.langgraph.db"])
def test_a_database_another_server_has_open_is_refused(tmp_path, name):
    """Starting a second server fails the first one's live runs (ActorSystem.start), so an idle
    connection is enough to refuse."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'openbot.db'}"
    held = sqlite3.connect(tmp_path / name)
    try:
        held.execute("PRAGMA journal_mode=WAL")
        held.execute("CREATE TABLE t (x)")
        held.commit()
        with pytest.raises(ServerPreflightError, match="--server"):
            check_database_not_in_use(url)
    finally:
        held.close()
    check_database_not_in_use(url)  # released: free to start


@pytest.mark.parametrize("url", ["postgresql+asyncpg://h/db", "sqlite+aiosqlite:///:memory:"])
def test_database_in_use_check_skips_what_it_cannot_lock(url):
    check_database_not_in_use(url)


def test_database_in_use_check_does_not_create_a_missing_database(tmp_path):
    check_database_not_in_use(f"sqlite+aiosqlite:///{tmp_path / 'openbot.db'}")
    assert list(tmp_path.iterdir()) == []


def test_owned_mode_reports_a_preflight_failure_without_starting(seams, monkeypatch):
    """A broken interpreter is reported as an actionable error, not a 30s timeout."""

    def refuse():
        raise ServerPreflightError("sqlite3 has no enable_load_extension; rebuild with --enable-loadable-sqlite-extensions")

    monkeypatch.setattr(cli_mod, "preflight_owned_server", refuse)
    result = _invoke([])
    assert result.exit_code == 1, result.output
    assert "enable_load_extension" in result.output
    assert "--enable-loadable-sqlite-extensions" in result.output
    # Nothing was started and the REPL never opened.
    assert "started_port" not in seams
    assert "session" not in seams
    assert _FakeClient.instances == []


def test_attached_mode_does_not_preflight_the_local_interpreter(seams, monkeypatch):
    """Attaching to a remote server must not be blocked by this machine's Python: the
    server we talk to has its own interpreter."""

    def explode():
        raise AssertionError("attached mode must not preflight the local interpreter")

    monkeypatch.setattr(cli_mod, "preflight_owned_server", explode)
    result = _invoke(["--server", "http://remote.test:8000"])
    assert result.exit_code == 0, result.output
    assert seams["session"]["thread_id"] == "t-new"


def test_owned_mode_surfaces_the_real_exception_not_a_timeout(seams, monkeypatch):
    """A server whose startup dies reports its own exception, through the real code path.

    This is the regression for the reported bug: the lifespan raised
    ``AttributeError: 'sqlite3.Connection' object has no attribute 'enable_load_extension'``
    and the CLI printed only "did not answer ... within 30s", which sent the user looking
    for a network problem.

    The *real* ``start_owned_server`` runs here — uvicorn on a pre-bound socket, a genuine
    ``FastAPI(lifespan=…)`` that explodes during startup — so the fail-loudly behaviour is
    only green if the lifespan recorder and ``describe_startup_failure`` are both intact.
    Stubbing the starter with a hand-written message would pass even with both reverted.
    """
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    @asynccontextmanager
    async def exploding_lifespan(app):
        raise AttributeError("'sqlite3.Connection' object has no attribute 'enable_load_extension'")
        yield  # pragma: no cover - unreachable, keeps this an async generator

    def broken_app():
        return FastAPI(lifespan=exploding_lifespan)

    def real_start(*, port=0, log_file=None):
        return session_mod.start_owned_server(
            port=port, log_file=log_file, app_factory=broken_app, startup_timeout=10.0
        )

    monkeypatch.setattr(cli_mod, "start_owned_server", real_start)
    result = _invoke([])

    assert result.exit_code == 1, result.output
    # The cause leads, the failed health URL is still named...
    assert "AttributeError: 'sqlite3.Connection' object has no attribute 'enable_load_extension'" in result.output
    assert "/api/v1/health" in result.output
    # ...and the generic timeout wording is not the whole story.
    assert "did not answer" not in result.output
    # Nothing was left behind: the REPL never opened and no server thread survived.
    assert "session" not in seams
    assert "openbot-cli-server" not in {t.name for t in threading.enumerate()}


# ---------------------------------------------------------------------------
# Server lifecycle, for real: pre-bound socket + uvicorn on a thread
# ---------------------------------------------------------------------------

def _mini_app(bus=None):
    """A tiny ASGI app with the one route the client probes, plus a fake event bus."""
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/api/v1/health")
    def health():
        return {"status": "ok"}

    if bus is not None:
        app.state.services = SimpleNamespace(bus=bus)
    return app


class _FakeBus:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_bind_local_socket_picks_a_free_port():
    sock = bind_local_socket()
    try:
        assert sock.getsockname()[0] == "127.0.0.1"
        assert sock.getsockname()[1] > 0
    finally:
        sock.close()


def test_owned_server_serves_health_and_releases_its_port_on_stop():
    bus = _FakeBus()
    owned = start_owned_server(app_factory=lambda: _mini_app(bus))
    try:
        assert owned.alive
        assert owned.base_url == f"http://127.0.0.1:{owned.port}"
        resp = httpx.get(f"{owned.base_url}/api/v1/health", timeout=5.0)
        assert resp.status_code == 200
    finally:
        owned.stop()

    assert not owned.alive
    # The bus was closed first: an open SSE stream would otherwise keep uvicorn's
    # shutdown from draining (see OwnedServer.stop's docstring).
    assert bus.closed is True
    # Nothing is listening any more: the port can be bound again immediately, which is
    # what "no orphan server" means in practice.
    sock = bind_local_socket(port=owned.port)
    sock.close()
    # stop() is idempotent.
    owned.stop()


def test_owned_server_raises_when_the_port_is_taken():
    taken = bind_local_socket()
    try:
        with pytest.raises(OSError):
            start_owned_server(port=taken.getsockname()[1], app_factory=_mini_app)
    finally:
        taken.close()


def test_owned_server_raises_when_the_app_never_becomes_healthy():
    def broken():
        raise RuntimeError("app factory blew up")

    with pytest.raises(RuntimeError, match="blew up"):
        start_owned_server(app_factory=broken)


def test_owned_server_leaves_no_thread_behind():
    before = {t.name for t in threading.enumerate()}
    owned = start_owned_server(app_factory=_mini_app)
    assert "openbot-cli-server" in {t.name for t in threading.enumerate()}
    owned.stop()
    after = {t.name for t in threading.enumerate()}
    assert "openbot-cli-server" not in after - before
    assert "openbot-cli-server" not in after


# ---------------------------------------------------------------------------
# Server logging: owned mode writes to a file, the terminal stays clean
# ---------------------------------------------------------------------------

def _logging_settings(tmp_path, **over):
    """A throwaway ``Settings`` for the app's own ``configure_logging``.

    The same object ``create_app`` passes it — the one whose ``log_file`` the server's file
    sink is built from — minus the developer's ``.env``, so the test owns every path.
    """
    from openbot.config import Settings

    kwargs = {"log_file": tmp_path / "server" / "logs" / "openbot.log", "_env_file": None}
    kwargs.update(over)
    return Settings(**kwargs)


def _logging_app_factory(settings, *, log_line="lifespan-log-line"):
    """An app factory that does what ``create_app`` does about logging, and nothing else.

    It calls the real :func:`openbot.logsetup.configure_logging`, which is what installs the
    console handler that used to flood the terminal, and then logs again from *inside the
    app's lifespan* — i.e. on uvicorn's thread, after ``start_owned_server`` has redirected
    the handlers. So a record in the file is proof the redirect caught server-thread
    logging, not just the caller's own logger.
    """
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from openbot.logsetup import configure_logging

    def factory():
        configure_logging(settings)

        @asynccontextmanager
        async def lifespan(app):
            logging.getLogger("openbot.test_owned").info(log_line)
            yield

        app = FastAPI(lifespan=lifespan)

        @app.get("/api/v1/health")
        def health():
            return {"status": "ok"}

        return app

    return factory


def test_resolve_log_file_prefers_the_flag_then_the_env_then_the_servers_own_file(monkeypatch, tmp_path):
    """The precedence, and the default: the path the *server* would have used.

    Not a new convention — ``Settings._default_log_file`` already puts the log beside the
    database (``<db dir>/logs/openbot.log``), which is also where the app's own file sink
    writes. Pointing the CLI at the same file keeps one log per install.
    """
    monkeypatch.delenv("LOG_FILE", raising=False)
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY", raising=False)
    monkeypatch.delenv(session_mod.LOG_FILE_ENV, raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'db' / 'openbot.db'}")

    assert session_mod.resolve_log_file() == tmp_path / "db" / "logs" / "openbot.log"
    # OPENBOT_CLI_LOG_FILE overrides it...
    assert session_mod.resolve_log_file(env={session_mod.LOG_FILE_ENV: str(tmp_path / "env.log")}) == (
        tmp_path / "env.log"
    )
    # ...and --log-file overrides that.
    assert session_mod.resolve_log_file(str(tmp_path / "flag.log")) == tmp_path / "flag.log"


def test_owned_server_writes_its_log_to_a_file_and_keeps_the_terminal_clean(tmp_path, capsys):
    """The regression for the reported bug: an owned server floods the terminal.

    ``start_owned_server`` must route every server record to the log file. The app here runs
    the real ``configure_logging`` (which installs the console handler) and logs from its
    lifespan, so the assertion that nothing appeared on stdout/stderr is what fails when the
    redirect is missing or when the console sink is left attached.
    """
    settings = _logging_settings(tmp_path)
    owned = start_owned_server(
        app_factory=_logging_app_factory(settings),
        log_file=settings.log_file,
        log_level="info",
    )
    try:
        captured = capsys.readouterr()
        assert owned.log_file == settings.log_file
        text = settings.log_file.read_text()
        # A record the app logged from its lifespan — uvicorn's own thread.
        assert "lifespan-log-line" in text
        # ...and one uvicorn logged itself. With log_config=None uvicorn installs no stderr
        # handler, so its INFO line can only be in the file.
        assert "Application startup complete" in text
        # None of it reached the terminal: this is the interleaving the session used to sit in.
        terminal = captured.out + captured.err
        assert "lifespan-log-line" not in terminal
        assert "Application startup complete" not in terminal
    finally:
        owned.stop()


def test_owned_server_without_a_flag_uses_the_resolved_log_file(monkeypatch, tmp_path, capsys):
    """With no ``--log-file`` the destination comes from :func:`resolve_log_file`.

    ``resolve_log_file`` is pinned to a tmp path here (its own precedence is covered above)
    so the test never writes into the developer's real log. The app is configured for a
    *different* file on purpose: it pins that the path the CLI resolved wins, rather than the
    server's configured file silently swallowing the records.
    """
    resolved = tmp_path / "resolved" / "openbot.log"
    monkeypatch.setattr(session_mod, "resolve_log_file", lambda *a, **k: resolved)
    settings = _logging_settings(tmp_path)

    owned = start_owned_server(app_factory=_logging_app_factory(settings), log_level="info")
    try:
        captured = capsys.readouterr()
        assert owned.log_file == resolved
        assert "lifespan-log-line" in resolved.read_text()
        assert "lifespan-log-line" not in captured.out + captured.err
    finally:
        owned.stop()


def test_owned_server_log_file_argument_beats_the_servers_configured_log_file(tmp_path, capsys):
    """``--log-file`` must actually be honoured, not quietly outranked by the app.

    The app installs its own file sink at ``settings.log_file``; the explicit argument names
    a different file. Reusing the app's handler just because it is a file sink would leave the
    requested path empty while the records landed somewhere the user was not looking.
    """
    settings = _logging_settings(tmp_path)
    asked_for = tmp_path / "asked-for" / "server.log"

    owned = start_owned_server(
        app_factory=_logging_app_factory(settings),
        log_file=asked_for,
        log_level="info",
    )
    try:
        captured = capsys.readouterr()
        assert owned.log_file == asked_for
        assert "lifespan-log-line" in asked_for.read_text()
        # The single destination is the one that was asked for...
        assert "lifespan-log-line" not in settings.log_file.read_text()
        # ...and the terminal, as always in owned mode, saw none of it.
        assert "lifespan-log-line" not in captured.out + captured.err
    finally:
        owned.stop()


def test_owned_server_warns_once_and_still_starts_when_the_log_file_cannot_be_opened(tmp_path, capsys):
    """An unopenable log file degrades to one clear line, never a traceback or a dead session.

    The parent path is a regular file, so creating the directory fails with an ``OSError``
    even for a user who could otherwise write anywhere — the same failure a wrong permission
    or a read-only mount produces.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("this is a file, not a directory")

    owned = start_owned_server(app_factory=_mini_app, log_file=blocker / "sub" / "openbot.log")
    try:
        captured = capsys.readouterr()
        # No file: the caller can tell from this that the log stayed on the terminal.
        assert owned.log_file is None
        assert "could not write the server log" in captured.err
        assert "Traceback" not in captured.err
        # ...and the server is up regardless: a log file is not worth failing a session over.
        assert httpx.get(f"{owned.base_url}/api/v1/health", timeout=5.0).status_code == 200
    finally:
        owned.stop()


def test_owned_server_stop_restores_the_logging_it_replaced(tmp_path, caplog):
    """The redirect is undone on stop, so it cannot leak into what runs next.

    Detaching handlers and forcing ``propagate = False`` on the ``openbot``/``uvicorn``
    loggers is process-global surgery. Left in place it would silently reconfigure logging for
    a later CLI session, an embedding application, or any test that captures records at the
    root logger — which is exactly what ``caplog`` does.
    """
    settings = _logging_settings(tmp_path)
    root = logging.getLogger("openbot")

    owned = start_owned_server(
        app_factory=_logging_app_factory(settings), log_file=settings.log_file, log_level="info"
    )
    try:
        assert root.propagate is False  # the point of the redirect
    finally:
        owned.stop()

    # Propagation is back, so a record reaches the root logger again...
    assert root.propagate is True
    with caplog.at_level(logging.INFO, logger="openbot.after_stop"):
        logging.getLogger("openbot.after_stop").info("after-stop-line")
    assert "after-stop-line" in caplog.text
    # ...and the app's own sinks are back on the logger, since they were only detached.
    assert any(isinstance(h, logging.FileHandler) for h in root.handlers)
    assert any(not isinstance(h, logging.FileHandler) for h in root.handlers)


def test_attached_mode_opens_no_log_file(seams, monkeypatch, tmp_path):
    """Attached mode touches no logging at all: we started nothing, so there is no log to move.

    The env var and the opener are both watched, and the ``cli`` callback under test is the
    real one, so this fails if a later change moves the log setup above the ``--server``
    branch (or points it at the environment unconditionally).
    """
    wanted = tmp_path / "attached" / "cli.log"
    monkeypatch.setenv(session_mod.LOG_FILE_ENV, str(wanted))
    opened: list = []
    monkeypatch.setattr(session_mod, "open_log_file", lambda *a, **k: opened.append(a) or None)
    monkeypatch.setattr(session_mod, "resolve_log_file", lambda *a, **k: opened.append("resolved"))

    result = _invoke(["--server", "http://remote.test:8000"])

    assert result.exit_code == 0, result.output
    assert opened == []
    assert not wanted.exists()
    assert not wanted.parent.exists()


def test_owned_mode_reports_where_the_server_log_went(seams):
    """Owned mode names the log file, so the path is discoverable without reading session.py."""
    result = _invoke(["--log-file", "/tmp/bespoke-server.log"])
    assert result.exit_code == 0, result.output
    assert seams["started_log_file"] == "/tmp/bespoke-server.log"
    assert "Server log: /tmp/bespoke-server.log" in result.output


def test_owned_mode_says_nothing_about_the_log_file_when_it_could_not_be_opened(seams, monkeypatch):
    """When the file could not be opened there is no path to advertise.

    ``start_owned_server`` has already warned on stderr and left ``log_file`` ``None``; the
    CLI must not invent a reassuring "Server log: ..." line for a file that is not being
    written.
    """
    monkeypatch.setattr(
        cli_mod, "start_owned_server", lambda *, port=0, log_file=None: _FakeOwned(log_file=None)
    )
    result = _invoke([])
    assert result.exit_code == 0, result.output
    assert "Server log:" not in result.output


def test_log_file_with_attach_mode_is_a_usage_error(seams):
    """``--log-file`` names a file for a server we start; with ``--server`` there is none."""
    result = _invoke(["--server", "http://remote.test:8000", "--log-file", "/tmp/x.log"])
    assert result.exit_code != 0
    assert "--log-file only applies" in result.output
    assert "started_log_file" not in seams


def test_owned_server_reports_the_lifespan_exception_not_a_timeout():
    """A server whose startup raises must fail with that exception, in full.

    The recorder in ``start_owned_server`` captures Starlette's lifespan traceback; without
    it the only thing available is uvicorn's ``sys.exit(3)`` and the caller is left with a
    bare health timeout — the reported bug.
    """
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    @asynccontextmanager
    async def exploding_lifespan(app):
        raise AttributeError("'sqlite3.Connection' object has no attribute 'enable_load_extension'")
        yield  # pragma: no cover - unreachable, keeps this an async generator

    def broken_app():
        return FastAPI(lifespan=exploding_lifespan)

    with pytest.raises(ServerStartupError) as excinfo:
        start_owned_server(app_factory=broken_app, startup_timeout=10.0)

    message = str(excinfo.value)
    # The real cause leads...
    assert "AttributeError: 'sqlite3.Connection' object has no attribute 'enable_load_extension'" in message
    # ...the failed health URL is still named...
    assert "/api/v1/health" in message
    # ...and the generic timeout is not the whole story.
    assert not message.startswith("the OpenBot server did not answer")


def test_owned_server_reports_a_timeout_honestly_when_nothing_was_captured():
    """The generic wording survives for the case it describes: a server that is alive but
    never becomes healthy, with no exception to report."""

    def never_healthy():
        app = _mini_app()
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != "/api/v1/health"]
        return app

    with pytest.raises(ServerStartupError, match="did not answer .*api/v1/health within 1s"):
        start_owned_server(app_factory=never_healthy, startup_timeout=1.0)


SQLITE_URL = "sqlite+aiosqlite:///./.openbot/openbot.db"
POSTGRES_URL = "postgresql+psycopg://openbot:pw@localhost:5432/openbot"


def test_preflight_passes_on_a_working_interpreter(monkeypatch):
    """This interpreter can load extensions (the test suite builds the vector store), so
    the preflight is silent on the SQLite backend. It is the failure path that the tests
    below drive."""
    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    preflight_owned_server()


def test_preflight_reports_the_rebuild_recipe_when_extensions_are_unavailable(monkeypatch):
    """Stand in for a Python without ``--enable-loadable-sqlite-extensions``.

    The connection proxy simply does not have the method, which is exactly what the
    human's 3.14.3 build did (``AttributeError`` from ``enable_load_extension``).
    """

    class NoExtensionSupport:
        def __getattr__(self, name):
            raise AttributeError(f"'sqlite3.Connection' object has no attribute {name!r}")

        def close(self):
            pass

    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    monkeypatch.setattr(session_mod, "_probe_sqlite_connection", lambda: NoExtensionSupport())

    with pytest.raises(ServerPreflightError) as excinfo:
        preflight_owned_server()

    message = str(excinfo.value)
    # What is wrong, why it matters, and the exact fix — the point of the whole task.
    assert "without loadable-extension support" in message
    assert "sqlite-vec" in message
    assert "--enable-loadable-sqlite-extensions" in message
    assert "PYTHON_CONFIGURE_OPTS" in message
    assert "brew --prefix" in message  # not a hard-coded /opt/homebrew or /usr/local
    assert "pyenv install" in message
    # And the one-line verification snippet.
    assert "enable_load_extension(True)" in message


def test_preflight_skips_a_postgres_database(monkeypatch):
    """A Postgres deployment must not be told to rebuild a CPython it never loads from.

    ``persistence.open_langgraph_backends`` sends a non-SQLite URL to
    ``AsyncPostgresStore``, which has no ``sqlite_vec`` reference at all, so the extension
    is not on that path.
    """

    class ExplodingConnection:
        def __getattr__(self, name):  # pragma: no cover - the probe must not be reached
            raise AssertionError("the sqlite3 probe must not run for a Postgres deployment")

    monkeypatch.setattr(session_mod, "_database_url", lambda: POSTGRES_URL)
    monkeypatch.setattr(session_mod, "_probe_sqlite_connection", lambda: ExplodingConnection())

    preflight_owned_server()  # silent: nothing here can affect a Postgres server


def test_preflight_still_gates_a_sqlite_database(monkeypatch):
    """The gate is on the backend, not the interpreter: a SQLite URL is still checked, so
    the exemption above cannot quietly turn the whole preflight into a no-op."""
    probed: list[str] = []

    def note_and_explode():
        probed.append("probe")
        raise ServerPreflightError("sqlite3 has no enable_load_extension")

    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    monkeypatch.setattr(session_mod, "_check_sqlite_extensions", note_and_explode)

    with pytest.raises(ServerPreflightError):
        preflight_owned_server()

    assert probed == ["probe"]


def test_preflight_reports_a_failed_extension_load(monkeypatch):
    """The method exists but the extension will not load (e.g. a mismatched architecture):
    same user-visible outcome, same fix."""

    class RefusingConnection:
        def enable_load_extension(self, enabled):
            pass

        def load_extension(self, path):
            raise sqlite3.OperationalError("dlopen(...): no suitable image found")

        def close(self):
            pass

    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    monkeypatch.setattr(session_mod, "_probe_sqlite_connection", lambda: RefusingConnection())

    with pytest.raises(ServerPreflightError) as excinfo:
        preflight_owned_server()

    message = str(excinfo.value)
    assert "cannot load the sqlite-vec extension" in message
    assert "OperationalError" in message
    assert "pyenv install" in message


def test_preflight_reports_a_missing_sqlite_vec_package(monkeypatch):
    """A missing dependency is a different fix from a broken interpreter, so say so: a
    Python that *does* support extension loading but has no sqlite-vec needs an install,
    not a rebuild."""
    import sys

    class WorkingConnection:
        def enable_load_extension(self, enabled):
            pass

        def load_extension(self, path):  # pragma: no cover - never reached
            raise AssertionError("should not get this far without the package")

        def close(self):
            pass

    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    monkeypatch.setattr(session_mod, "_probe_sqlite_connection", lambda: WorkingConnection())
    # A None entry makes `import sqlite_vec` raise ImportError.
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)

    with pytest.raises(ServerPreflightError) as excinfo:
        preflight_owned_server()

    message = str(excinfo.value)
    assert "sqlite-vec package is missing" in message
    assert "uv sync" in message
    assert "--enable-loadable-sqlite-extensions" not in message  # not an interpreter problem


def test_owned_mode_starts_a_postgres_deployment_the_sqlite_preflight_would_refuse(monkeypatch):
    """End to end through the CLI, with the *real* preflight and a stripped interpreter.

    A Postgres URL must reach the server; a SQLite one with the same broken interpreter
    must be refused. This is the reviewer's reproduction, both halves of it.
    """

    class NoExtensionSupport:
        def __getattr__(self, name):
            raise AttributeError(f"'sqlite3.Connection' object has no attribute {name!r}")

        def close(self):
            pass

    started: list[int] = []

    def fake_starter(*, port=0, log_file=None):
        started.append(port)
        return _FakeOwned(log_file="/fake/server.log")

    monkeypatch.setattr(session_mod, "_probe_sqlite_connection", lambda: NoExtensionSupport())
    monkeypatch.setattr(cli_mod, "start_owned_server", fake_starter)
    monkeypatch.setattr(cli_mod, "OpenBotClient", _FakeClient)
    monkeypatch.setattr(cli_mod, "run_session", lambda client, thread_id, **kwargs: 0)

    monkeypatch.setattr(session_mod, "_database_url", lambda: POSTGRES_URL)
    postgres_result = _invoke([])
    assert postgres_result.exit_code == 0, postgres_result.output
    assert "enable_load_extension" not in postgres_result.output
    assert started == [0]  # the server really was started

    started.clear()
    monkeypatch.setattr(session_mod, "_database_url", lambda: SQLITE_URL)
    sqlite_result = _invoke([])
    assert sqlite_result.exit_code == 1, sqlite_result.output
    assert "--enable-loadable-sqlite-extensions" in sqlite_result.output
    assert started == []  # refused before anything was bound


def test_start_owned_server_sets_listen_port_only_while_building_the_app(monkeypatch):
    """The port is exported for the app factory, then the environment is put back."""
    import os

    seen: list[str | None] = []

    def factory():
        seen.append(os.environ.get("OPENBOT_LISTEN_PORT"))
        return _mini_app()

    monkeypatch.delenv("OPENBOT_LISTEN_PORT", raising=False)
    owned = start_owned_server(app_factory=factory)
    try:
        assert seen == [str(owned.port)]
        assert "OPENBOT_LISTEN_PORT" not in os.environ
    finally:
        owned.stop()


def test_check_attached_server_accepts_a_live_server_and_rejects_a_dead_one():
    owned = start_owned_server(app_factory=_mini_app)
    try:
        check_attached_server(owned.base_url)  # does not raise
    finally:
        owned.stop()
    with pytest.raises(ServerStartupError, match="could not reach the OpenBot server"):
        check_attached_server(owned.base_url)


# ---------------------------------------------------------------------------
# REPL: one thread, one prompt, events printed as they arrive
# ---------------------------------------------------------------------------

def _detail(**over):
    detail = {"id": "t1", "title": "auto-named", "messages": [], "runs": [], "waiters": []}
    detail.update(over)
    return detail


class _FakeReplClient:
    """The slice of OpenBotClient the REPL uses, recording everything it is asked."""

    def __init__(self, detail=None, events=(), send_result=None, send_wait=2.0,
                 reconcile_detail=None, run_detail=None):
        self.detail = detail or _detail()
        self.reconcile_detail = reconcile_detail
        self.run_detail = dict(run_detail or {})
        self.fetched_runs: list[str] = []
        self.thread_fetches = 0
        self.events = list(events)
        self.send_result = send_result or {"message": {"id": "m1"}, "addressed": ["chief_of_staff"], "unaddressed": False}
        self.sent: list[str] = []
        self.resumed: list[tuple[str, dict]] = []
        self.streams = 0
        self.send_wait = send_wait
        # A real server publishes nothing for a thread until a message arrives, so the
        # fake stream holds off until the first send. That also keeps the
        # drain-before-send step empty, so the turn (never the drain) sees the events.
        self._sent = threading.Event()

    def send_message(self, thread_id, content, to=None, sender=None):
        self.sent.append(content)
        self._sent.set()
        return self.send_result

    def get_thread(self, thread_id, limit=50):
        self.thread_fetches += 1
        # The first fetch seeds the turn; later fetches are the reconcile passes, which
        # may report that a run the seed saw as open has since finished.
        if self.reconcile_detail is not None and self.thread_fetches > 1:
            return self.reconcile_detail
        return self.detail

    def get_run(self, run_id):
        self.fetched_runs.append(run_id)
        return self.run_detail.get(run_id, {"id": run_id, "status": "completed", "interrupt": None})

    def list_bots(self):
        return [{"handle": "chief_of_staff", "name": "Chief of Staff", "enabled": True, "active": True}]

    def resume_run(self, run_id, *, answer=None, decisions=None, interrupt_id=None):
        body = {}
        if answer is not None:
            body["answer"] = answer
        if decisions:
            body["decisions"] = decisions
        if interrupt_id:
            body["interrupt_id"] = interrupt_id
        self.resumed.append((run_id, body))
        return {"id": run_id, "status": "running"}

    def stream_events(self, thread_id=None):
        self.streams += 1
        self._sent.wait(self.send_wait)
        yield from self.events


def _scripted(lines):
    """An input_fn that hands out `lines` then raises EOFError."""
    it = iter(list(lines))

    def ask(prompt=""):
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None

    return ask


class _Output:
    """A recording sink: callable like ``print``, keeping every line for assertions."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def test_repl_reports_the_thread_and_exits_on_eof():
    c = _FakeReplClient()
    out = _Output()
    code = run_session(c, "t1", title="auto-named", input_fn=_scripted([]), output=out, quiet_grace=0.01)
    assert code == 0
    text = out.text
    assert "OpenBot session — thread t1" in text
    assert "auto-named" in text
    assert "Ending session." in text
    assert c.sent == []


def test_repl_slash_exit_and_slash_help():
    c = _FakeReplClient()
    out = _Output()
    code = run_session(c, "t1", input_fn=_scripted(["/help", "/exit"]), output=out, quiet_grace=0.01)
    assert code == 0
    assert HELP_TEXT in out.text
    assert c.sent == []


def test_repl_bots_lists_handles():
    c = _FakeReplClient()
    out = _Output()
    run_session(c, "t1", input_fn=_scripted(["/bots", "/exit"]), output=out, quiet_grace=0.01)
    assert "@chief_of_staff" in out.text


def test_repl_one_turn_streams_text_and_the_reply():
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {"event": "run.event", "data": {"run_id": "r1", "type": "text_delta", "payload": {"delta": "Aye, "}}},
        {"event": "run.event", "data": {"run_id": "r1", "type": "text_delta", "payload": {"delta": "on it."}}},
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
        {
            "event": "message.created",
            "data": {
                "id": "m2",
                "sender_name": "chief_of_staff",
                "content": "Aye, on it.",
                "created_at": "2026-10-20T10:00:00Z",
                "mentions": [],
            },
        },
    ]
    c = _FakeReplClient(events=events)
    out = _Output()
    code = run_session(
        c,
        "t1",
        input_fn=_scripted(["@chief_of_staff ring the bells"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.5,
    )
    assert code == 0
    text = out.text
    assert c.sent == ["@chief_of_staff ring the bells"]
    assert "[you] @chief_of_staff ring the bells" in text
    assert "on it." in text
    # The trickle of deltas is flushed onto its own line once the reply lands.
    assert "[2026-10-20" in text and "chief_of_staff" in text
    # One long-lived stream for the whole session, opened before the first message.
    assert c.streams == 1


def test_repl_reconciles_a_run_that_ended_while_the_stream_was_down():
    """A run open at seed time that the thread no longer lists has ended; the turn must
    fetch its final state instead of waiting on it forever.

    Regression test: the reconcile call passed one argument too many to
    ``_handle_run_updated``, so an SSE drop with an open run raised ``TypeError``
    straight out of ``run_session``. A stream that yields nothing is exactly what a
    dropped connection looks like to the turn loop, so no events are scripted here.
    """
    seed = _detail(runs=[{"id": "r1", "status": "running", "interrupt": None}])
    ended = _detail(runs=[])  # GET /threads/{id} lists only *open* runs
    c = _FakeReplClient(detail=seed, reconcile_detail=ended)
    out = _Output()
    code = run_session(
        c,
        "t1",
        input_fn=_scripted(["@chief_of_staff ring the bells"]),
        output=out,
        quiet_grace=0.01,
        reconcile_seconds=0.0,
        start_timeout=5.0,
    )
    assert code == 0
    assert c.fetched_runs == ["r1"]  # the final state was fetched directly
    assert c.thread_fetches >= 2  # the reconcile pass really ran
    # Nothing is open any more, so the prompt came back on its own.
    assert "Ending session." in out.text


def test_repl_reports_a_message_nobody_was_addressed_by():
    c = _FakeReplClient(send_result={"message": {"id": "m1"}, "addressed": [], "unaddressed": True})
    out = _Output()
    run_session(
        c,
        "t1",
        input_fn=_scripted(["hello?"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.05,
    )
    assert "no bot was addressed" in out.text
    # The server said nobody was addressed, so there is nothing to wait for: the turn is
    # skipped entirely rather than stalling for `start_timeout`.
    assert out.lines.count("you> ") == 0


def test_repl_does_not_stall_when_nobody_was_addressed():
    """An unaddressed message returns the prompt immediately (no start timeout wait)."""
    c = _FakeReplClient(send_result={"message": {"id": "m1"}, "addressed": [], "unaddressed": True})
    out = _Output()
    started = time.monotonic()
    code = run_session(
        c,
        "t1",
        input_fn=_scripted(["hello?", "/exit"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=30.0,  # would dominate the runtime if it were ever waited on
    )
    assert code == 0
    assert time.monotonic() - started < 5.0
    assert c.sent == ["hello?"]


def test_repl_says_so_when_the_mentioned_bot_does_not_exist():
    """An unknown @handle counts as "addressed" to the server, yet wakes nobody."""
    c = _FakeReplClient(send_result={"message": {"id": "m1"}, "addressed": [], "unaddressed": False})
    out = _Output()
    started = time.monotonic()
    run_session(c, "t1", input_fn=_scripted(["@nobody hi", "/exit"]), output=out, quiet_grace=0.01, start_timeout=30.0)
    assert time.monotonic() - started < 5.0
    assert "no bot received this" in out.text


def test_repl_warns_at_startup_when_the_server_has_no_bots():
    c = _FakeReplClient()
    c.list_bots = list
    out = _Output()
    run_session(c, "t1", input_fn=_scripted(["/exit"]), output=out, quiet_grace=0.01)
    assert "no bots" in out.text


def test_repl_gives_up_waiting_for_a_bot_and_returns_the_prompt():
    """A message no bot picks up must not hang the session."""
    c = _FakeReplClient()  # no events at all
    out = _Output()
    code = run_session(
        c,
        "t1",
        input_fn=_scripted(["hello?", "/exit"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.05,
    )
    assert code == 0
    assert c.sent == ["hello?"]


def test_repl_answers_a_question_interrupt_and_resumes_the_run():
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {
            "event": "run.updated",
            "data": {
                "id": "r1",
                "status": "waiting_human",
                "interrupt": {"kind": "question", "question": "Which gate?", "id": "i1"},
            },
        },
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
    ]
    c = _FakeReplClient(events=events)
    out = _Output()
    code = run_session(
        c,
        "t1",
        input_fn=_scripted(["muster the riders", "the east gate"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.5,
    )
    assert code == 0
    text = out.text
    assert "Which gate?" in text
    assert c.resumed == [("r1", {"answer": "the east gate", "interrupt_id": "i1"})]


def test_repl_does_not_ask_again_while_an_answer_waits_for_the_bot():
    question = {"kind": "question", "question": "Which gate?"}
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "waiting_human", "interrupt": question}},
        {
            "event": "run.updated",
            "data": {"id": "r1", "status": "waiting_human", "interrupt": {**question, "answered": True}},
        },
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
    ]
    c = _FakeReplClient(events=events)
    out = _Output()
    run_session(
        c,
        "t1",
        input_fn=_scripted(["muster the riders", "the east gate"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.5,
    )
    assert c.resumed == [("r1", {"answer": "the east gate"})]
    assert out.text.count("Which gate?") == 1


def test_repl_approves_a_tool_approval_interrupt():
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {
            "event": "run.updated",
            "data": {
                "id": "r1",
                "status": "waiting_human",
                "interrupt": {
                    "kind": "tool-approval",
                    "actions": [{"name": "run_shell"}, {"name": "write_file"}],
                },
            },
        },
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
    ]
    c = _FakeReplClient(events=events)
    out = _Output()
    run_session(
        c,
        "t1",
        input_fn=_scripted(["fix it", "y"]),
        output=out,
        quiet_grace=0.01,
        start_timeout=0.5,
    )
    assert "run_shell" in out.text
    assert c.resumed == [("r1", {"decisions": ["approve", "approve"]})]


def test_repl_rejects_when_the_person_declines():
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {
            "event": "run.updated",
            "data": {
                "id": "r1",
                "status": "waiting_human",
                "interrupt": {"kind": "tool-approval", "actions": [{"name": "run_shell"}]},
            },
        },
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
    ]
    c = _FakeReplClient(events=events)
    out = _Output()
    run_session(c, "t1", input_fn=_scripted(["do it", "n"]), output=out, quiet_grace=0.01, start_timeout=0.5)
    assert c.resumed == [("r1", {"decisions": ["reject"]})]


def test_repl_ignores_its_own_message_echoed_back():
    """The POST echoes the message onto the bus; it is printed once, not twice."""
    echo = {
        "id": "m1",
        "sender_name": "you",
        "content": "hello there",
        "created_at": "2026-10-20T10:00:00Z",
        "mentions": [],
    }
    c = _FakeReplClient(
        detail=_detail(messages=[echo]),
        events=[
            {"event": "message.created", "data": echo},
            {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
            {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
        ],
    )
    out = _Output()
    run_session(c, "t1", input_fn=_scripted(["hello there"]), output=out, quiet_grace=0.01, start_timeout=0.5)
    text = out.text
    assert text.count("hello there") == 1


def test_repl_survives_a_send_error_and_keeps_the_prompt():
    class Failing(_FakeReplClient):
        def send_message(self, thread_id, content, to=None, sender=None):
            raise OpenBotClientError("POST -> 500: nope")

    c = Failing()
    out = _Output()
    code = run_session(c, "t1", input_fn=_scripted(["hello", "/exit"]), output=out, quiet_grace=0.01)
    assert code == 0
    assert "Could not send message" in out.text


# ---------------------------------------------------------------------------
# Renderer wiring: the CLI picks the TUI on a terminal, plain output otherwise
# ---------------------------------------------------------------------------

# The presentation layer itself is covered in tests/test_openbot_cli_ui.py. These
# tests pin the choice the CLI makes and that the session loop really drives whatever
# renderer it is handed.


def test_cli_uses_the_plain_renderer_when_not_a_terminal(seams):
    """CliRunner's stdin/stdout are not terminals, so the default must be plain output.

    This is the scripting/CI contract: a piped run never gets a full-screen TUI.
    """
    from openbot_cli.ui import PlainUI

    result = _invoke([])
    assert result.exit_code == 0, result.output
    assert isinstance(seams["session"]["ui"], PlainUI)
    # The old seams are still passed through, so a caller that injects them is unharmed.
    assert seams["session"]["input_fn"] is input


def test_cli_forwards_the_plain_flag(seams, monkeypatch):
    seen: dict = {}

    def spy(**kwargs):
        from openbot_cli.ui import PlainUI

        seen.update(kwargs)
        return PlainUI()

    monkeypatch.setattr(cli_mod, "make_ui", spy)
    result = _invoke(["--plain"])
    assert result.exit_code == 0, result.output
    assert seen["plain"] is True


def test_cli_forwards_the_no_splash_flag(seams, monkeypatch):
    seen: dict = {}

    def spy(**kwargs):
        from openbot_cli.ui import PlainUI

        seen.update(kwargs)
        return PlainUI()

    monkeypatch.setattr(cli_mod, "make_ui", spy)
    result = _invoke(["--no-splash"])
    assert result.exit_code == 0, result.output
    assert seen["no_splash"] is True


def test_cli_asks_for_a_tui_by_default(seams, monkeypatch):
    seen: dict = {}

    def spy(**kwargs):
        from openbot_cli.ui import PlainUI

        seen.update(kwargs)
        return PlainUI()

    monkeypatch.setattr(cli_mod, "make_ui", spy)
    result = _invoke([])
    assert result.exit_code == 0, result.output
    # No --plain: make_ui is left to decide from the streams (it falls back itself).
    assert seen["plain"] is False


def test_plain_is_allowed_in_attach_mode(seams):
    result = _invoke(["--server", "http://remote.test:8000", "--plain"])
    assert result.exit_code == 0, result.output
    assert "session" in seams


def test_help_documents_the_tui_and_the_fallback():
    result = _invoke(["--help"])
    assert result.exit_code == 0, result.output
    assert "--plain" in result.output
    assert "TUI" in result.output
    assert "OPENBOT_CLI_PLAIN" in result.output
    # The splash controls are documented too.
    assert "--no-splash" in result.output
    assert "OPENBOT_CLI_SPLASH" in result.output


# ---------------------------------------------------------------------------
# The session loop drives the renderer protocol (so the TUI and the fallback
# cannot drift apart)
# ---------------------------------------------------------------------------


class _RecordingUI:
    """Minimal renderer that records the calls the session loop makes."""

    def __init__(self, inputs=()):
        self.calls: list[tuple] = []
        self._inputs = iter(inputs)

    def _record(self, name, *args):
        self.calls.append((name, *args))

    def start(self, thread_id, title=""):
        self._record("start", thread_id, title)

    def splash(self):
        self._record("splash")

    def finish(self, message):
        self._record("finish", message)

    def info(self, text):
        self._record("info", text)

    def user(self, text):
        self._record("user", text)

    def bot_started(self, handle):
        self._record("bot_started", handle)

    def reply_delta(self, text):
        self._record("reply_delta", text)

    def end_reply(self):
        self._record("end_reply")

    def message(self, m):
        self._record("message", m.get("id"))

    def ask(self, label):
        try:
            return next(self._inputs)
        except StopIteration:
            raise EOFError from None


def test_repl_drives_the_injected_renderer():
    """A bare `run_session(ui=...)` uses that renderer and announces the replying bot."""
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running", "actor_id": "a1"}},
        {"event": "run.event", "data": {"run_id": "r1", "type": "text_delta", "payload": {"delta": "on it"}}},
        {"event": "run.updated", "data": {"id": "r1", "status": "completed", "actor_id": "a1"}},
    ]
    c = _FakeReplClient(events=events)
    c.list_bots = lambda: [
        {"id": "a1", "handle": "chief_of_staff", "name": "Chief", "enabled": True, "active": True}
    ]
    ui = _RecordingUI(["@chief_of_staff go"])
    code = run_session(c, "t1", ui=ui, quiet_grace=0.01, start_timeout=0.5)

    assert code == 0
    assert ("start", "t1", "") in ui.calls
    assert ("user", "@chief_of_staff go") in ui.calls
    assert ("bot_started", "chief_of_staff") in ui.calls  # named from the actor map
    assert ("reply_delta", "on it") in ui.calls
    assert ("finish", "\nEnding session.") in ui.calls


def test_repl_calls_splash_once_before_the_banner():
    """The loop calls ``splash`` exactly once, and before ``start``.

    Ordering is the contract: the TUI clears the screen in ``splash``, so a banner drawn
    before it would be erased. The loop itself has no `isatty`/flag branch — it just calls
    the protocol method (the TUI draws, the plain renderer does nothing).
    """
    c = _FakeReplClient(events=[])
    ui = _RecordingUI(["/exit"])
    run_session(c, "t1", ui=ui, quiet_grace=0.01)

    splashes = [i for i, call in enumerate(ui.calls) if call[0] == "splash"]
    starts = [i for i, call in enumerate(ui.calls) if call[0] == "start"]
    assert splashes == [0], "splash must be called exactly once, first"
    assert starts and starts[0] > splashes[0], "the banner is drawn after the splash"


def test_repl_names_a_run_it_cannot_map_back_to_a_handle():
    """An unknown actor id must not turn into a missing header or a crash."""
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running", "actor_id": "ghost"}},
        {"event": "run.updated", "data": {"id": "r1", "status": "completed", "actor_id": "ghost"}},
    ]
    c = _FakeReplClient(events=events)
    ui = _RecordingUI(["hello", "/exit"])
    code = run_session(c, "t1", ui=ui, quiet_grace=0.01, start_timeout=0.5)
    assert code == 0
    assert ("bot_started", "bot") in ui.calls


def test_repl_announces_each_run_only_once():
    """Repeated run.updated(open) events for the same run must not reopen the header."""
    events = [
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {"event": "run.updated", "data": {"id": "r1", "status": "running"}},
        {"event": "run.updated", "data": {"id": "r1", "status": "completed"}},
    ]
    c = _FakeReplClient(events=events)
    ui = _RecordingUI(["go", "/exit"])
    run_session(c, "t1", ui=ui, quiet_grace=0.01, start_timeout=0.5)
    assert [c for c in ui.calls if c[0] == "bot_started"] == [("bot_started", "bot")]


# ---------------------------------------------------------------------------
# The command name contract
# ---------------------------------------------------------------------------

# The `openbot` command name is shared with the repository-root Electron launcher,
# so the terminal client must claim `openbot_cli` and leave `openbot` alone.


def test_pyproject_exposes_terminal_client_as_openbot_cli():
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text())["project"]["scripts"]
    assert scripts["openbot_cli"] == "openbot_cli.cli:cli"
    # `openbot` must stay free for the Electron launcher (see scripts/test_openbot.py).
    assert "openbot" not in scripts


def test_root_launcher_keeps_launching_electron():
    from pathlib import Path

    launcher = Path(__file__).resolve().parents[2] / "openbot"
    text = launcher.read_text()
    # The launcher delegates to `make app`, which aliases `make electron`. Pin the
    # delegation itself: bare words like "app" and "ROOT_DIRECTORY" appear elsewhere in
    # the script (comments, other variables), so asserting on those proves nothing.
    assert 'exec make -C "$repository_root" app ROOT_DIRECTORY="$workspace_root"' in text
    # ...and it must never invoke the terminal client's entry point instead.
    assert "openbot_cli" not in text
