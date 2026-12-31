"""A bot that stops for a person in a Telegram, Slack or Discord chat: what is sent, and what a reply does."""
import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

from openbot.channels import discord, slack, telegram
from openbot.channels.conversation import STILL_WAITING, split_text
from openbot.channels.discord import DiscordMessage, parse_discord_message
from openbot.channels.slack import SlackEvent, parse_slack_event
from openbot.channels.telegram import TelegramUpdate, parse_telegram_update
from openbot.db.models import Thread
from tests.fakes import ai, call

BOT = {"handle": "chief_of_staff", "name": "Chief", "provider": "openai", "model": "gpt-5.5"}


@pytest.fixture
def scripts():
    return {"chief_of_staff": []}


@pytest.fixture(params=["telegram", "slack", "discord"])
async def chat(request, services, monkeypatch):
    """(say, sent): `say` sends a chat message and lets the bots finish; `sent` is what the chat received."""
    module, listener, process, make = {
        "telegram": (telegram, telegram.TelegramDeliveryListener, telegram.process_telegram_message,
                     lambda text: TelegramUpdate(1, 1, 7, 7, text, "Ann", None)),
        "slack": (slack, slack.SlackDeliveryListener, slack.process_slack_message,
                  lambda text: SlackEvent(None, "D7", "U7", text)),
        "discord": (discord, discord.DiscordDeliveryListener, discord.process_discord_message,
                    lambda text: DiscordMessage(None, "7", "7", text, "ann")),
    }[request.param]
    sent: list[str] = []

    async def deliver(_services, _chat, text):
        sent.append(text)
        return True

    async def say(text):
        async with services.session_factory() as session:
            reply = await process(services, session, make(text))
            await session.commit()
        await services.actors.wait_idle()
        await asyncio.sleep(0.05)       # the listener reads the bus in its own task
        return reply

    monkeypatch.setattr(module, f"deliver_to_{request.param}", deliver)
    running = listener(services)
    await running.start()
    await asyncio.sleep(0.05)
    yield say, sent
    await running.stop()


async def test_a_question_is_sent_and_the_next_message_answers_it(client, services, scripts, chat):
    say, sent = chat
    scripts["chief_of_staff"] = [ai(tool_calls=[call("ask_human", question="Which city?")]), ai("Booked.")]
    await client.post("/api/v1/bots", json=BOT)
    await say("book a hotel")
    assert sent == ["Which city?"]
    assert await say("Paris") is None
    assert sent == ["Which city?", "Booked."]
    [run] = (await client.get("/api/v1/runs")).json()
    assert run["status"] == "completed"
    events = (await client.get(f"/api/v1/runs/{run['id']}")).json()["events"]
    assert "Human answered: Paris" in str(events)


def parsed(app, text):
    if app == "telegram":
        return parse_telegram_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 7}, "from": {"id": 7}, "text": text}})
    if app == "slack":
        return parse_slack_event({"type": "message", "channel": "D7", "user": "U7", "text": text, "ts": "1"})
    return parse_discord_message({"id": "1", "channel_id": "7", "author": {"id": "7", "username": "ann"}, "content": text})


@pytest.mark.parametrize("app", ["telegram", "slack", "discord"])
@pytest.mark.parametrize("text, command", [
    ("/new", "new"),
    ("/New please", "new"),
    ("/new\nplease", "new"),
    ("/home/ann/project", None),        # an answer to "which folder?", not a command
    ("/", None),
    ("see /new", None),
])
def test_only_a_slash_and_one_word_is_a_command(app, text, command):
    message = parsed(app, text)
    assert (message.is_command, message.command) == (command is not None, command)


def test_a_telegram_command_can_name_the_bot():
    assert parsed("telegram", "/new@my_openbot").command == "new"      # what Telegram sends in a group


async def test_an_approval_is_announced_but_only_given_in_the_app(client, services, scripts, chat):
    say, sent = chat
    services.settings.workspace_root.mkdir(parents=True, exist_ok=True)
    scripts["chief_of_staff"] = [ai(tool_calls=[call("write_file", path="secret-plan", content="x")]), ai("Written."),
                                 ai("You're welcome."), ai("You're welcome.")]      # one of them may name the thread
    await client.post("/api/v1/bots", json={**BOT, "tool_names": ["write_file"], "approval_tools": ["write_file"]})
    await say("write it down")
    assert len(sent) == 1 and "approval to use write_file" in sent[0] and "secret-plan" not in sent[0]

    assert await say("yes, approve") == STILL_WAITING
    assert not (services.settings.workspace_root / "secret-plan").exists()

    [item] = (await client.get("/api/v1/inbox")).json()      # the operator can find it without opening the chat's thread
    assert item["kind"] == "question"
    r = await client.post(f"/api/v1/runs/{item['run_id']}/resume", json={"decisions": ["approve"]})
    assert r.status_code == 200
    await services.actors.wait_idle()
    await asyncio.sleep(0.05)
    assert (services.settings.workspace_root / "secret-plan").exists()
    assert sent[1:] == ["Written.", "You're welcome."]       # the message sent meanwhile is read afterwards
    assert (await client.get("/api/v1/inbox")).json() == []


async def test_the_older_of_two_open_questions_is_answered_first(client, services, scripts, chat):
    say, _ = chat
    ask = ai(tool_calls=[call("ask_human", question="Which city?")])
    scripts["chief_of_staff"], scripts["helper"] = [ask, ai("Booked.")], [ask, ai("Booked.")]
    await client.post("/api/v1/bots", json=BOT)
    await client.post("/api/v1/bots", json={**BOT, "handle": "helper", "name": "Helper"})
    await say("@chief_of_staff @helper book a hotel")
    older, newer = sorted((await client.get("/api/v1/runs")).json(), key=lambda run: run["created_at"])
    await say("Paris")
    status = {run["id"]: run["status"] for run in (await client.get("/api/v1/runs")).json()}
    assert (status[older["id"]], status[newer["id"]]) == ("completed", "waiting_human")


async def test_a_question_that_could_not_be_sent_can_still_be_answered(client, scripts, chat, monkeypatch):
    say, sent = chat

    async def fail(*_):
        raise RuntimeError("no network")

    scripts["chief_of_staff"] = [ai(tool_calls=[call("ask_human", question="Which city?")]), ai("Booked.")]
    await client.post("/api/v1/bots", json=BOT)
    with monkeypatch.context() as broken:
        for module, name in ((telegram, "telegram"), (slack, "slack"), (discord, "discord")):
            broken.setattr(module, f"deliver_to_{name}", fail)
        await say("book a hotel")
    await say("Paris")
    assert sent == ["Booked."]


async def test_a_failed_run_is_not_met_with_silence(client, scripts, chat):
    say, sent = chat
    scripts["chief_of_staff"] = [RuntimeError("secret detail")]
    await client.post("/api/v1/bots", json=BOT)
    await say("book a hotel")
    assert len(sent) == 1 and "secret detail" not in sent[0]


async def test_a_failed_run_is_announced_once_when_snapshots_are_on(client, services, scripts, chat, tmp_path):
    """With a state dir — what `./openbot --root` and the documented launchers set up — a failed run is
    published twice: once when it fails, and again when the background snapshot attaches the diff.
    The chat must still get one notice, not two."""
    say, sent = chat
    services.settings.root_directory = tmp_path / "root"    # snapshots on: the documented launcher's config
    services.settings.workspace_root.mkdir(parents=True, exist_ok=True)
    scripts["chief_of_staff"] = [RuntimeError("secret detail")]
    await client.post("/api/v1/bots", json=BOT)
    await say("book a hotel")
    await services.runner.wait_snapshots()      # the second publish is a background task
    await asyncio.sleep(0.05)                   # the listener reads it in its own task
    assert len(sent) == 1 and "secret detail" not in sent[0]


async def test_a_reply_is_not_lost_while_other_bots_stream(services, chat):
    """Streaming publishes an event per token. While one send was slow they filled the queue and pushed out replies."""
    say, sent = chat
    await say("hi")         # opens the chat's thread
    async with services.session_factory() as session:
        thread = (await session.execute(select(Thread))).scalar_one()
    await services.bus.publish("message.created", thread.id, {"sender_kind": "bot", "content": "done"})
    for _ in range(1000):
        await services.bus.publish("run.event", "other", {"type": "text_delta", "payload": {"delta": "x"}})
    await asyncio.sleep(0.2)
    assert sent == ["done"]


async def test_a_malformed_event_does_not_stop_later_messages(client, services, scripts, chat):
    say, sent = chat
    scripts["chief_of_staff"] = [ai("Hello.")]
    await client.post("/api/v1/bots", json=BOT)
    await services.bus.publish("run.updated", thread_id="t", data={
        "status": "waiting_human", "interrupt": {"kind": "approval", "actions": [{"name": None}]}})
    await say("hi")
    assert sent == ["Hello."]


@pytest.mark.parametrize("module, field, limit", [(telegram, "text", 4096), (discord, "content", 2000)])
async def test_a_long_reply_arrives_whole_in_several_messages(services, monkeypatch, module, field, limit):
    received: list[str] = []

    def chat_app(request):
        text = json.loads(request.content)[field]
        if len(text) > limit:
            return httpx.Response(400)
        received.append(text)
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(chat_app), **kw))
    services.settings.telegram_bot_token = services.settings.discord_bot_token = "token"
    deliver = telegram.deliver_to_telegram if module is telegram else discord.deliver_to_discord
    reply = "\n".join(f"line {n}: some words" for n in range(500))
    assert await deliver(services, "7", reply)
    assert len(received) > 1 and "\n".join(received) == reply


@pytest.mark.parametrize("text, parts", [
    ("short", ["short"]),
    ("12345", ["12345"]),
    ("12345\n678", ["12345", "678"]),           # the break right after a full message
    ("a b\nc d", ["a b", "c d"]),               # a line break before a space
    ("ab cd ef", ["ab cd", "ef"]),
    ("1234567", ["12345", "67"]),               # nowhere to break
    ("ab\n\n\n\n\n\n\n\ncd", ["ab\n\n\n", "cd"]),       # no blank message in between
])
def test_split_text(text, parts):
    assert split_text(text, 5) == parts


@pytest.mark.parametrize("name, field, limit", [
    ("telegram", "text", httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 0.01}})),
    ("discord", "content", httpx.Response(429, headers={"Retry-After": "0.01"}, json={"retry_after": 0.01})),
    ("slack", "text", httpx.Response(429, headers={"Retry-After": "0.01"}, json={"ok": False, "error": "ratelimited"})),
])
async def test_a_reply_refused_for_sending_too_fast_is_sent_again(services, monkeypatch, name, field, limit):
    received: list[str] = []
    calls = 0

    def chat_app(request):
        nonlocal calls
        calls += 1
        if calls == 2:
            return limit
        received.append(json.loads(request.content)[field])
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(chat_app), **kw))
    services.settings.telegram_bot_token = services.settings.discord_bot_token = services.settings.slack_bot_token = "token"
    deliver = getattr({"telegram": telegram, "discord": discord, "slack": slack}[name], f"deliver_to_{name}")
    for text in ("one", "two", "three"):
        assert await deliver(services, "7", text)
    assert received == ["one", "two", "three"]


@pytest.mark.parametrize("module, listener, field", [
    (telegram, "TelegramDeliveryListener", "text"),
    (discord, "DiscordDeliveryListener", "content"),
    (slack, "SlackDeliveryListener", "text"),
])
async def test_a_reply_that_waits_in_line_is_not_pushed_out_by_a_bot_that_is_writing(
    services, monkeypatch, module, listener, field
):
    received: list[str] = []
    refused, done = asyncio.Event(), asyncio.Event()

    def chat_app(request):
        if not refused.is_set():
            refused.set()
            return httpx.Response(429, headers={"Retry-After": "0.2"}, json={})
        received.append(json.loads(request.content)[field])
        if len(received) == 2:
            done.set()
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(chat_app), **kw))
    services.settings.telegram_bot_token = services.settings.discord_bot_token = services.settings.slack_bot_token = "token"
    name = module.__name__.rsplit(".", 1)[-1]
    async with services.session_factory() as session:
        session.add_all([Thread(id=chat, external_ref=f"{name}:{chat}") for chat in ("7", "8")])
        await session.commit()
    listening = getattr(module, listener)(services)
    await listening.start()
    try:
        await asyncio.sleep(0.01)       # until it has subscribed
        await services.bus.publish("message.created", "7", {"sender_kind": "bot", "content": "one"})
        await asyncio.wait_for(refused.wait(), 5)
        await services.bus.publish("message.created", "8", {"sender_kind": "bot", "content": "two"})
        for _ in range(1100):           # more than the bus keeps for a slow reader
            await services.bus.publish("run.event", "other", {"type": "text_delta", "payload": {"delta": "word"}})
        await asyncio.wait_for(done.wait(), 5)
    finally:
        await listening.stop()
    assert received == ["one", "two"]
