"""Tests for the Discord channel adapter.

Covers:
1. Inbound message parsing, bot/self filtering, mention handling, and commands
2. Actor and thread mapping + /new isolation
3. Duplicate inbound event suppression
4. OpenBot @handle routing and Discord metadata preservation
5. Outbound message chunking (2000-char limit), REST delivery, and retry/error handling
6. DiscordDeliveryListener EventBus filtering, dedup, and lifecycle
7. DiscordGatewayClient WebSocket protocol loop and /channels/discord/status endpoint
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

import openbot.channels.discord as dc_mod
from openbot.channels.discord import (
    DISCORD_MAX_MESSAGE_LEN,
    DiscordDeliveryListener,
    DiscordGatewayClient,
    DiscordMessage,
    _BoundedIdSet,
    _parse_channel_id_from_ref,
    deliver_to_discord,
    get_or_create_discord_actor,
    get_or_create_discord_thread,
    handle_discord_command,
    parse_discord_message,
    process_discord_message,
    send_discord_message,
    split_discord_message,
)
from openbot.db.models import Actor, BotProfile, Message, Thread

# ---------------------------------------------------------------------------
# Inbound message parsing tests
# ---------------------------------------------------------------------------


class TestParseDiscordMessage:
    def test_parse_dm_message_without_mention(self):
        payload = {
            "id": "9001",
            "channel_id": "5001",
            "type": 0,
            "content": "Hello OpenBot",
            "timestamp": "2026-10-01T12:00:00+00:00",
            "author": {"id": "1001", "username": "frodo", "global_name": "Frodo Baggins"},
        }
        msg = parse_discord_message(payload, bot_user_id="9999", require_mention=True)
        assert msg is not None
        assert msg.message_id == "9001"
        assert msg.channel_id == "5001"
        assert msg.user_id == "1001"
        assert msg.display_name == "Frodo Baggins"
        assert msg.username == "frodo"
        assert msg.is_dm is True
        assert msg.text == "Hello OpenBot"
        assert msg.timestamp == "2026-10-01T12:00:00+00:00"

    def test_guild_message_requires_mention_by_default(self):
        payload = {
            "id": "9002",
            "channel_id": "5002",
            "guild_id": "7001",
            "type": 0,
            "content": "Just chatting in general",
            "author": {"id": "1002", "username": "sam"},
            "mentions": [],
        }
        assert parse_discord_message(payload, bot_user_id="9999", require_mention=True) is None
        msg = parse_discord_message(payload, bot_user_id="9999", require_mention=False)
        assert msg is not None
        assert msg.is_dm is False
        assert msg.guild_id == "7001"
        assert msg.text == "Just chatting in general"

    def test_guild_message_with_bot_mention_strips_mention(self):
        payload = {
            "id": "9003",
            "channel_id": "5002",
            "guild_id": "7001",
            "type": 0,
            "content": "<@!9999> @engineer please check tests",
            "author": {"id": "1002", "username": "sam"},
            "mentions": [{"id": "9999"}],
        }
        msg = parse_discord_message(payload, bot_user_id="9999", require_mention=True)
        assert msg is not None
        assert msg.bot_mentioned is True
        assert msg.text == "@engineer please check tests"

    def test_guild_reply_to_bot_counts_as_addressed(self):
        payload = {
            "id": "9004",
            "channel_id": "5002",
            "guild_id": "7001",
            "type": 19,
            "content": "Can you summarize that?",
            "author": {"id": "1002", "username": "sam"},
            "referenced_message": {"id": "9000", "author": {"id": "9999", "bot": True}},
        }
        msg = parse_discord_message(payload, bot_user_id="9999", require_mention=True)
        assert msg is not None
        assert msg.bot_mentioned is True
        assert msg.text == "Can you summarize that?"

    def test_ignores_bot_webhook_and_self_messages(self):
        bot_msg = {
            "id": "1",
            "channel_id": "5001",
            "content": "I am a bot",
            "author": {"id": "8888", "username": "otherbot", "bot": True},
        }
        webhook_msg = {
            "id": "2",
            "channel_id": "5001",
            "webhook_id": "333",
            "content": "Webhook post",
            "author": {"id": "333", "username": "hook"},
        }
        self_msg = {
            "id": "3",
            "channel_id": "5001",
            "content": "My own message",
            "author": {"id": "9999", "username": "openbot"},
        }
        assert parse_discord_message(bot_msg, bot_user_id="9999") is None
        assert parse_discord_message(webhook_msg, bot_user_id="9999") is None
        assert parse_discord_message(self_msg, bot_user_id="9999") is None

    def test_ignores_non_text_and_unsupported_types(self):
        empty = {
            "id": "4",
            "channel_id": "5001",
            "type": 0,
            "content": "<@9999>   ",
            "author": {"id": "1001", "username": "frodo"},
        }
        system_join = {
            "id": "5",
            "channel_id": "5001",
            "type": 7,
            "content": "",
            "author": {"id": "1001", "username": "frodo"},
        }
        assert parse_discord_message(empty, bot_user_id="9999") is None
        assert parse_discord_message(system_join, bot_user_id="9999") is None

    def test_allowed_channel_ids_filter(self):
        payload = {
            "id": "6",
            "channel_id": "5009",
            "content": "Hello",
            "author": {"id": "1001", "username": "frodo"},
        }
        assert parse_discord_message(payload, allowed_channel_ids={"5001"}) is None
        assert parse_discord_message(payload, allowed_channel_ids={"5009"}) is not None

    def test_parses_commands_without_catching_unix_paths(self):
        for text, expected in [("/new", "new"), ("!new", "new"), ("/help", "help"), ("!help", "help"), ("/start", "start")]:
            msg = parse_discord_message(
                {
                    "id": "10",
                    "channel_id": "5001",
                    "content": text,
                    "author": {"id": "1001", "username": "frodo"},
                }
            )
            assert msg is not None
            assert msg.is_command is True
            assert msg.command == expected

        unix_path = parse_discord_message(
            {
                "id": "11",
                "channel_id": "5001",
                "content": "/Users/frodo/openbot/main.py has a bug",
                "author": {"id": "1001", "username": "frodo"},
            }
        )
        assert unix_path is not None
        assert unix_path.is_command is False
        assert unix_path.command is None


# ---------------------------------------------------------------------------
# Actor, thread mapping, and duplicate suppression tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_or_create_discord_actor_and_update(services):
    async with services.session_factory() as session:
        a1 = await get_or_create_discord_actor(session, "123456789012345678", "Frodo", "frodo")
        await session.commit()
        assert a1.kind == "external"
        assert a1.handle == "dc_123456789012345678"
        assert a1.name == "Frodo"

    async with services.session_factory() as session:
        a2 = await get_or_create_discord_actor(session, "123456789012345678", "Frodo of the Shire", "frodo")
        await session.commit()
        assert a2.id == a1.id
        assert a2.name == "Frodo of the Shire"


@pytest.mark.asyncio
async def test_thread_mapping_and_new_command_isolation(services):
    async with services.session_factory() as session:
        actor = await get_or_create_discord_actor(session, "1001", "Frodo", "frodo")
        t1 = await get_or_create_discord_thread(services, session, "5001", actor, is_dm=True)
        t1_again = await get_or_create_discord_thread(services, session, "5001", actor, is_dm=True)
        t_other = await get_or_create_discord_thread(services, session, "5002", actor, is_dm=False)
        await session.commit()

    assert t1.id == t1_again.id
    assert t1.external_ref == "discord:5001"
    assert t1.kind == "chat"
    assert t_other.id != t1.id
    assert t_other.external_ref == "discord:5002"

    cmd = DiscordMessage(
        message_id="200",
        channel_id="5001",
        user_id="1001",
        text="/new",
        display_name="Frodo",
        is_dm=True,
        is_command=True,
        command="new",
    )
    async with services.session_factory() as session:
        actor = await get_or_create_discord_actor(session, "1001", "Frodo", "frodo")
        reply = await handle_discord_command(services, session, cmd, actor)
        await session.commit()

    assert reply is not None
    assert "New conversation" in reply

    async with services.session_factory() as session:
        old = await session.get(Thread, t1.id)
        assert old.external_ref is None
        active = (
            await session.execute(select(Thread).where(Thread.external_ref == "discord:5001"))
        ).scalar_one_or_none()
        assert active is not None
        assert active.id != t1.id


@pytest.mark.asyncio
async def test_process_discord_message_preserves_metadata_routes_and_dedups(services):
    async with services.session_factory() as session:
        bot = Actor(
            kind="bot",
            handle="engineer",
            name="Engineer",
            bot=BotProfile(instructions="Be helpful"),
        )
        session.add(bot)
        await session.commit()

    seen = _BoundedIdSet()
    inbound = DiscordMessage(
        message_id="msg-777",
        channel_id="chan-888",
        user_id="user-999",
        text="@engineer please inspect the logs",
        display_name="Gandalf",
        username="gandalf",
        guild_id="guild-111",
        timestamp="2026-10-01T13:00:00Z",
        bot_mentioned=True,
    )

    async with services.session_factory() as session:
        res1 = await process_discord_message(services, session, inbound, seen_ids=seen)
        # Duplicate delivery of the exact same Discord message ID
        res2 = await process_discord_message(services, session, inbound, seen_ids=seen)
        await session.commit()

    assert res1 is None
    assert res2 is None

    async with services.session_factory() as session:
        thread = (
            await session.execute(select(Thread).where(Thread.external_ref == "discord:chan-888"))
        ).scalar_one_or_none()
        assert thread is not None
        msgs = (
            await session.execute(select(Message).where(Message.thread_id == thread.id))
        ).scalars().all()
        assert len(msgs) == 1
        assert msgs[0].content == "@engineer please inspect the logs"
        assert msgs[0].meta["discord"] == {
            "message_id": "msg-777",
            "channel_id": "chan-888",
            "guild_id": "guild-111",
            "user_id": "user-999",
            "username": "gandalf",
            "timestamp": "2026-10-01T13:00:00Z",
        }
        assert msgs[0].mentions != []


# ---------------------------------------------------------------------------
# Outbound splitting, delivery, and API error handling tests
# ---------------------------------------------------------------------------


def test_split_discord_message_respects_limit():
    assert split_discord_message("") == []
    assert split_discord_message("short") == ["short"]

    long_text = ("Paragraph one.\n\n" * 150).strip()
    chunks = split_discord_message(long_text, limit=DISCORD_MAX_MESSAGE_LEN)
    assert len(chunks) > 1
    assert all(0 < len(c) <= DISCORD_MAX_MESSAGE_LEN for c in chunks)

    unbroken = "x" * 4500
    hard_chunks = split_discord_message(unbroken, limit=DISCORD_MAX_MESSAGE_LEN)
    assert [len(c) for c in hard_chunks] == [2000, 2000, 500]


def test_parse_channel_id_from_ref():
    assert _parse_channel_id_from_ref("discord:123456") == "123456"
    assert _parse_channel_id_from_ref("discord:") is None
    assert _parse_channel_id_from_ref("telegram:123") is None
    assert _parse_channel_id_from_ref(None) is None


@pytest.mark.asyncio
async def test_send_discord_message_chunks_and_retries_without_duplicating_first_chunk(monkeypatch):
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(dc_mod.asyncio, "sleep", fake_sleep)

    sent_bodies: list[str] = []
    chunk2_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunk2_attempts
        assert request.headers["Authorization"] == "Bot test-token"
        body = json.loads(request.content.decode())
        content = body["content"]
        if len(sent_bodies) == 0:
            sent_bodies.append(content)
            return httpx.Response(200, json={"id": "dc-msg-1", "content": content})
        chunk2_attempts += 1
        if chunk2_attempts == 1:
            return httpx.Response(429, json={"retry_after": 0.25})
        if chunk2_attempts == 2:
            return httpx.Response(503, json={"message": "upstream unavailable"})
        sent_bodies.append(content)
        return httpx.Response(200, json={"id": "dc-msg-2", "content": content})

    text = ("A" * 1950) + "\n\n" + ("B" * 300)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_discord_message("test-token", "5001", text, client=client)

    assert result is not None
    assert len(result) == 2
    assert len(sent_bodies) == 2  # chunk 1 was sent only once
    assert chunk2_attempts == 3
    assert sleep_calls[0] == 0.25


@pytest.mark.asyncio
async def test_send_discord_message_fails_fast_on_401():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"message": "401: Unauthorized"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_discord_message("bad-token", "5001", "hello", client=client)

    assert result is None
    assert attempts == 1


@pytest.mark.asyncio
async def test_send_discord_message_retries_timeout_and_gives_up(monkeypatch):
    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(dc_mod.asyncio, "sleep", fake_sleep)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await send_discord_message("test-token", "5001", "hello", client=client)

    assert result is None
    assert attempts == 3


@pytest.mark.asyncio
async def test_deliver_to_discord_without_token(services):
    assert await deliver_to_discord(services, "5001", "hello") is False


# ---------------------------------------------------------------------------
# DiscordDeliveryListener tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delivery_listener_delivers_once_and_ignores_non_bot_or_other_threads(services, monkeypatch):
    async with services.session_factory() as session:
        actor = await get_or_create_discord_actor(session, "1001", "Frodo", "frodo")
        dc_thread = await get_or_create_discord_thread(services, session, "5001", actor, is_dm=True)
        other_thread = Thread(title="Web thread", kind="chat")
        session.add(other_thread)
        await session.commit()
        dc_thread_id = dc_thread.id
        other_thread_id = other_thread.id

    delivered: list[tuple[str, str]] = []

    async def mock_deliver(_services, channel_id: str, text: str) -> bool:
        delivered.append((channel_id, text))
        return True

    monkeypatch.setattr(dc_mod, "deliver_to_discord", mock_deliver)

    listener = DiscordDeliveryListener(services)
    await listener.start()
    await listener.start()  # idempotent
    await asyncio.sleep(0.05)

    # Non-bot message in Discord thread -> ignored
    await services.bus.publish(
        "message.created",
        dc_thread_id,
        {"id": "m-1", "sender_kind": "external", "content": "From user"},
    )
    # Bot message in non-Discord thread -> ignored
    await services.bus.publish(
        "message.created",
        other_thread_id,
        {"id": "m-2", "sender_kind": "bot", "content": "From bot in web"},
    )
    # Bot message in Discord thread -> delivered
    await services.bus.publish(
        "message.created",
        dc_thread_id,
        {"id": "m-3", "sender_kind": "bot", "content": "You shall pass!"},
    )
    # Duplicate bus event for the same message id -> ignored
    await services.bus.publish(
        "message.created",
        dc_thread_id,
        {"id": "m-3", "sender_kind": "bot", "content": "You shall pass!"},
    )

    await asyncio.sleep(0.25)
    await listener.stop()
    await listener.stop()  # idempotent

    assert delivered == [("5001", "You shall pass!")]


# ---------------------------------------------------------------------------
# DiscordGatewayClient & Status endpoint tests
# ---------------------------------------------------------------------------


class _FakeWebSocket:
    def __init__(self, incoming: list[dict]) -> None:
        self._incoming = [json.dumps(item) for item in incoming]
        self.sent: list[dict] = []
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._incoming:
            raise StopAsyncIteration
        return self._incoming.pop(0)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_gateway_client_handshake_and_message_dispatch(services):
    gateway = DiscordGatewayClient(services)
    gateway._running = True

    ws = _FakeWebSocket(
        [
            {"op": 10, "d": {"heartbeat_interval": 60000}},
            {
                "op": 0,
                "s": 1,
                "t": "READY",
                "d": {
                    "session_id": "sess-1",
                    "resume_gateway_url": "wss://gateway.discord.gg",
                    "user": {"id": "9999", "username": "openbot"},
                },
            },
            {
                "op": 0,
                "s": 2,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "dc-100",
                    "channel_id": "5555",
                    "guild_id": "7777",
                    "type": 0,
                    "content": "<@9999> Speak friend and enter",
                    "author": {"id": "1001", "username": "gandalf", "global_name": "Gandalf"},
                    "mentions": [{"id": "9999"}],
                },
            },
            # Self-message must be ignored once READY set _bot_user_id
            {
                "op": 0,
                "s": 3,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "dc-101",
                    "channel_id": "5555",
                    "guild_id": "7777",
                    "type": 0,
                    "content": "<@9999> echo",
                    "author": {"id": "9999", "username": "openbot"},
                    "mentions": [{"id": "9999"}],
                },
            },
        ]
    )

    await gateway._consume_socket(ws, "fake-token")
    await gateway.stop()

    # Sent IDENTIFY on HELLO
    assert len(ws.sent) == 1
    assert ws.sent[0]["op"] == 2
    assert ws.sent[0]["d"]["token"] == "fake-token"
    assert gateway._bot_user_id == "9999"

    async with services.session_factory() as session:
        thread = (
            await session.execute(select(Thread).where(Thread.external_ref == "discord:5555"))
        ).scalar_one_or_none()
        assert thread is not None
        msgs = (
            await session.execute(select(Message).where(Message.thread_id == thread.id))
        ).scalars().all()
        assert len(msgs) == 1
        assert msgs[0].content == "Speak friend and enter"


@pytest.mark.asyncio
async def test_discord_status_endpoint(client, services):
    resp = await client.get("/api/v1/channels/discord/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["require_mention"] is True
    assert body["allowed_channel_ids"] == []
    assert body["gateway_running"] is False
    assert body["gateway_connected"] is False
    assert body["delivery_running"] is False
