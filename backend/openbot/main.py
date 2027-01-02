from __future__ import annotations

import asyncio
import html
import logging
import os
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
from dotenv import find_dotenv, load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from openbot.api import activity as activity_api
from openbot.api import (
    actors,
    bots,
    events,
    inbox,
    messages,
    providers,
    runs,
    scheduled,
    threads,
    tools,
)
from openbot.api import discord as discord_api
from openbot.api import mcp as mcp_api
from openbot.api import models as models_api
from openbot.api import settings as settings_api
from openbot.api import setup as setup_api
from openbot.api import slack as slack_api
from openbot.api import telegram as telegram_api
from openbot.api import workspace as workspace_api
from openbot.api.deps import require_api_key
from openbot.config import Settings, get_settings
from openbot.db.session import (
    create_all,
    ensure_sqlite_parent,
    make_engine,
    make_session_factory,
    run_migrations,
)
from openbot.logsetup import configure_logging
from openbot.mcp import build_mcp_manager
from openbot.runtime import activity, app_settings
from openbot.runtime.actors import ActorSystem
from openbot.runtime.bus import EventBus
from openbot.runtime.memory import MemoryReflector
from openbot.runtime.model_catalog import ModelCatalog
from openbot.runtime.persistence import open_langgraph_backends
from openbot.runtime.providers import chat_model, embeddings, small_chat_model
from openbot.runtime.renaming import finish_renames
from openbot.runtime.runner import Runner
from openbot.runtime.scheduler import Scheduler, recover_processing
from openbot.runtime.secrets import SecretBox, resolve_secret_key
from openbot.seed import (
    ensure_cron_actor,
    ensure_human_actor,
    grant_scratchpad_to_existing_bots,
    seed_demo_bots,
)
from openbot.services import Services
from openbot.tools.registry import build_registry

log = logging.getLogger(__name__)


async def build_services(settings: Settings) -> Services:
    ensure_sqlite_parent(settings.database_url)
    if ":memory:" in settings.database_url:
        engine = make_engine(settings.database_url)
        await create_all(engine)
    else:
        await run_migrations(settings.database_url)
        engine = make_engine(settings.database_url)
    services = Services(settings=settings, session_factory=make_session_factory(engine))
    stack = AsyncExitStack()
    services.registry = build_registry(settings)
    services.bus = EventBus()
    services.secrets = SecretBox(lambda: resolve_secret_key(settings))
    # Stored settings first: the embedding model and the provider keys it needs may live only in the
    # database (that is what the setup wizard writes), and the store's index is fixed when it is opened.
    await app_settings.apply_stored_overrides(services)
    emb = embeddings(settings)
    if emb is None:
        log.warning("no embedding provider configured; memory search will not be semantic")
    services.checkpointer, services.store = await stack.enter_async_context(open_langgraph_backends(settings, emb))
    services.langgraph_stack = stack
    services.model_factory = lambda actor: chat_model(actor.bot, settings)
    services.small_model_factory = lambda actor: small_chat_model(actor.bot, settings)
    services.reflector = MemoryReflector(services, settings.memory_reflection_delay)
    services.runner = Runner(services)
    # OPENBOT_SHELL_DOCKER: one container per thread for run_shell. Nothing is started here; the
    # first command creates its thread's container, and start_background reclaims orphans.
    shell_docker = settings.shell_docker_config
    if shell_docker is not None:
        from openbot.tools.builtin.shell_container import ShellContainerManager
        services.shell_containers = ShellContainerManager(shell_docker)
    services.http_client = httpx.AsyncClient(timeout=15)
    services.model_catalog = ModelCatalog(services.session_factory, services.http_client)
    services.actors = ActorSystem(services, settings.max_concurrent_runs)
    services.scheduler = Scheduler(services)
    services._owned_resources = [engine, stack, services.http_client]
    Path(settings.workspace_root).mkdir(parents=True, exist_ok=True)
    _log_startup(settings, services)
    return services


def _log_startup(settings: Settings, services: Services) -> None:
    """One line with every path the process actually resolved. Relative settings such as
    WORKSPACE_ROOT=./workspace depend on the cwd the server was started from, so this is the first
    thing to check when a bot reports files that "do not exist"."""
    dotenv = find_dotenv(usecwd=True)
    log.info("startup: cwd=%s dotenv=%s workspace_root=%s (WORKSPACE_ROOT=%s) tools_dir=%s database_url=%s "
             "bot_model=%s frontend_dist=%s log_file=%s log_level=%s tools=%d shell_docker=%s",
             os.getcwd(), dotenv or "<none>", Path(settings.workspace_root).resolve(), settings.workspace_root,
             Path(settings.tools_dir).resolve(), settings.database_url, settings.bot_model or settings.openrouter_model or "<default>",
             settings.frontend_dist, Path(settings.log_file).resolve(), settings.log_level,
             len(services.registry.specs()) if services.registry is not None else 0,
             settings.shell_docker_image if services.shell_containers is not None else "off")


async def close_services(services: Services) -> None:
    for r in services._owned_resources:
        if isinstance(r, AsyncExitStack | httpx.AsyncClient):
            await r.aclose()
        else:
            await r.dispose()


async def start_background(services: Services) -> None:
    if not services.env_defaults:                      # services built by hand (tests) skip build_services
        await app_settings.apply_stored_overrides(services)
    if services.model_catalog is not None:
        # First fetch (or a stale refresh) starts at boot, so the picker is populated by the first page load.
        await services.model_catalog.get("openrouter")
    await ensure_human_actor(services)
    await ensure_cron_actor(services)
    await grant_scratchpad_to_existing_bots(services)
    if services.settings.seed_demo_bots:
        await seed_demo_bots(services)
    if services.mcp is None and services.registry is not None:
        services.mcp = await build_mcp_manager(services)
    if services.mcp is not None:
        # Before the actors: a run that starts during boot should find the MCP tools already registered.
        await services.mcp.start()
    await activity.prune(services, services.settings.activity_log_retention_days)
    if services.shell_containers is not None:
        # Adopt this server's containers for threads that still exist and remove the rest, before any
        # run can start a second one for the same thread.
        from openbot.tools.builtin.shell_container import reclaim, start_sweeper
        await reclaim(services)
        # ...and then the idle sweeper, so a container whose thread has gone quiet is removed without
        # waiting for the next restart (design note section 2).
        await start_sweeper(services)
    if services.actors is not None:
        await services.actors.start()
    if services.scheduler is not None:
        await recover_processing(services)
        await services.scheduler.start()
    # Start the Telegram delivery listener if a bot token is configured.
    if services.settings.telegram_bot_token:
        from openbot.channels.telegram import TelegramDeliveryListener, TelegramLongPoller
        listener = TelegramDeliveryListener(services)
        await listener.start()
        services._telegram_listener = listener
        # Start long-polling transport unless webhook mode is explicitly selected.
        if services.settings.telegram_transport != "webhook":
            poller = TelegramLongPoller(services)
            await poller.start()
            services._telegram_poller = poller
        else:
            log.info("Telegram webhook transport selected; long-poller not started")

    # Start the Discord gateway client and delivery listener if a bot token is configured.
    if services.settings.discord_bot_token:
        from openbot.channels.discord import DiscordDeliveryListener, DiscordGatewayClient
        discord_listener = DiscordDeliveryListener(services)
        await discord_listener.start()
        services._discord_listener = discord_listener
        gateway = DiscordGatewayClient(services)
        await gateway.start()
        services._discord_gateway = gateway

    # Start the Slack delivery listener if a bot token is configured, and the Socket Mode client
    # unless webhook transport is explicitly selected.
    if services.settings.slack_bot_token:
        from openbot.channels.slack import SlackDeliveryListener, SlackSocketModeClient
        slack_listener = SlackDeliveryListener(services)
        await slack_listener.start()
        services._slack_listener = slack_listener
        if services.settings.slack_transport != "webhook":
            if services.settings.slack_app_token:
                socket = SlackSocketModeClient(services)
                await socket.start()
                services._slack_socket = socket
            else:
                log.info("Slack bot token set but no app-level token; Socket Mode not started (webhook transport available)")
        else:
            log.info("Slack webhook transport selected; Socket Mode not started")
            if not services.settings.slack_signing_secret:
                # The Events endpoint fails closed without a secret (api/slack.py), so every
                # Slack request will be refused. Say so loudly at boot, not only per request.
                log.warning(
                    "Slack webhook transport selected but SLACK_SIGNING_SECRET is unset: "
                    "/api/v1/channels/slack/events refuses every request until it is configured"
                )


async def stop_background(services: Services) -> None:
    # Stop the shell sweeper first: no `docker rm` should be in flight while the rest of the process
    # (the workspace, the database) is being closed underneath it.
    if services.shell_containers is not None:
        from openbot.tools.builtin.shell_container import stop_sweeper
        await stop_sweeper(services)
    # Stop the channel ingress clients (before actors, so no new messages enter).
    for attr in ("_telegram_poller", "_discord_gateway", "_slack_socket"):
        client = getattr(services, attr)
        if client is not None:
            await client.stop()
    # Stop the delivery listeners before actors (so no new deliveries start).
    for attr in ("_telegram_listener", "_discord_listener", "_slack_listener"):
        listener = getattr(services, attr)
        if listener is not None:
            await listener.stop()
    if services.scheduler is not None:
        await services.scheduler.stop()
    if services.actors is not None:
        await services.actors.stop()
    if services.mcp is not None:
        await services.mcp.stop()
    if services.model_catalog is not None:
        await services.model_catalog.close()
    # Bounded like the reflection below: a hung title call must not wedge the shutdown.
    await finish_renames(services, timeout=10)
    if services.reflector is not None:
        # Reflection is debounced by MEMORY_REFLECTION_DELAY (30s by default), so on a normal
        # restart the last run's memories are still sitting in the pending map. Run them now rather
        # than dropping them -- but bounded, so a hung provider call cannot wedge the shutdown.
        try:
            await asyncio.wait_for(services.reflector.flush(), timeout=10)
        except TimeoutError:
            log.warning("memory reflection did not finish within 10s; dropping pending memories")
        except Exception:
            log.exception("memory reflection failed during shutdown")
        await services.reflector.shutdown()


_BUSES_TO_CLOSE: list = []


def _install_uvicorn_exit_hook() -> None:
    """Wrap `uvicorn.Server.handle_exit` so the first shutdown signal also closes every registered bus.

    uvicorn's shutdown order is: stop accepting, wait for open connections to drain, then run the
    lifespan shutdown. An event-stream connection never drains on its own, so the lifespan hook is
    too late to end it and Ctrl+C hangs until a second Ctrl+C force-cancels the connections (logged
    as "Exception in ASGI application"). The same approach sse-starlette takes. It must run at import:
    uvicorn loads the app module *before* it installs its signal handlers, and those handlers bind
    `handle_exit` at that moment, so a patch applied any later is never called.
    """
    try:
        from uvicorn.server import Server
    except ImportError:                     # not running under uvicorn (other servers, tooling)
        return
    if getattr(Server.handle_exit, "_openbot_closes_buses", False):
        return
    original = Server.handle_exit

    def handle_exit(self, sig, frame):
        original(self, sig, frame)
        for bus in _BUSES_TO_CLOSE:
            bus.close()

    handle_exit._openbot_closes_buses = True  # type: ignore[attr-defined]
    Server.handle_exit = handle_exit


def close_buses_on_uvicorn_exit(bus) -> Callable[[], None]:
    """Register `bus` to be closed on uvicorn's first shutdown signal; returns an unregister function."""
    _BUSES_TO_CLOSE.append(bus)

    def unregister() -> None:
        if bus in _BUSES_TO_CLOSE:
            _BUSES_TO_CLOSE.remove(bus)

    return unregister


_install_uvicorn_exit_hook()


class SpaStaticFiles(StaticFiles):
    """Static files with a single-page-app history fallback.

    Routes such as /inbox or /bots/<id> exist only in the frontend router, so a browser refresh on one
    of them must load index.html and let the app route. Starlette's html mode only falls back to a
    404.html, so deep links 404ed. Unknown API paths and paths whose last segment looks like a file
    (has an extension) are left alone: a missing asset must stay a 404, not silently become the app shell.
    """

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # Not the app: a real 404 from the API namespace, or a path that names a file (has an extension).
            # StaticFiles hands over an OS path (api\v1\... on Windows), so compare with forward slashes.
            route = path.replace("\\", "/")
            if exc.status_code != 404 or route.startswith("api/") or "." in route.rsplit("/", 1)[-1]:
                raise
            return await super().get_response("index.html", scope)


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    load_dotenv(find_dotenv(usecwd=True))
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = app.state.services is None
        if owned:
            app.state.services = await build_services(settings)
        await start_background(app.state.services)
        unregister_bus = close_buses_on_uvicorn_exit(app.state.services.bus)
        try:
            yield
        finally:
            unregister_bus()
            await stop_background(app.state.services)
            if owned:
                await close_services(app.state.services)

    app = FastAPI(title="OpenBot", lifespan=lifespan)
    app.state.settings = settings
    app.state.services = services
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])

    public = APIRouter(prefix="/api/v1")

    @public.get("/health")
    async def health():
        return {"status": "ok"}

    @public.get("/mcp/oauth/callback", response_class=HTMLResponse, include_in_schema=False)
    async def mcp_oauth_callback(state: str = "", code: str | None = None, error: str | None = None,
                                 error_description: str | None = None):
        """Where the authorization server sends the browser back. Public: the browser carries no API key.
        Resolves the pending flow the SDK is waiting on (see mcp/oauth.py) and returns the user to Settings."""
        mgr = app.state.services.mcp if app.state.services is not None else None
        if mgr is None:
            raise HTTPException(400, "MCP is not initialised")
        if error:
            ok = mgr.flows.fail(state, error_description or error)
        else:
            ok = bool(code) and mgr.flows.complete(state, code)
        if not ok:
            raise HTTPException(400, "unknown or expired authorization state")
        # Everything here came from a third party's redirect: escape it, or the authorization server
        # (which legitimately holds the pending state) could run script on this origin.
        outcome = html.escape(f"Authorization failed: {error_description or error}" if error else "Authorization complete. Connecting...")
        return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8"><title>OpenBot</title>
<meta http-equiv="refresh" content="2;url=/settings"></head>
<body style="font-family:system-ui;padding:2rem"><p>{outcome}</p><p><a href="/settings">Back to Settings</a></p></body></html>""")

    api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])
    for r in (actors.router, bots.router, threads.router, messages.router, inbox.router, runs.router, tools.router,
              providers.router, models_api.router, events.router, settings_api.router, mcp_api.router, setup_api.router,
              workspace_api.router, activity_api.router, scheduled.router):
        api.include_router(r)
    app.include_router(public)
    app.include_router(api)
    # Telegram webhook must be public (Telegram sends updates without our API key).
    # Mounted at /api/v1/channels/telegram/* — no API-key guard.
    app.include_router(telegram_api.router, prefix="/api/v1")
    # Slack's Events API endpoint also cannot carry our API key, so it is mounted here too — but it
    # authenticates itself: the POST is refused unless slack_transport == "webhook" and a signing
    # secret is set (checked per request; see api/slack.py). Discord is gateway-only, so its router
    # is status only.
    app.include_router(slack_api.router, prefix="/api/v1")
    app.include_router(discord_api.router, prefix="/api/v1")

    dist = settings.frontend_dist
    if dist and Path(dist).is_dir():
        if not (Path(dist) / "index.html").is_file():
            log.warning("frontend_dist %s has no index.html; run `make build` (or `make run`, which builds first) "
                        "or the UI will 404", Path(dist).resolve())
        app.mount("/", SpaStaticFiles(directory=str(dist), html=True), name="frontend")
    return app


app = create_app()
