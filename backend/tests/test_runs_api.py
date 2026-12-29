import asyncio

import pytest
from langgraph.types import Command

from openbot.db.models import InboxItem
from openbot.runtime.actors import BotActor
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


class TestTwoQuestionsInOneTurn:
    @pytest.fixture
    def scripts(self):
        return {"eng": [ai(tool_calls=[call("ask_human", "a", question="Which branch?"),
                                       call("ask_human", "b", question="Which label?")]), ai("Done.")]}

    async def test_they_are_asked_one_after_the_other(self, client, services):
        await client.post("/api/v1/bots", json=BOT)
        t = (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()
        await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "go"})
        await services.actors.wait_idle()
        url = f"/api/v1/runs/{(await client.get('/api/v1/runs')).json()[0]['id']}"
        answers = {"Which branch?": "main", "Which label?": "bug"}
        while answers:      # either can come first
            run = (await client.get(url)).json()
            assert run["status"] == "waiting_human", run["error"]
            answer = answers.pop(run["interrupt"]["question"])
            assert (await client.post(f"{url}/resume", json={"answer": answer})).status_code == 200
            await services.actors.wait_idle()
        run = (await client.get(url)).json()
        assert run["status"] == "completed"
        assert [e["type"] for e in run["events"] if e["type"] in ("interrupt", "resumed")] == ["interrupt", "resumed"] * 2
        results = {e["payload"]["tool_call_id"]: e["payload"]["content"] for e in run["events"] if e["type"] == "tool_result"}
        assert results == {"a": "Human answered: main", "b": "Human answered: bug"}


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


class TestApprovalsAreForOneAction:
    """Two approvals in a row: the first one's answer must never let the second action through."""
    @pytest.fixture
    def scripts(self):
        return {"eng": [ai(tool_calls=[call("write_file", cid=f, path=f, content="x")]) for f in ("first", "second")] + [ai("Done.")]}

    async def ask(self, client, services):
        services.settings.workspace_root.mkdir(parents=True, exist_ok=True)
        await client.post("/api/v1/bots", json={**BOT, "tool_names": ["write_file"], "approval_tools": ["write_file"]})
        t = (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()
        await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "go"})
        await services.actors.wait_idle()
        run = (await client.get(f"/api/v1/runs?thread_id={t['id']}")).json()[0]
        assert run["interrupt"]["actions"][0]["args"]["path"] == "first"
        return run

    async def assert_second_still_waits(self, client, services, run):
        await services.actors.wait_idle()
        now = (await client.get(f"/api/v1/runs/{run['id']}")).json()
        assert (services.settings.workspace_root / "first").exists()
        assert not (services.settings.workspace_root / "second").exists()
        assert now["status"] == "waiting_human" and now["interrupt"]["actions"][0]["args"]["path"] == "second"
        return now

    async def test_an_answer_from_an_outdated_card_is_refused(self, client, services):
        run = await self.ask(client, services)
        url = f"/api/v1/runs/{run['id']}/resume"
        first = {"decisions": ["approve"], "interrupt_id": run["interrupt"]["id"]}
        assert (await client.post(url, json=first)).status_code == 200
        await services.actors.wait_idle()
        assert (await client.post(url, json=first)).status_code == 409
        now = await self.assert_second_still_waits(client, services, run)
        assert (await client.post(url, json={**first, "interrupt_id": now["interrupt"]["id"]})).status_code == 200
        await services.actors.wait_idle()
        assert (services.settings.workspace_root / "second").exists()

    async def test_a_duplicate_request_delayed_past_the_next_question_is_refused(self, client, services, monkeypatch):
        run = await self.ask(client, services)
        url = f"/api/v1/runs/{run['id']}/resume"
        enqueue, held, release = services.actors.enqueue_resume, asyncio.Event(), asyncio.Event()
        async def hold_the_first(*args):
            if not held.is_set():
                held.set()
                await release.wait()
            return await enqueue(*args)
        monkeypatch.setattr(services.actors, "enqueue_resume", hold_the_first)
        delayed = asyncio.create_task(client.post(url, json={"decisions": ["approve"]}))
        await asyncio.wait_for(held.wait(), 5)
        assert (await client.post(url, json={"decisions": ["approve"]})).status_code == 200
        await services.actors.wait_idle()
        release.set()
        assert (await delayed).status_code == 409
        await self.assert_second_still_waits(client, services, run)

    async def test_a_restart_does_not_reuse_the_previous_answer(self, client, services):
        run = await self.ask(client, services)
        await services.actors.stop()
        await client.post(f"/api/v1/runs/{run['id']}/resume", json={"decisions": ["approve"]})
        # The process dies after the run stopped at the second approval, before its answer was settled.
        batch = await BotActor(services.actors, run["actor_id"])._pick()
        await services.runner.execute(run["id"], resume=Command(resume=batch.resume))
        await services.actors.start()
        await self.assert_second_still_waits(client, services, run)

    async def test_a_restart_still_delivers_an_answer_the_run_never_got(self, client, services):
        run = await self.ask(client, services)
        await services.actors.stop()
        await client.post(f"/api/v1/runs/{run['id']}/resume", json={"decisions": ["approve"]})
        await BotActor(services.actors, run["actor_id"])._pick()     # the process dies before the run continues
        await services.actors.start()
        await self.assert_second_still_waits(client, services, run)
