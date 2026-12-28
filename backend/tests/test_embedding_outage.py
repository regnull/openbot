"""An embedding provider that is down must not stop messages, replies or scheduled messages."""
import asyncio
from datetime import timedelta

import pytest
from langgraph.store.memory import InMemoryStore

from openbot.db.models import ScheduledMessage, utcnow
from openbot.runtime.delivery import human_actor
from openbot.runtime.memory import bot_namespace, relevant_memories
from openbot.runtime.scheduler import Scheduler
from tests.fakes import ai


def down(texts):
    raise RuntimeError("embedding provider down")


@pytest.fixture
def scripts():
    return {"eng": [ai("Done.")]}


@pytest.fixture
async def thread(client, services):
    services.store = InMemoryStore(index={"dims": 4, "embed": down, "fields": ["content"]})
    await client.post("/api/v1/bots", json={"handle": "eng", "name": "Engineer", "provider": "openai", "model": "gpt-5.5"})
    return (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()


async def outcome(client, services, thread):
    await services.actors.wait_idle()
    messages = (await client.get(f"/api/v1/threads/{thread['id']}")).json()["messages"]
    runs = (await client.get(f"/api/v1/runs?thread_id={thread['id']}")).json()
    return [m["content"] for m in messages], [r["status"] for r in runs]


async def test_a_message_is_answered(client, services, thread):
    r = await client.post(f"/api/v1/threads/{thread['id']}/messages", json={"content": "go"})
    assert r.status_code == 201
    assert await outcome(client, services, thread) == (["go", "Done."], ["completed"])


async def test_a_hanging_provider_does_not_delay_the_bot(client, services, thread, monkeypatch):
    release = asyncio.Event()
    async def hang(*args, **kwargs):
        await release.wait()
    monkeypatch.setattr(InMemoryStore, "aput", hang)
    post = asyncio.create_task(client.post(f"/api/v1/threads/{thread['id']}/messages", json={"content": "go"}))
    try:
        async with asyncio.timeout(5):
            while "Done." not in (await client.get(f"/api/v1/threads/{thread['id']}")).text:
                await asyncio.sleep(0.02)
        assert not post.done()
    finally:
        release.set()
    assert (await post).status_code == 201


async def test_a_scheduled_message_wakes_the_bot(client, services, thread):
    async with services.session_factory() as s:
        job = ScheduledMessage(thread_id=thread["id"], sender_actor_id=(await human_actor(s)).id, to_handles=["eng"],
                               content="check CI", due_at=utcnow() - timedelta(seconds=1))
        s.add(job)
        await s.commit()
    scheduler = Scheduler(services)
    await scheduler.run_due()
    await scheduler.run_due()       # if the first sweep fails, the retry must not mark it delivered with the bot asleep
    async with services.session_factory() as s:
        assert (await s.get(ScheduledMessage, job.id)).status == "delivered"
    assert await outcome(client, services, thread) == (["check CI", "Done."], ["completed"])


async def test_memories_are_still_used_unranked(services, thread):
    await services.store.aput(bot_namespace("b1"), "m1", {"content": "wait for CI"}, index=False)
    assert await relevant_memories(services.store, "b1", "how do I merge?") == ["wait for CI"]
