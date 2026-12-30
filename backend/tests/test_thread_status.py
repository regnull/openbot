"""The thread list's finish/running signals: `waiting` and `cron_active` on ThreadOut.

The thread UI shows one dot per thread: running (a live run here), waiting (a bot here has queued,
unpicked mail), cron active (a live scheduled message will post here), done. `active` already
existed; these tests pin the two new booleans that GET /threads now serves, and that a terminal
scheduled row never counts (the same liveness rule delivery uses).
"""
import pytest_asyncio
from sqlalchemy import select

from openbot.db.models import Actor, InboxItem, ScheduledMessage, utcnow
from openbot.runtime.delivery import human_actor


@pytest_asyncio.fixture(autouse=True)
async def _no_actor_runs(client, services):
    """Stop the workers so a delivered mention stays `queued`: that is exactly the "waiting" state.

    Depends on `client`, whose lifespan starts the actor system, so this stop lands after that start.
    """
    await services.actors.stop()


async def _thread_with_bot(client, handle="eng"):
    await client.post("/api/v1/bots", json={"handle": handle, "name": handle.title(), "provider": "openai", "model": "m"})
    return (await client.post("/api/v1/threads", json={"handles": [handle]})).json()


async def _listed(client, thread_id):
    return next(t for t in (await client.get("/api/v1/threads")).json() if t["id"] == thread_id)


async def _schedule(services, thread_id, status):
    async with services.session_factory() as s:
        sender = await human_actor(s)
        s.add(ScheduledMessage(thread_id=thread_id, sender_actor_id=sender.id, to_handles=["eng"],
                               content="later", due_at=utcnow(), status=status))
        await s.commit()


async def test_waiting_true_when_a_bot_has_queued_mail_here(client, services):
    """A mention delivered but not yet picked up (the bot is busy elsewhere) marks the thread waiting."""
    t = await _thread_with_bot(client)
    assert (await _listed(client, t["id"]))["waiting"] is False
    await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "@eng please"})
    listed = await _listed(client, t["id"])
    assert listed["waiting"] is True
    assert listed["active"] is False    # nothing runs here yet: the item is queued, not processing


async def test_waiting_false_for_a_botless_thread(client, services):
    """No bot participants, nothing queued: the thread is done."""
    await client.post("/api/v1/bots", json={"handle": "eng", "name": "Eng", "provider": "openai", "model": "m"})
    t = (await client.post("/api/v1/threads", json={"handles": []})).json()
    assert (await _listed(client, t["id"]))["waiting"] is False


async def test_cron_active_true_for_a_live_scheduled_message(client, services):
    """A pending scheduled row means the thread will be woken by itself: cron active."""
    t = await _thread_with_bot(client)
    assert (await _listed(client, t["id"]))["cron_active"] is False
    await _schedule(services, t["id"], "pending")
    assert (await _listed(client, t["id"]))["cron_active"] is True


async def test_cron_active_true_while_processing(client, services):
    """`processing` is requeued on restart, so it still counts as live (ACTIVE_SCHEDULED_STATUSES)."""
    t = await _thread_with_bot(client)
    await _schedule(services, t["id"], "processing")
    assert (await _listed(client, t["id"]))["cron_active"] is True


async def test_cron_active_false_for_terminal_statuses(client, services):
    """delivered / cancelled / failed never wake anyone again, so none of them is cron active."""
    for status in ("delivered", "cancelled", "failed"):
        t = await _thread_with_bot(client, handle=f"eng{status[:3]}")
        await _schedule(services, t["id"], status)
        assert (await _listed(client, t["id"]))["cron_active"] is False, status


async def test_cron_active_is_scoped_per_thread(client, services):
    """A live schedule in one thread must not light up another thread's dot."""
    a = await _thread_with_bot(client, handle="enga")
    b = await _thread_with_bot(client, handle="engb")
    await _schedule(services, a["id"], "pending")
    assert (await _listed(client, a["id"]))["cron_active"] is True
    assert (await _listed(client, b["id"]))["cron_active"] is False


async def test_waiting_is_scoped_per_thread(client, services):
    """Queued mail in one thread must not mark another thread waiting.

    The list endpoint computes `waiting` in bulk, so this pins that the result is intersected with
    each thread's own id rather than collapsed into one flag for the whole page.
    """
    a = await _thread_with_bot(client, handle="enga")
    b = await _thread_with_bot(client, handle="engb")
    await client.post(f"/api/v1/threads/{a['id']}/messages", json={"content": "@enga please"})
    assert (await _listed(client, a["id"]))["waiting"] is True
    assert (await _listed(client, b["id"]))["waiting"] is False


async def test_signals_are_independent(client, services):
    """A thread can be waiting and cron active at once; the dot's precedence is a UI concern, but the
    server must report both honestly rather than collapsing them."""
    t = await _thread_with_bot(client)
    await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "@eng please"})
    await _schedule(services, t["id"], "pending")
    listed = await _listed(client, t["id"])
    assert listed["waiting"] is True and listed["cron_active"] is True and listed["active"] is False


async def test_thread_detail_also_carries_the_new_signals(client, services):
    """GET /threads/{id} shares ThreadOut, so a freshly opened thread page sees the same flags.

    Both flags are asserted in the True direction: a `waiting` that is merely defaulted to False would
    satisfy a False-only assertion while the detail page silently disagreed with the list.
    """
    t = await _thread_with_bot(client)
    await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "@eng please"})
    await _schedule(services, t["id"], "pending")
    detail = (await client.get(f"/api/v1/threads/{t['id']}")).json()
    listed = await _listed(client, t["id"])
    assert detail["cron_active"] is True
    assert detail["waiting"] is True
    assert detail["waiting"] == listed["waiting"] and detail["cron_active"] == listed["cron_active"]


async def test_waiting_ignores_non_bot_mail(client, services):
    """The human's own queued mail is unread mail, not a busy-bot signal (the waiters rule)."""
    await client.post("/api/v1/bots", json={"handle": "eng", "name": "Eng", "provider": "openai", "model": "m"})
    t = (await client.post("/api/v1/threads", json={"handles": ["eng"]})).json()
    async with services.session_factory() as s:
        you = await human_actor(s)
        s.add(InboxItem(actor_id=you.id, thread_id=t["id"], kind="message", payload={}))
        await s.commit()
    assert (await _listed(client, t["id"]))["waiting"] is False


async def test_waiting_clears_when_the_run_starts(client, services):
    """Once a worker picks the items up they are `processing`, so the thread is no longer waiting."""
    t = await _thread_with_bot(client)
    await client.post(f"/api/v1/threads/{t['id']}/messages", json={"content": "@eng please"})
    assert (await _listed(client, t["id"]))["waiting"] is True
    async with services.session_factory() as s:
        eng = (await s.execute(select(Actor).where(Actor.handle == "eng"))).scalar_one()
        for it in (await s.execute(select(InboxItem).where(InboxItem.actor_id == eng.id))).scalars():
            it.status = "processing"
        await s.commit()
    assert (await _listed(client, t["id"]))["waiting"] is False
