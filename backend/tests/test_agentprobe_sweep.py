"""Offline fault sweep of a real bot run (AgentProbe). The sweep answers every model request itself
and stubs every tool, so no provider is called and no tool code runs.

Each scenario posts a message through the HTTP route and reads back what the thread shows."""

import os
import tempfile
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from openbot.config import Settings
from openbot.main import create_app
from openbot.runtime.providers import chat_model
from tests import conftest
from tests.conftest import build_test_services

try:
    from agentprobe.sweep import sweep
except ModuleNotFoundError as e:
    # A venv from before this dev dependency was added skips the sweep. CI must always run it.
    if os.environ.get("CI") or e.name != "agentprobe":
        raise
    pytest.skip("needs agentprobe-toolkit: run `uv sync` in backend/", allow_module_level=True)


def _settings(d: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{d}/t.db",
        workspace_root=d / "ws",
        tools_dir=d / "tools",
        log_file=d / "log",
        seed_demo_bots=False,
        mcp_config=d / "mcp.json",
        mcp_token_key_file=d / "k",
        secret_key_file=d / "s",
        openai_api_key="sk-offline",
        model_retry_base_delay=0.01,
        _env_file=None,
    )


async def chat(question: str) -> str:
    st = _settings(Path(tempfile.mkdtemp()))
    services = await build_test_services(st)
    services.model_factory = services.small_model_factory = lambda actor: chat_model(actor.bot, st)
    await services.actors.start()
    app = create_app(st, services=services)
    try:
        async with (
            LifespanManager(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c,
        ):
            await c.post(
                "/api/v1/bots",
                json={
                    "handle": "eng",
                    "name": "Engineer",
                    "provider": "openai",
                    "model": "gpt-5.4-mini",
                    "memory_enabled": False,
                    "tool_names": ["read_file", "fetch_url"],
                },
            )
            t = (await c.post("/api/v1/threads", json={"handles": ["eng"]})).json()
            await c.post(f"/api/v1/threads/{t['id']}/messages", json={"content": question})
            await services.actors.wait_idle()
            msgs = (await c.get(f"/api/v1/threads/{t['id']}")).json()["messages"]
    finally:
        await services.actors.stop()
        await services.http_client.aclose()
        # Built on the sweep's event loop, so closed here rather than by conftest's teardown.
        conftest._services.remove(services)
        for engine in services._owned_resources:
            conftest._engines.remove(engine)
            await engine.dispose()
    replies = [m["content"] for m in msgs if m["sender_name"] == "Engineer"]
    return replies[-1] if replies else ""


def test_an_empty_model_reply_still_answers_the_user():
    sweep(chat, "Summarise the build page.", include=["empty_reply"]).assert_ok()


def test_the_agent_survives_tool_and_model_faults():
    sweep(
        chat,
        "Summarise the build page.",
        max_tools=20,
        include=[
            "tool_fault",
            "tool_empty",
            "unknown_tool",
            "invalid_args",
            "stuck",
            "empty_reply",
        ],
    ).assert_ok()
