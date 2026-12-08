"""Discord channel adapter for OpenBot.

Connects to the Discord Gateway (WebSocket) to receive direct messages and
channel @mentions, routes them into OpenBot threads via ``post_message``, and
delivers bot responses back to Discord channels via the REST API v10.

Configuration:
    - ``DISCORD_BOT_TOKEN``: Bot token from the Discord Developer Portal.
    - ``DISCORD_REQUIRE_MENTION``: When True (default), guild channel messages
      must @mention or reply to the bot. DMs always respond.
    - ``DISCORD_ALLOWED_CHANNEL_IDS``: Optional CSV allowlist of channel IDs.

Thread mapping:
    - Each Discord channel or DM gets one active thread
      (``external_ref = "discord:{channel_id}"``).
    - Sending ``/new`` or ``!new`` unlinks the current thread and starts a fresh
      one while preserving history.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from dataclasses import dataclass

import httpx
import websockets
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openbot.db.models import Actor, ExternalProfile, Thread
from openbot.runtime.delivery import create_thread, post_message
from openbot.services import Services

log = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "OpenBot (https://github.com/regnull/openbot, 1.0)"
DISCORD_PREFIX = "discord:"
DISCORD_THREAD_KIND = "chat"
DISCORD_MAX_MESSAGE_LEN = 2000

# Gateway intents: GUILDS (1<<0) | GUILD_MESSAGES (1<<9) | DIRECT_MESSAGES (1<<12) | MESSAGE_CONTENT (1<<15)
DISCORD_INTENTS = (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)

# Discord Gateway opcodes
_OP_DISPATCH = 0
_OP_HEARTBEAT = 1
_OP_IDENTIFY = 2
_OP_RESUME = 6
_OP_RECONNECT = 7
_OP_INVALID_SESSION = 9
_OP_HELLO = 10
_OP_HEARTBEAT_ACK = 11

# Non-recoverable Gateway close codes (authentication or disallowed/invalid intents)
_FATAL_CLOSE_CODES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})

# Discord message types that contain user text: DEFAULT (0) and REPLY (19)
_SUPPORTED_MESSAGE_TYPES = frozenset({0, 19})

# Built-in adapter commands; matched explicitly so Unix paths like /Users/foo are not treated as commands.
_COMMAND_RE = re.compile(r"^[!/](new|help|start)(?:\s+.*)?$", re.IGNORECASE)

_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 60.0
_MAX_SEND_ATTEMPTS = 3
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class _BoundedIdSet:
    """Fixed-capacity set preserving insertion order for duplicate-event suppression."""

    def __init__(self, maxlen: int = 2048) -> None:
        self._queue: deque[str] = deque()
        self._seen: set[str] = set()
        self._maxlen = maxlen

    def add_if_new(self, item_id: str) -> bool:
        if item_id in self._seen:
            return False
        if len(self._queue) >= self._maxlen:
            oldest = self._queue.popleft()
            self._seen.discard(oldest)
        self._queue.append(item_id)
        self._seen.add(item_id)
        return True


@dataclass
class DiscordMessage:
    """Parsed inbound Discord MESSAGE_CREATE event."""

    message_id: str
    channel_id: str
    user_id: str
    text: str
    display_name: str
    username: str | None = None
    guild_id: str | None = None
    timestamp: str | None = None
    is_dm: bool = False
    bot_mentioned: bool = False
    is_command: bool = False
    command: str | None = None


def _strip_bot_mentions(text: str, bot_user_id: str | None) -> str:
    if not bot_user_id:
        return text.strip()
    pattern = re.compile(rf"<@!?{re.escape(bot_user_id)}>")
    return pattern.sub("", text).strip()


def _is_bot_mentioned(data: dict, bot_user_id: str) -> bool:
    content = data.get("content") or ""
    if f"<@{bot_user_id}>" in content or f"<@!{bot_user_id}>" in content:
        return True
    for mention in data.get("mentions") or []:
        if isinstance(mention, dict) and str(mention.get("id", "")) == bot_user_id:
            return True
    ref = data.get("referenced_message")
    if isinstance(ref, dict):
        ref_author = ref.get("author") or {}
        if str(ref_author.get("id", "")) == bot_user_id:
            return True
    return False


def parse_discord_message(
    data: dict,
    *,
    bot_user_id: str | None = None,
    require_mention: bool = True,
    allowed_channel_ids: set[str] | None = None,
) -> DiscordMessage | None:
    """Parse a Discord MESSAGE_CREATE payload into a DiscordMessage, or None to ignore."""
    if not isinstance(data, dict):
        return None

    msg_type = data.get("type")
    if msg_type is not None and msg_type not in _SUPPORTED_MESSAGE_TYPES:
        return None

    author = data.get("author")
    if not isinstance(author, dict):
        return None

    # Ignore bots, webhooks, and self-messages to prevent loops.
    if author.get("bot") or data.get("webhook_id"):
        return None

    user_id = author.get("id")
    channel_id = data.get("channel_id")
    message_id = data.get("id")
    if not user_id or not channel_id or not message_id:
        return None

    user_id_str = str(user_id)
    channel_id_str = str(channel_id)
    message_id_str = str(message_id)

    if bot_user_id and user_id_str == str(bot_user_id):
        return None

    if allowed_channel_ids and channel_id_str not in allowed_channel_ids:
        return None

    guild_id = data.get("guild_id")
    guild_id_str = str(guild_id) if guild_id is not None else None
    is_dm = guild_id_str is None

    bot_mentioned = _is_bot_mentioned(data, str(bot_user_id)) if bot_user_id else False
    if not is_dm and require_mention and bot_user_id and not bot_mentioned:
        return None

    raw_content = data.get("content")
    if not isinstance(raw_content, str):
        return None

    cleaned_text = _strip_bot_mentions(raw_content, str(bot_user_id) if bot_user_id else None)
    if not cleaned_text:
        return None

    cmd_match = _COMMAND_RE.match(cleaned_text)
    is_command = cmd_match is not None
    command = cmd_match.group(1).lower() if cmd_match else None

    username = author.get("username")
    display_name = author.get("global_name") or username or f"Discord {user_id_str}"

    return DiscordMessage(
        message_id=message_id_str,
        channel_id=channel_id_str,
        user_id=user_id_str,
        text=cleaned_text,
        display_name=str(display_name),
        username=str(username) if username else None,
        guild_id=guild_id_str,
        timestamp=data.get("timestamp"),
        is_dm=is_dm,
        bot_mentioned=bot_mentioned,
        is_command=is_command,
        command=command,
    )


def split_discord_message(text: str, limit: int = DISCORD_MAX_MESSAGE_LEN) -> list[str]:
    """Split text into chunks that each fit within Discord's character limit."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        split_at = -1
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx > limit // 4:
                split_at = idx + len(sep) if sep != " " else idx
                break
        if split_at <= 0:
            split_at = limit
        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:limit]
            split_at = limit
        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    return chunks


def _parse_channel_id_from_ref(external_ref: str | None) -> str | None:
    """Extract channel_id from a ``discord:{channel_id}`` external_ref."""
    if external_ref and external_ref.startswith(DISCORD_PREFIX):
        channel_id = external_ref[len(DISCORD_PREFIX) :].strip()
        return channel_id or None
    return None


async def get_or_create_discord_actor(
    session: AsyncSession,
    user_id: str,
    display_name: str,
    username: str | None = None,
) -> Actor:
    """Get or create an external Actor representing a Discord user."""
    handle = f"dc_{user_id}"[:32]
    actor = (
        await session.execute(select(Actor).where(Actor.handle == handle))
    ).scalar_one_or_none()
    if actor is None:
        desc = f"Discord user {user_id}" + (f" (@{username})" if username else "")
        actor = Actor(
            kind="external",
            handle=handle,
            name=(display_name or f"Discord {user_id}")[:120],
            description=desc,
            external=ExternalProfile(webhook_url=None, webhook_secret=None),
        )
        session.add(actor)
        await session.flush()
    else:
        trimmed = (display_name or "")[:120]
        if trimmed and actor.name != trimmed:
            actor.name = trimmed
    return actor


async def get_or_create_discord_thread(
    services: Services,
    session: AsyncSession,
    channel_id: str,
    actor: Actor,
    *,
    is_dm: bool = False,
) -> Thread:
    """Get or create the active OpenBot thread bound to a Discord channel."""
    external_ref = f"{DISCORD_PREFIX}{channel_id}"
    thread = (
        await session.execute(
            select(Thread).where(Thread.external_ref == external_ref, Thread.deleted_at.is_(None))
        )
    ).scalar_one_or_none()

    if thread is None:
        title = f"Discord {actor.name}" if is_dm else f"Discord #{channel_id}"
        thread = await create_thread(
            services,
            session,
            title=title[:200],
            handles=[],
            created_by=actor,
            external_ref=external_ref,
            include_human=False,
            kind=DISCORD_THREAD_KIND,
        )
    return thread


async def handle_discord_command(
    services: Services,
    session: AsyncSession,
    message: DiscordMessage,
    actor: Actor,
) -> str | None:
    """Handle built-in Discord adapter commands. Returns reply text, or None."""
    if not message.is_command:
        return None

    if message.command == "new":
        external_ref = f"{DISCORD_PREFIX}{message.channel_id}"
        old_thread = (
            await session.execute(select(Thread).where(Thread.external_ref == external_ref))
        ).scalar_one_or_none()
        if old_thread is not None:
            old_thread.external_ref = None
            await session.flush()

        title = f"Discord {actor.name}" if message.is_dm else f"Discord #{message.channel_id}"
        await create_thread(
            services,
            session,
            title=title[:200],
            handles=[],
            created_by=actor,
            external_ref=external_ref,
            include_human=False,
            kind=DISCORD_THREAD_KIND,
        )
        return "New conversation started. I've cleared our previous context."

    if message.command in ("start", "help"):
        return (
            "OpenBot Discord adapter is active.\n"
            "- Mention me in a server channel or send a DM to chat.\n"
            "- Use `@handle` (for example `@engineer`) to address a specific OpenBot bot.\n"
            "- `/new` or `!new` starts a fresh OpenBot thread."
        )

    return None


async def process_discord_message(
    services: Services,
    session: AsyncSession,
    message: DiscordMessage,
    *,
    seen_ids: _BoundedIdSet | None = None,
) -> str | None:
    """Process a parsed inbound Discord message into OpenBot.

    Returns immediate response text for built-in commands, or None for normal
    messages (bot replies are delivered asynchronously by DiscordDeliveryListener).
    """
    if seen_ids is not None and not seen_ids.add_if_new(message.message_id):
        log.debug("Ignoring duplicate Discord message %s", message.message_id)
        return None

    actor = await get_or_create_discord_actor(
        session, message.user_id, message.display_name, message.username
    )

    if message.is_command:
        return await handle_discord_command(services, session, message, actor)

    thread = await get_or_create_discord_thread(
        services, session, message.channel_id, actor, is_dm=message.is_dm
    )

    try:
        await post_message(
            services,
            session,
            thread_id=thread.id,
            sender=actor,
            content=message.text,
            to_handles=[],
            meta={
                "discord": {
                    "message_id": message.message_id,
                    "channel_id": message.channel_id,
                    "guild_id": message.guild_id,
                    "user_id": message.user_id,
                    "username": message.username,
                    "timestamp": message.timestamp,
                }
            },
        )
    except Exception:
        log.exception("Failed to post Discord message to thread %s", thread.id)
        return "Error processing message."

    return None


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    """Determine retry delay from Discord rate-limit headers/body or exponential backoff."""
    if response.status_code == 429:
        try:
            body = response.json()
            if isinstance(body, dict) and "retry_after" in body:
                return min(max(float(body["retry_after"]), 0.1), _BACKOFF_CAP)
        except (ValueError, TypeError):
            pass
        header = response.headers.get("Retry-After")
        if header is not None:
            try:
                return min(max(float(header), 0.1), _BACKOFF_CAP)
            except ValueError:
                pass
    return min(_BACKOFF_BASE * (2 ** (attempt - 1)), _BACKOFF_CAP)


async def send_discord_message(
    bot_token: str,
    channel_id: str,
    text: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[dict] | None:
    """Send a message (split into <=2000-char chunks) to a Discord channel."""
    if not bot_token:
        log.warning("Discord bot token not configured")
        return None

    chunks = split_discord_message(text)
    if not chunks:
        return []

    url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
        "Content-Type": "application/json",
    }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=30)
    results: list[dict] = []
    try:
        for chunk in chunks:
            sent = await _send_chunk(http, url, headers, channel_id, chunk)
            if sent is None:
                return None
            results.append(sent)
        return results
    finally:
        if owns_client:
            await http.aclose()


async def _send_chunk(
    http: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    channel_id: str,
    chunk: str,
) -> dict | None:
    """Send a single Discord message chunk with bounded retries on transient errors."""
    for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
        try:
            response = await http.post(url, json={"content": chunk}, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if attempt >= _MAX_SEND_ATTEMPTS:
                log.error(
                    "Discord send failed for channel %s after %d attempts: %s",
                    channel_id,
                    attempt,
                    type(exc).__name__,
                )
                return None
            delay = min(_BACKOFF_BASE * (2 ** (attempt - 1)), _BACKOFF_CAP)
            log.warning(
                "Discord send transient error (%s) for channel %s; retrying in %.1fs",
                type(exc).__name__,
                channel_id,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        if 200 <= response.status_code < 300:
            return response.json()

        if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_SEND_ATTEMPTS:
            delay = _retry_delay(response, attempt)
            log.warning(
                "Discord API %d for channel %s; retrying in %.1fs",
                response.status_code,
                channel_id,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        log.error(
            "Discord API error %d delivering to channel %s",
            response.status_code,
            channel_id,
        )
        return None
    return None


async def deliver_to_discord(services: Services, channel_id: str, text: str) -> bool:
    """Deliver a bot reply to a Discord channel."""
    bot_token = services.settings.discord_bot_token
    if not bot_token:
        return False
    result = await send_discord_message(
        bot_token, channel_id, text, client=services.http_client
    )
    return result is not None


# ---------------------------------------------------------------------------
# Gateway WebSocket transport (inbound: Discord -> OpenBot)
# ---------------------------------------------------------------------------


class DiscordGatewayClient:
    """Maintains a Discord Gateway v10 WebSocket connection for inbound messages.

    Lifecycle:
        - ``start()`` starts the background connection task.
        - ``stop()`` cancels the heartbeat and gateway tasks cleanly.
    """

    def __init__(self, services: Services) -> None:
        self._services = services
        self._task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._running = False
        self._connected = False
        self._bot_user_id: str | None = None
        self._bot_username: str | None = None
        self._session_id: str | None = None
        self._resume_url: str | None = None
        self._seq: int | None = None
        self._ack_received = True
        self._seen_message_ids = _BoundedIdSet()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="discord-gateway")
        log.info("Discord gateway client started")

    async def stop(self) -> None:
        self._running = False
        self._connected = False
        await self._cancel_heartbeat()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        log.info("Discord gateway client stopped")

    async def _cancel_heartbeat(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

    async def _fetch_gateway_url(self, bot_token: str) -> str:
        """Query Discord /gateway/bot for the WebSocket URL."""
        headers = {
            "Authorization": f"Bot {bot_token}",
            "User-Agent": DISCORD_USER_AGENT,
        }
        client = self._services.http_client
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15)
        try:
            response = await http.get(f"{DISCORD_API_BASE}/gateway/bot", headers=headers)
        finally:
            if owns_client:
                await http.aclose()

        if response.status_code == 401:
            raise PermissionError("Discord bot token rejected (401 Unauthorized)")
        if response.status_code != 200:
            raise RuntimeError(f"Discord /gateway/bot returned {response.status_code}")

        url = response.json().get("url")
        if not url:
            raise RuntimeError("Discord /gateway/bot response missing url")
        return f"{url.rstrip('/')}/?v=10&encoding=json"

    async def _loop(self) -> None:
        backoff = _BACKOFF_BASE
        while self._running:
            token = self._services.settings.discord_bot_token
            if not token:
                log.warning("Discord bot token not configured; gateway paused")
                await asyncio.sleep(10)
                continue
            try:
                url = self._resume_url or await self._fetch_gateway_url(token)
                if "?" not in url:
                    url = f"{url.rstrip('/')}/?v=10&encoding=json"
                await self._run_session(url, token)
                backoff = _BACKOFF_BASE
            except asyncio.CancelledError:
                raise
            except PermissionError as exc:
                log.error("%s; stopping Discord gateway", exc)
                self._running = False
                self._connected = False
                return
            except websockets.exceptions.ConnectionClosed as exc:
                self._connected = False
                if exc.code in _FATAL_CLOSE_CODES:
                    log.error(
                        "Discord gateway closed with fatal code %s; stopping gateway",
                        exc.code,
                    )
                    self._running = False
                    return
                log.warning("Discord gateway disconnected (code=%s); reconnecting in %.1fs", exc.code, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_CAP)
            except (httpx.HTTPError, websockets.exceptions.WebSocketException, OSError, RuntimeError, ValueError) as exc:
                self._connected = False
                self._resume_url = None
                log.warning(
                    "Discord gateway error (%s); reconnecting in %.1fs",
                    type(exc).__name__,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_CAP)

    async def _run_session(self, url: str, token: str) -> None:
        async with websockets.connect(url, max_size=4 * 1024 * 1024) as ws:
            await self._consume_socket(ws, token)

    async def _consume_socket(self, ws, token: str) -> None:
        """Drive one WebSocket session until close, reconnect, or cancellation."""
        self._ack_received = True
        try:
            async for raw in ws:
                if not self._running:
                    break
                payload = json.loads(raw)
                should_reconnect = await self._handle_gateway_payload(ws, token, payload)
                if should_reconnect:
                    break
        finally:
            self._connected = False
            await self._cancel_heartbeat()

    async def _handle_gateway_payload(self, ws, token: str, payload: dict) -> bool:
        """Handle one Gateway JSON frame. Returns True if caller should reconnect."""
        op = payload.get("op")
        seq = payload.get("s")
        if seq is not None:
            self._seq = seq

        if op == _OP_HELLO:
            interval_ms = (payload.get("d") or {}).get("heartbeat_interval", 41250)
            await self._cancel_heartbeat()
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(ws, interval_ms / 1000.0),
                name="discord-heartbeat",
            )
            if self._session_id and self._seq is not None:
                await ws.send(
                    json.dumps(
                        {
                            "op": _OP_RESUME,
                            "d": {
                                "token": token,
                                "session_id": self._session_id,
                                "seq": self._seq,
                            },
                        }
                    )
                )
            else:
                await ws.send(
                    json.dumps(
                        {
                            "op": _OP_IDENTIFY,
                            "d": {
                                "token": token,
                                "intents": DISCORD_INTENTS,
                                "properties": {
                                    "os": "linux",
                                    "browser": "openbot",
                                    "device": "openbot",
                                },
                            },
                        }
                    )
                )
            return False

        if op == _OP_HEARTBEAT_ACK:
            self._ack_received = True
            return False

        if op == _OP_HEARTBEAT:
            await ws.send(json.dumps({"op": _OP_HEARTBEAT, "d": self._seq}))
            return False

        if op == _OP_RECONNECT:
            log.info("Discord gateway requested reconnect")
            return True

        if op == _OP_INVALID_SESSION:
            resumable = bool(payload.get("d"))
            if not resumable:
                self._session_id = None
                self._resume_url = None
                self._seq = None
            await asyncio.sleep(2.0)
            return True

        if op == _OP_DISPATCH:
            await self._handle_dispatch(payload.get("t"), payload.get("d") or {})
        return False

    async def _heartbeat_loop(self, ws, interval_s: float) -> None:
        while self._running:
            await asyncio.sleep(interval_s)
            if not self._ack_received:
                log.warning("Discord gateway heartbeat ACK missed; closing connection")
                await ws.close(code=4000)
                return
            self._ack_received = False
            await ws.send(json.dumps({"op": _OP_HEARTBEAT, "d": self._seq}))

    async def _handle_dispatch(self, event_type: str | None, data: dict) -> None:
        if event_type == "READY":
            user = data.get("user") or {}
            self._bot_user_id = str(user["id"]) if user.get("id") else None
            self._bot_username = user.get("username")
            self._session_id = data.get("session_id")
            self._resume_url = data.get("resume_gateway_url")
            self._connected = True
            log.info("Discord gateway ready as %s (id=%s)", self._bot_username, self._bot_user_id)
            return

        if event_type == "RESUMED":
            self._connected = True
            log.info("Discord gateway session resumed")
            return

        if event_type == "MESSAGE_CREATE":
            await self._handle_message_create(data)

    async def _handle_message_create(self, data: dict) -> None:
        settings = self._services.settings
        allowed = (
            {str(c) for c in settings.discord_allowed_channel_ids}
            if settings.discord_allowed_channel_ids
            else None
        )
        msg = parse_discord_message(
            data,
            bot_user_id=self._bot_user_id,
            require_mention=settings.discord_require_mention,
            allowed_channel_ids=allowed,
        )
        if msg is None:
            return

        async with self._services.session_factory() as session:
            response_text = await process_discord_message(
                self._services, session, msg, seen_ids=self._seen_message_ids
            )

        if response_text:
            await deliver_to_discord(self._services, msg.channel_id, response_text)


# ---------------------------------------------------------------------------
# Delivery listener (outbound: OpenBot -> Discord)
# ---------------------------------------------------------------------------


class DiscordDeliveryListener:
    """Subscribes to EventBus and delivers bot replies to Discord channels."""

    def __init__(self, services: Services) -> None:
        self._services = services
        self._task: asyncio.Task | None = None
        self._running = False
        self._delivered_ids = _BoundedIdSet()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="discord-delivery")
        log.info("Discord delivery listener started")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        log.info("Discord delivery listener stopped")

    async def _loop(self) -> None:
        bus = self._services.bus
        async with bus.subscribe(thread_id=None) as queue:
            while self._running:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                except TimeoutError:
                    continue
                if event is None:
                    break
                if event.get("event") != "message.created":
                    continue
                await self._handle_event(event)

    async def _handle_event(self, event: dict) -> None:
        thread_id = event.get("thread_id")
        data = event.get("data", {})
        if not thread_id or not data:
            return

        if data.get("sender_kind") != "bot":
            return

        content = data.get("content", "")
        if not content:
            return

        message_id = data.get("id")
        if message_id and not self._delivered_ids.add_if_new(str(message_id)):
            log.debug("Skipping duplicate outbound Discord delivery for message %s", message_id)
            return

        try:
            async with self._services.session_factory() as session:
                thread = await session.get(Thread, thread_id)
                if thread is None or thread.deleted_at is not None or not thread.external_ref:
                    return
                channel_id = _parse_channel_id_from_ref(thread.external_ref)
                if channel_id is None:
                    return
                await deliver_to_discord(self._services, channel_id, content)
        except Exception:
            log.exception("Failed to deliver bot message to Discord channel (thread=%s)", thread_id)
