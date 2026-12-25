import asyncio

import pytest

from openbot.db.models import InboxItem
from tests.fakes import ai, call

BOT = {"handle": "eng", "name": "Engineer", "provider": "openai", "model": "gpt-5.5"}


@pytest.fixture
def scripts():
    return {"eng": [ai(tool_calls=[call("ask_human", question="Merge?")]), ai("Merged.")]}


async def test_run_lifecycle_via_api(client, services):
    await client.post("/api/v1/bots", json=BOT)
    t = (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()
    await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "go"})
    await services.actors.wait_idle()
    run = (await client.get(f"/api/v1/runs?thread_id={t['id']}")).json()[0]
    assert run["status"] == "waiting_human" and run["interrupt"]["question"] == "Merge?"
    d = (await client.get(f"/api/v1/runs/{run['id']}")).json()
    assert [e["type"] for e in d["events"]] == ["tool_call", "interrupt"]
    inbox = (await client.get("/api/v1/inbox")).json()
    assert [i["kind"] for i in inbox] == ["question"]
    assert (await client.post(f"/api/v1/runs/{run['id']}/resume", json={"decisions": ["approve"]})).status_code == 422
    r = await client.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "yes"})
    assert r.status_code == 200
    await services.actors.wait_idle()
    assert (await client.get(f"/api/v1/runs/{run['id']}")).json()["status"] == "completed"
    assert [i["kind"] for i in (await client.get("/api/v1/inbox")).json()] == ["message"]   # question acked, reply unread
    assert (await client.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "x"})).status_code == 409
    assert (await client.post(f"/api/v1/runs/{run['id']}/cancel")).status_code == 409


class TestAnswerOnce:
    @pytest.fixture
    def scripts(self):
        return {"eng": [ai(tool_calls=[call("ask_human", question="Merge?")]),
                        ai(tool_calls=[call("ask_human", question="Delete the branch too?")]), ai("Done.")]}

    async def ask(self, client, services):
        await client.post("/api/v1/bots", json=BOT)
        t = (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()
        await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "go"})
        await services.actors.wait_idle()
        return (await client.get(f"/api/v1/runs?thread_id={t['id']}")).json()[0]

    async def test_a_second_answer_is_refused_and_never_reaches_the_next_question(self, client, services, monkeypatch):
        run = await self.ask(client, services)
        url = f"/api/v1/runs/{run['id']}"
        # The bot is busy elsewhere: the answer waits in its queue.
        notify = services.actors.notify
        async def busy(*args, **kwargs): return None
        monkeypatch.setattr(services.actors, "notify", busy)
        replies = await asyncio.gather(*(client.post(f"{url}/resume", json={"answer": "yes"}) for _ in range(3)))
        assert sorted(r.status_code for r in replies) == [200, 409, 409]
        accepted = next(r for r in replies if r.status_code == 200).json()
        assert accepted["status"] == "waiting_human" and accepted["interrupt"]["answered"] is True
        assert (await client.get(url)).json()["interrupt"]["answered"] is True      # survives a reload

        monkeypatch.setattr(services.actors, "notify", notify)
        await notify(run["actor_id"], thread_id=run["thread_id"])
        await services.actors.wait_idle()
        again = (await client.get(url)).json()
        assert again["status"] == "waiting_human"
        assert again["interrupt"]["question"] == "Delete the branch too?" and not again["interrupt"].get("answered")
        assert (await client.post(f"{url}/resume", json={"answer": "yes"})).status_code == 200

    async def test_repeats_queued_before_they_were_refused_are_dropped(self, client, services):
        run = await self.ask(client, services)
        async with services.session_factory() as s:
            s.add_all([InboxItem(actor_id=run["actor_id"], thread_id=run["thread_id"], kind="resume", run_id=run["id"],
                                 payload={"resume": "approved", "from": "you"}) for _ in range(3)])
            await s.commit()
        await services.actors.notify(run["actor_id"], thread_id=run["thread_id"])
        await services.actors.wait_idle()
        now = (await client.get(f"/api/v1/runs/{run['id']}")).json()
        assert now["status"] == "waiting_human" and now["interrupt"]["question"] == "Delete the branch too?"
