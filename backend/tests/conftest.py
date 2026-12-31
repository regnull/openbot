import os
from pathlib import Path

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from pydantic import AliasChoices

from openbot.config import Settings
from openbot.db.session import create_all, make_engine, make_session_factory
from openbot.main import create_app
from openbot.runtime.bus import EventBus
from openbot.runtime.renaming import finish_renames
from openbot.seed import ensure_cron_actor, ensure_human_actor
from openbot.services import Services
from openbot.tools.registry import build_registry
from tests.fakes import ScriptedChatModel

# `openbot.main` calls load_dotenv() (it is how LANGSMITH_* reach the langsmith SDK), so importing
# it for these tests copies a developer's repo-root .env into os.environ. pydantic-settings reads
# os.environ even when a test passes `_env_file=None`, so without this the unit suite fails locally
# for anyone with real provider keys configured, and quietly ships traces to LangSmith. CI has no
# .env, which is why it stays green there. An exported shell variable (CORS_ORIGINS=... pytest)
# leaks exactly the same way, so every setting OpenBot reads has to go, not just the secrets.
_STATIC_SETTING_VARS = (
    "DATABASE_URL", "OPENBOT_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
    "XAI_API_KEY", "EMBEDDING_MODEL", "EMBEDDING_DIMS", "LANGSMITH_TRACING", "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT", "LANGSMITH_ENDPOINT", "WORKSPACE_ROOT", "TOOLS_DIR", "MAX_CONCURRENT_RUNS",
    "MAX_BOT_HOPS", "HISTORY_TOKEN_BUDGET", "HISTORY_MAX_MESSAGES", "MEMORY_REFLECTION_DELAY",
    "SEED_DEMO_BOTS", "CORS_ORIGINS", "WEBHOOK_RETRY_DELAYS", "FRONTEND_DIST",
)


def _field_env_names() -> set[str]:
    """Every environment name a Settings field can be read from: the field name uppercased (how
    pydantic-settings reads it) *and* its `validation_alias`. The alias matters — a security
    boundary deliberately reads only its alias (`OPENBOT_SHELL_DOCKER`, never `SHELL_DOCKER`), so
    the uppercased field name alone leaves the real variable unscrubbed and an exported
    `OPENBOT_SHELL_DOCKER=1` leaks into the suite exactly as a `.env` line would."""
    names: set[str] = set()
    for name, field in Settings.model_fields.items():
        names.add(name.upper())
        alias = field.validation_alias
        if isinstance(alias, AliasChoices):
            choices = alias.choices
        elif alias is None:
            choices = ()
        else:
            choices = (alias,)
        for choice in choices:
            # Only string choices are environment names; AliasChoices may also carry a callable.
            if isinstance(choice, str):
                names.add(choice)
    return names


def _env_example_vars() -> tuple[str, ...]:
    """Every Settings field (uppercased) and validation alias, plus every name in .env.example, so a
    new setting is covered without editing the static list. `.env.example` now holds only boot-time
    settings, so the model is the real source."""
    names = set(_STATIC_SETTING_VARS) | _field_env_names()
    for parent in Path(__file__).resolve().parents:
        example = parent / ".env.example"
        if example.is_file():
            for line in example.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    names.add(line.split("=", 1)[0].strip())
            break
    return tuple(sorted(names))


_DOTENV_LEAKS = _env_example_vars()


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    for name in _DOTENV_LEAKS:
        monkeypatch.delenv(name, raising=False)
    assert not [n for n in _DOTENV_LEAKS if n in os.environ]
    # The `client` fixture imports openbot.main lazily, and that import's load_dotenv() runs *after* the
    # deletions above, so the first test to build a client got the developer's .env back, including
    # LANGSMITH_TRACING=true: the LangSmith tracer then serialized the scripted model (iterator and all)
    # into a trace and ate the script. load_dotenv never overrides a variable that is already set, so
    # pinning tracing off here holds no matter when the app module is first imported.
    monkeypatch.setenv("LANGSMITH_TRACING", "false")


@pytest.fixture
def settings(tmp_path) -> Settings:
    # A file-backed DB, not ":memory:": in-memory SQLite uses StaticPool, i.e. a single DBAPI
    # connection shared by every session, so once the actor system runs bots concurrently one
    # session's close (ROLLBACK) silently discards another's uncommitted writes.
    return Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db", workspace_root=tmp_path / "workspace",
                    tools_dir=tmp_path / "tools", log_file=tmp_path / "logs" / "openbot.log",
                    seed_demo_bots=False, memory_reflection_delay=0.01,
                    mcp_config=tmp_path / "mcp.json", mcp_token_key_file=tmp_path / "mcp_token.key",
                    secret_key_file=tmp_path / "secret.key",
                    webhook_retry_delays=[0.01, 0.01, 0.01], _env_file=None)


async def _noop(*_a, **_k):
    return []


_engines: list = []
_services: list = []


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engines():
    """Autouse, so it tears down last: dispose every engine built during the test. Without this the
    aiosqlite connection threads outlive the test's event loop and warn when it is already closed.
    A thread title still being generated in the background is dropped first, for the same reason."""
    yield
    while _services:
        await finish_renames(_services.pop(), timeout=0)
    while _engines:
        await _engines.pop().dispose()


async def build_test_services(settings: Settings, scripts: dict | None = None) -> Services:
    """Per-test file-backed DB, in-memory store/checkpointer, scripted models keyed by bot handle,
    @you present. Runner and actor system are attached here too (imported lazily)."""
    engine = make_engine(settings.database_url)
    _engines.append(engine)
    await create_all(engine)
    scripts = scripts if scripts is not None else {}
    services = Services(settings=settings, session_factory=make_session_factory(engine), _owned_resources=[engine])
    _services.append(services)
    services.registry = build_registry(settings)
    services.bus = EventBus()
    services.store = InMemoryStore()
    services.checkpointer = InMemorySaver()
    from openbot.runtime.secrets import SecretBox, resolve_secret_key
    services.secrets = SecretBox(lambda: resolve_secret_key(settings))
    iters: dict[str, object] = {}

    def factory(actor):
        # One iterator per handle, created lazily on first use, so a resumed run continues the script
        # and tests may still assign scripts[handle] in their body before the first run starts.
        # Do not materialize generators here: slow() must run in the model executor,
        # not block this event-loop thread before the cancellation tests can act.
        if actor.handle not in iters:
            iters[actor.handle] = iter(scripts.get(actor.handle, []))
        return ScriptedChatModel(messages=iters[actor.handle])

    services.model_factory = factory
    services.small_model_factory = factory
    try:
        from openbot.runtime.memory import MemoryReflector
        services.reflector = MemoryReflector(services, settings.memory_reflection_delay)
        services.reflector.make_manager = lambda bot: type("M", (), {"ainvoke": staticmethod(_noop)})()
    except ImportError:
        pass
    try:
        from openbot.runtime.runner import Runner
        services.runner = Runner(services)
    except ImportError:
        pass
    try:
        import httpx

        from openbot.runtime.actors import ActorSystem
        services.http_client = httpx.AsyncClient()
        services.actors = ActorSystem(services, settings.max_concurrent_runs)
    except ImportError:
        pass
    await ensure_human_actor(services)
    await ensure_cron_actor(services)
    return services


@pytest.fixture
def scripts() -> dict:
    return {}


@pytest_asyncio.fixture
async def services(settings, scripts) -> Services:
    s = await build_test_services(settings, scripts)
    if s.actors is not None:
        await s.actors.start()
    yield s
    if s.actors is not None:
        await s.actors.stop()
    if s.http_client is not None:
        await s.http_client.aclose()


@pytest_asyncio.fixture
async def client(settings, services):
    app = create_app(settings, services=services)
    async with LifespanManager(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
