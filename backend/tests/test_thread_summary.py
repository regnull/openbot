from __future__ import annotations

import asyncio
from datetime import timedelta

from sqlalchemy import select

from openbot.db.models import Actor, Message, Run, Thread, ThreadParticipant
from openbot.runtime.persistence import open_langgraph_backends
from openbot.runtime.renaming import finish_renames
from openbot.runtime.thread_summary import SummaryUpdate
from tests.fakes import ScriptedChatModel, ai
from tests.test_runner import make


async def seed(settings):
    settings.history_max_messages = 4
    services, bot, thread, run = await make(settings, {"eng": [ai("first reply"), ai("second reply")]})
    async with services.session_factory() as session:
        current = await session.get(Thread, thread.id)
        current.auto_renamed = True
        first = (await session.execute(select(Message))).scalar_one()
        # More than the runner fetches on one turn, including a tie at a possible summary boundary.
        messages = [
            Message(id=f"m{i}", thread_id=thread.id, sender_kind="human", sender_name="user",
                    content=f"task {i}", created_at=first.created_at - timedelta(seconds=10))
            for i in range(9)
        ]
        session.add_all(messages)
        await session.commit()
    return services, bot, thread, run, messages


async def history(services, bot, thread, run=None):
    run = run or Run(thread_id=thread.id, actor_id=bot.id)
    _, inputs, _ = await services.runner._prepare(bot, thread, run)
    return "\n".join(m.text for m in inputs["messages"])


async def test_summary_survives_reopening_store_and_merges_only_new_messages(settings):
    services, bot, thread, run, _ = await seed(settings)
    responses = iter([ai("first checkpoint"), ai("merged checkpoint")])
    services.small_model_factory = lambda actor: ScriptedChatModel(messages=responses)
    ScriptedChatModel.seen.clear()
    async with open_langgraph_backends(settings, None) as (_, store):
        services.store = store
        await services.runner.execute(run.id)
        await finish_renames(services)
        prompt = ScriptedChatModel.seen[-1][0].text
        assert "task 0" in prompt and "task 7" in prompt and "task 8" not in prompt

    async with open_langgraph_backends(settings, None) as (_, store):
        services.store = store
        view = await history(services, bot, thread)
        assert view.index("first checkpoint") < view.index("task 8") < view.index("first reply")
        assert "task 7" not in view

        async with services.session_factory() as session:
            again = Run(thread_id=thread.id, actor_id=bot.id)
            session.add(again)
            session.add(Message(thread_id=thread.id, sender_kind="human", sender_name="user",
                                content="keep going"))
            await session.commit()
        await services.runner.execute(again.id)
        await finish_renames(services)
        update = ScriptedChatModel.seen[-1][0].text
        assert "first checkpoint" in update and "task 8" in update and "task 7" not in update
        view = await history(services, bot, thread)
        assert "merged checkpoint" in view and "first checkpoint" not in view
        assert "task 8" not in view and "keep going" in view and "second reply" in view


async def test_delegate_does_not_inherit_a_leads_summary_or_other_bots_messages(settings):
    services, bot, thread, run, rows = await seed(settings)
    responses = iter([ai("lead context"), ai("delegated context")])
    services.small_model_factory = lambda actor: ScriptedChatModel(messages=responses)
    await services.runner.execute(run.id)
    await finish_renames(services)
    async with services.session_factory() as session:
        other = (await session.execute(select(Actor).where(Actor.handle == "rev"))).scalar_one()
        session.add(ThreadParticipant(thread_id=thread.id, actor_id=other.id))
        (await session.get(Message, rows[1].id)).mentions = [bot.id]
        await session.commit()
    assert "lead context" not in await history(services, bot, thread)
    assert "lead context" not in await history(services, other, thread)
    SummaryUpdate(thread.id, True, (rows[6].created_at, rows[6].id)).schedule(services, bot)
    await finish_renames(services)
    prompt = ScriptedChatModel.seen[-1][0].text
    assert "task 1" in prompt and "task 2" not in prompt and "lead context" not in prompt
    assert "delegated context" in await history(services, bot, thread)
    assert "delegated context" not in await history(services, other, thread)


async def test_summary_skips_overlap_then_catches_up_and_survives_a_failed_merge(settings):
    services, bot, thread, run, rows = await seed(settings)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Model:
        async def ainvoke(self, messages):
            calls.append(messages[0].text)
            started.set()
            await release.wait()
            if len(calls) == 3:
                raise RuntimeError("unavailable")
            return ai(f"checkpoint {len(calls)}")

    services.small_model_factory = lambda actor: Model()

    def schedule(row, after=None):
        SummaryUpdate(thread.id, False, (row.created_at, row.id), after).schedule(services, bot)

    schedule(rows[2])
    await asyncio.wait_for(started.wait(), timeout=5)
    schedule(rows[7])
    release.set()
    await finish_renames(services)
    assert len(calls) == 1

    schedule(rows[7])  # Planned before the first write, but scheduled only after it finished.
    await finish_renames(services)
    assert len(calls) == 1

    await services.runner.execute(run.id)
    await finish_renames(services)
    assert len(calls) == 2
    assert "checkpoint 1" in calls[1] and "task 3" in calls[1] and "task 7" in calls[1]
    assert "task 2" not in calls[1]

    schedule(rows[1])  # A late, older run must not rewind the cursor.
    await finish_renames(services)
    assert len(calls) == 2
    schedule(rows[8], after=(rows[7].created_at, rows[7].id))
    await finish_renames(services)
    assert len(calls) == 3
    view = await history(services, bot, thread)
    assert "checkpoint 2" in view and "task 8" in view


async def test_summary_shares_the_history_budget_without_displacing_a_trigger(settings):
    services, bot, thread, run, rows = await seed(settings)
    services.small_model_factory = lambda actor: ScriptedChatModel(messages=iter([ai("saved context")]))
    SummaryUpdate(thread.id, False, (rows[2].created_at, rows[2].id)).schedule(services, bot)
    await finish_renames(services)

    settings.history_token_budget = 40
    view = await history(services, bot, thread)
    assert "saved context" in view and "please build it" in view and "task 6" not in view
    settings.history_token_budget = 10
    view = await history(services, bot, thread)
    assert "saved context" not in view and "please build it" in view

    async with services.session_factory() as session:
        session.add(Message(thread_id=thread.id, sender_kind="human", sender_name="user", content="later"))
        await session.commit()
    settings.history_token_budget = 35
    view = await history(services, bot, thread, run)
    assert "(new): please build it" in view and "later" in view and "saved context" not in view
