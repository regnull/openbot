"""A bot that stops for a person in a Telegram, Slack or Discord chat: what is sent, and what a reply does."""
import asyncio

import pytest

from openbot.channels import discord, slack, telegram
from openbot.channels.conversation import STILL_WAITING
from openbot.channels.discord import DiscordMessage
from openbot.channels.slack import SlackEvent
from openbot.channels.telegram import TelegramUpdate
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
