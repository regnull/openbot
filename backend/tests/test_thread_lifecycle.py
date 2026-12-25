"""Thread lifecycle: a thread is finished only when its lead says so.

A bot's reply that mentions nobody normally ends the exchange, but that would leave a non-lead bot's
reply as the last word in a thread nobody owns any more -- so delivery falls back to the thread's lead
(the default bot) and the conversation continues. The one exception is a thread that still owns
scheduled work: that reminder will post into the thread by itself, so it owns keeping the thread alive
and the fallback must stand down instead of racing it with a second run.

These tests drive `post_message` directly with the actor system stopped, so they assert on delivery
bookkeeping alone: who was woken (InboxItem rows), what the activity log recorded, and that explicit
hand-offs and held hand-offs are untouched by the suppression.
"""
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from openbot.db.models import (
    ActivityLog,
    Actor,
    InboxItem,
    Message,
    ScheduledMessage,
    Thread,
    utcnow,
)
from openbot.runtime.delivery import (
    create_thread,
    has_active_scheduled_work,
    human_actor,
    post_message,
)
from tests.factories import bot_actor


@pytest_asyncio.fixture(autouse=True)
async def _no_actor_runs(services):
    """Keep the workers from picking anything up: these tests are about what delivery decides."""
    await services.actors.stop()


async def seed(services, *actors):
    async with services.session_factory() as s:
        s.add_all(actors)
        await s.commit()
        return actors


async def items(services, actor_id):
    async with services.session_factory() as s:
        return (await s.execute(select(InboxItem).where(InboxItem.actor_id == actor_id)
                                .order_by(InboxItem.created_at))).scalars().all()


async def messages(services, thread_id):
    async with services.session_factory() as s:
        return (await s.execute(select(Message).where(Message.thread_id == thread_id)
                                .order_by(Message.created_at, Message.id))).scalars().all()


async def activity(services, event):
    async with services.session_factory() as s:
        return (await s.execute(select(ActivityLog).where(ActivityLog.event == event)
                                .order_by(ActivityLog.id))).scalars().all()


async def _no_auto_rename(session, thread_id):
    """A thread that reaches three messages is auto-renamed from the default bot's model, which would
    silently steal one entry from that bot's scripted replies (see tests/test_e2e_scenarios.py)."""
    await session.execute(update(Thread).where(Thread.id == thread_id).values(auto_renamed=True))
    await session.commit()


async def schedule(services, thread_id, sender, *, status="pending", to=()):
    """One scheduled message for the thread, whatever state the test needs it in."""
    async with services.session_factory() as s:
        job = ScheduledMessage(thread_id=thread_id, sender_actor_id=sender.id, to_handles=list(to),
                               content="status check", due_at=utcnow(), status=status)
        s.add(job)
        await s.commit()
        return job.id


async def _setup(services, *, default_bot_handle=None, handles=("eng", "chief_of_staff"), extra=()):
    """cos is the thread's lead (its default bot); eng is an ordinary worker in it."""
    cos, eng = await seed(services, bot_actor("chief_of_staff", name="Chief of Staff"), bot_actor("eng", name="Engineer"))
    if extra:
        await seed(services, *(bot_actor(h) for h in extra))
    async with services.session_factory() as s:
        you = await human_actor(s)
        t = await create_thread(services, s, title="t", handles=list(handles), created_by=you,
                                default_bot_handle=default_bot_handle)
    return you, t, cos, eng


# --- the lead's own completion is valid and wakes nobody ---------------------------------------------

async def test_lead_completing_without_a_handoff_does_not_reinvoke_it(services):
    """The lead ending the conversation is the thread being finished. Nothing else may run."""
    _you, t, cos, eng = await _setup(services)
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=cos, content="All done, closing this out.", hop=1)
    assert res.addressed == [] and res.held == []
    assert await items(services, cos.id) == []          # not re-invoked
    assert await items(services, eng.id) == []
    assert await activity(services, "message.fallback_deferred") == []


# --- a non-lead bot going quiet re-invokes the lead ---------------------------------------------------

async def test_non_lead_bot_going_quiet_reinvokes_the_lead(services):
    """The thread-liveness rule: the conversation continues instead of ending on a worker's reply."""
    _you, t, cos, eng = await _setup(services)
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Handled; nothing more from me.", hop=1)
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]
    woken = await items(services, cos.id)
    assert len(woken) == 1 and woken[0].status == "queued" and woken[0].message_id == res.message.id
    assert await items(services, eng.id) == []


async def test_fallback_is_not_double_woken_by_a_second_quiet_reply(services):
    """Two silent replies from the same worker coalesce into one queued wake-up for the lead, not two
    runs: the actor system groups a bot's queued mail for one thread into a single run."""
    _you, t, cos, eng = await _setup(services)
    async with services.session_factory() as s:
        await post_message(services, s, thread_id=t.id, sender=eng, content="First quiet reply.", hop=1)
        await post_message(services, s, thread_id=t.id, sender=eng, content="Second quiet reply.", hop=2)
    assert len(await items(services, cos.id)) == 2       # two items, one FIFO -> one run at pick time


# --- active scheduled work stands the fallback down ---------------------------------------------------

async def test_pending_scheduled_work_suppresses_the_fallback(services):
    """A reminder that has not fired yet will wake someone itself, so the fallback stands down."""
    you, t, cos, eng = await _setup(services)
    await schedule(services, t.id, you, status="pending", to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Waiting on the reminder.", hop=1)
    assert res.addressed == [] and res.unaddressed is False
    assert await items(services, cos.id) == []
    [row] = await activity(services, "message.fallback_deferred")
    assert row.thread_id == t.id and row.actor_id == eng.id and row.message_id == res.message.id
    assert row.detail["lead"] == "chief_of_staff" and row.detail["deferred_to"] == "scheduled_work"


async def test_processing_scheduled_work_suppresses_the_fallback(services):
    """`processing` is a reminder being delivered right now -- still live, and requeued on restart."""
    you, t, cos, eng = await _setup(services)
    await schedule(services, t.id, you, status="processing", to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Waiting on the reminder.", hop=1)
    assert res.addressed == []
    assert await items(services, cos.id) == []


@pytest.mark.parametrize("terminal", ["delivered", "cancelled", "failed"])
async def test_terminal_scheduled_work_does_not_suppress_the_fallback(services, terminal):
    """A finished reminder will never fire again, so the thread is on its own and the lead is woken."""
    you, t, cos, eng = await _setup(services)
    await schedule(services, t.id, you, status=terminal, to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Done, nothing pending.", hop=1)
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]
    assert len(await items(services, cos.id)) == 1
    assert await activity(services, "message.fallback_deferred") == []


async def test_scheduled_work_in_another_thread_does_not_suppress(services):
    """The check is per thread: a reminder elsewhere says nothing about this thread's liveness."""
    you, t, _cos, eng = await _setup(services)
    async with services.session_factory() as s:
        other = await create_thread(services, s, title="other", handles=["eng", "chief_of_staff"], created_by=you)
    await schedule(services, other.id, you, status="pending", to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Nothing pending here.", hop=1)
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]


async def test_human_message_keeps_its_fallback_despite_scheduled_work(services):
    """A scheduled continuation never speaks for the person asking, so a human's message must still
    reach the lead even while the thread owns a reminder."""
    you, t, _cos, _eng = await _setup(services)
    await schedule(services, t.id, you, status="pending", to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=you, content="Any progress?")
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]
    assert await activity(services, "message.fallback_deferred") == []


async def test_cron_delivered_message_keeps_its_fallback_despite_scheduled_work(services):
    """@cron delivering a reminder is a non-bot sender too: it keeps the default-bot fallback, so the
    reminder itself still wakes the lead it was addressed to nobody else for."""
    you, t, _cos, _eng = await _setup(services)
    async with services.session_factory() as s:
        cron = (await s.execute(select(Actor).where(Actor.handle == "cron"))).scalar_one()
    await schedule(services, t.id, you, status="pending", to=["eng"])   # the still-live one
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=cron, content="Reminder: any progress?")
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]


# --- explicit and held hand-offs are untouched --------------------------------------------------------

async def test_explicit_handoff_still_works_with_scheduled_work(services):
    """Suppression touches only the implicit route: a worker in a thread with a pending reminder can
    still hand work on, or the reminder would wedge the whole pipeline."""
    you, t, cos, eng = await _setup(services, handles=("eng", "qa", "chief_of_staff"), extra=("qa",))
    async with services.session_factory() as s:
        qa = (await s.execute(select(Actor).where(Actor.handle == "qa"))).scalar_one()
    await schedule(services, t.id, you, status="pending", to=["eng"])
    async with services.session_factory() as s:
        await post_message(services, s, thread_id=t.id, sender=you, content="@qa are you around?")   # settle qa's queue
        for it in (await s.execute(select(InboxItem).where(InboxItem.actor_id == qa.id))).scalars():
            it.status = "done"
        await s.commit()
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="Built it. @qa please test.", hop=1)
    assert [a.handle for a in res.addressed] == ["qa"] and res.held == []
    qa_items = await items(services, qa.id)
    assert [(i.status, i.message_id) for i in qa_items] == [
        ("done", qa_items[0].message_id), ("queued", res.items[0].message_id)]   # settled one, then the hand-off
    assert await items(services, cos.id) == []           # and the lead was not pulled in
    assert await activity(services, "message.fallback_deferred") == []


async def test_no_deferral_activity_when_nobody_would_have_been_woken(services):
    """A bot replying in a thread whose default bot is the sender itself was never going to wake
    anyone, so the suppression must not claim to have deferred a fallback."""
    you, t, cos, eng = await _setup(services, default_bot_handle="eng")
    await schedule(services, t.id, you, status="pending", to=["eng"])
    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=eng, content="All done here.", hop=1)
    assert res.addressed == []
    assert await activity(services, "message.fallback_deferred") == []
    assert await items(services, cos.id) == []


# --- the predicate itself ----------------------------------------------------------------------------

async def test_has_active_scheduled_work_predicate(services):
    """The liveness check delivery uses, stated directly: only a row that can still fire counts."""
    you, t, _cos, _eng = await _setup(services)
    async with services.session_factory() as s:
        assert await has_active_scheduled_work(s, t.id) is False
    await schedule(services, t.id, you, status="pending")
    async with services.session_factory() as s:
        assert await has_active_scheduled_work(s, t.id) is True
    await schedule(services, t.id, you, status="delivered")
    async with services.session_factory() as s:
        assert await has_active_scheduled_work(s, t.id) is True     # the pending one still counts
        for job in (await s.execute(select(ScheduledMessage))).scalars():
            job.status = "delivered"
        await s.commit()
    async with services.session_factory() as s:
        assert await has_active_scheduled_work(s, t.id) is False


# --- the whole thing through the actor system ---------------------------------------------------------

async def test_thread_lifecycle_end_to_end_through_the_actor_system(services, scripts):
    """Full slice: the lead delegates, the worker goes quiet, and the lead is re-invoked so the
    conversation continues to its own finish. Two runs, both completed, thread fully drained."""
    from tests.fakes import ai

    await services.actors.stop()
    _cos, _eng = await seed(services, bot_actor("chief_of_staff", name="Chief of Staff"), bot_actor("eng", name="Engineer"))
    scripts["chief_of_staff"] = [ai("Task for you, @eng: build it."), ai("Thanks, we are done here.")]
    scripts["eng"] = [ai("Built it; nothing else needed from me.")]
    async with services.session_factory() as s:
        you = await human_actor(s)
        t = await create_thread(services, s, title="t", handles=["eng"], created_by=you)   # default bot: chief_of_staff
        await _no_auto_rename(s, t.id)
    await services.actors.start()

    async with services.session_factory() as s:
        res = await post_message(services, s, thread_id=t.id, sender=you, content="Please get this built.")
    assert [a.handle for a in res.addressed] == ["chief_of_staff"]
    await services.actors.wait_idle(timeout=10)

    async with services.session_factory() as s:
        rows = (await s.execute(select(Message).where(Message.thread_id == t.id)
                                .order_by(Message.created_at, Message.id))).scalars().all()
    assert [(m.sender_name, m.content) for m in rows] == [
        ("You", "Please get this built."),
        ("Chief of Staff", "Task for you, @eng: build it."),
        ("Engineer", "Built it; nothing else needed from me."),
        ("Chief of Staff", "Thanks, we are done here."),      # the fallback re-invoked the lead
    ]
    assert await activity(services, "message.fallback_deferred") == []


async def test_end_to_end_fallback_stands_down_for_a_pending_reminder(services, scripts):
    """The same slice with a live reminder: the worker's silent reply wakes nobody, and the reminder
    is what carries the thread on."""
    from tests.fakes import ai

    await services.actors.stop()
    _cos, eng = await seed(services, bot_actor("chief_of_staff", name="Chief of Staff"), bot_actor("eng", name="Engineer"))
    scripts["chief_of_staff"] = [ai("Task for you, @eng: build it.")]
    scripts["eng"] = [ai("Built it; I will report once CI is green.")]
    async with services.session_factory() as s:
        you = await human_actor(s)
        t = await create_thread(services, s, title="t", handles=["eng"], created_by=you)
        await _no_auto_rename(s, t.id)
    # A reminder the human scheduled, still pending, addressed to the worker.
    await schedule(services, t.id, you, status="pending", to=["eng"])
    await services.actors.start()

    async with services.session_factory() as s:
        await post_message(services, s, thread_id=t.id, sender=you, content="Please get this built.")
    await services.actors.wait_idle(timeout=10)

    async with services.session_factory() as s:
        rows = (await s.execute(select(Message).where(Message.thread_id == t.id)
                                .order_by(Message.created_at, Message.id))).scalars().all()
    assert [m.content for m in rows] == [
        "Please get this built.",
        "Task for you, @eng: build it.",
        "Built it; I will report once CI is green.",     # no fourth message: the lead was not re-invoked
    ]
    [row] = await activity(services, "message.fallback_deferred")
    assert row.actor_id == eng.id and row.detail["deferred_to"] == "scheduled_work"


async def test_thread_quiescence_after_a_lead_completion(services):
    """The thread window's own signals must agree: once the lead finishes, nothing is active or waiting."""
    _you, t, cos, eng = await _setup(services)
    async with services.session_factory() as s:
        eng_res = await post_message(services, s, thread_id=t.id, sender=eng, content="Nothing more from me.", hop=1)
        await post_message(services, s, thread_id=t.id, sender=cos, content="All done.", hop=2)
    async with services.session_factory() as s:
        thread = await s.get(Thread, t.id)
        bot_queued = (await s.execute(select(InboxItem).join(Actor, Actor.id == InboxItem.actor_id).where(
            InboxItem.thread_id == t.id, InboxItem.status == "queued", Actor.kind == "bot"))).scalars().all()
    assert thread.deleted_at is None
    # eng's reply woke the lead; the lead's own reply then woke nobody, so the lead's item is the only
    # one queued for a bot. (The human's inbox collects every message: unread mail, not a wake-up.)
    assert [(i.actor_id, i.message_id) for i in bot_queued] == [(cos.id, eng_res.message.id)]
