from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openbot.config import Settings


@dataclass
class Services:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    registry: Any = None       # ToolRegistry
    bus: Any = None            # EventBus
    store: Any = None          # langgraph BaseStore
    checkpointer: Any = None   # langgraph BaseCheckpointSaver
    actors: Any = None         # ActorSystem
    runner: Any = None         # Runner
    reflector: Any = None      # MemoryReflector
    model_factory: Callable[[Any], Any] | None = None  # (Actor) -> BaseChatModel
    small_model_factory: Callable[[Any], Any] | None = None  # (Actor) -> BaseChatModel
    http_client: Any = None    # httpx.AsyncClient for webhook delivery
    model_catalog: Any = None  # runtime.model_catalog.ModelCatalog (models.dev cache)
    mcp: Any = None            # McpManager
    secrets: Any = None        # runtime.secrets.SecretBox for secrets stored in the database
    langgraph_stack: Any = None  # AsyncExitStack holding the checkpointer/store; replaced when embeddings change
    env_defaults: dict = field(default_factory=dict)  # tunables' values before stored overrides (see runtime/app_settings.py)
    # One Docker container per thread for run_shell, when OPENBOT_SHELL_DOCKER is set
    # (tools/builtin/shell_container.py). None means run_shell runs on the host.
    shell_containers: Any = None
    _owned_resources: list = field(default_factory=list)
    _telegram_listener: Any = None  # TelegramDeliveryListener (started in start_background)
    _telegram_poller: Any = None  # TelegramLongPoller (started in start_background for long-polling mode)
    _discord_gateway: Any = None  # DiscordGatewayClient (started in start_background)
    _discord_listener: Any = None  # DiscordDeliveryListener (started in start_background)
    _slack_socket: Any = None  # SlackSocketModeClient (started in start_background for socket-mode transport)
    _slack_listener: Any = None  # SlackDeliveryListener (started in start_background)
    _seed_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _rename_tasks: set = field(default_factory=set)  # thread titles being generated (runtime/renaming.py)
    _summary_tasks: dict[tuple[str, str], asyncio.Task] = field(default_factory=dict)
    scheduler: Any = None
