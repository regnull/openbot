"""The thread list's finish/running signals: `waiting`, `cron_active` and `active` on ThreadOut.

The thread UI shows one dot per thread: running (a live run here), waiting (a bot here has queued,
unpicked mail), cron active (a live scheduled message will post here), done. `active` already
existed; these tests pin the two new booleans that GET /threads now serves, that a terminal
scheduled row never counts (the same liveness rule delivery uses), and that GET /threads/{id}
agrees with the list about a live run -- the thread page reads its state from that payload, so a
detail/list disagreement would show up as a wrong dot (and a mislabelled in-progress bot) on open.
"""
import pytest_asyncio
from sqlalchemy import select

from openbot.db.models import Actor, InboxItem, Run, ScheduledMessage, utcnow
from openbot.runtime.delivery import human_actor


@pytest_asyncio.fixture(autouse=True)
async def _no_actor_runs(client, services):
    """Stop the workers so a delivered mention stays `queued`: that is exactly the "waiting" state.

    Depends on `client`, whose lifespan starts the actor system, so this stop lands after that start.
    (It also means a Run row added by hand is left exactly as written.)
    """
    await services.actors.stop()


async def _thread_with_bot(client, handle="eng"):
    await client.post("/api/v1/bots", json={"handle": handle, "name": handle.title(), "provider": "openai", "model": "m"})
    return (await client.post("/api/v1/threads", json={"handles": [handle]})).json()


async def _listed(client, thread_id):
    return next(t for t in (await client.get("/api/v1/threads")).json() if t["id"] == thread_id)


async def _detail(client, thread_id):
    return (await client.get(f"/api/v1/threads/{thread_id}")).json()


async def _run(services, thread_id, status, handle="eng"):
    """Add a Run row in a given status, as the worker/runner would have left it."""
    async with services.session_factory() as s:
        bot = (await s.execute(select(Actor).where(Actor.handle == handle))).scalar_one()
        run = Run(actor_id=bot.id, thread_id=thread_id, status=status)
        s.add(run)
        await s.commit()
        return run.id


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


async def test_detail_and_list_agree_while_a_run_is_live(client, services):
    """Opening a thread mid-run must read the same live-run truth the list shows.

    The bug this pins: the thread page kept saying the bot was merely waiting for the whole window
    between opening the thread and the next run-progress event. Both endpoints derive `active` from
    the same Run predicate; this asserts they cannot drift (and that the flag is really driven by the
    run, so a hardcoded False would fail the True direction).
    """
    t = await _thread_with_bot(client)
    await _run(services, t["id"], "running")
    listed, detail = await _listed(client, t["id"]), await _detail(client, t["id"])
    assert detail["active"] is True and listed["active"] is True
    assert detail["active"] == listed["active"]
    # A live run that has not produced a reply message is not "waiting": nothing is queued for the bot.
    assert detail["waiting"] is False and listed["waiting"] is False


async def test_detail_and_list_agree_once_a_live_run_is_settled(client, services):
    """The flag is not sticky: when the run's row goes terminal both endpoints read "no live run".

    This is the stale-flag case -- a page that cached the snapshot while the run was live must be
    able to see it settle from a fresh response rather than keeping a phantom "running" for good.
    """
    t = await _thread_with_bot(client)
    run_id = await _run(services, t["id"], "running")
    assert (await _detail(client, t["id"]))["active"] is True
    async with services.session_factory() as s:
        run = await s.get(Run, run_id)
        run.status, run.finished_at = "completed", utcnow()
        await s.commit()
    detail, listed = await _detail(client, t["id"]), await _listed(client, t["id"])
    assert detail["active"] is False and listed["active"] is False
    assert detail["runs"] == []      # an open run is the only kind the detail page lists


async def test_active_is_scoped_per_thread(client, services):
    """A live run in one thread must not light up another thread's dot (or its detail page)."""
    a = await _thread_with_bot(client, handle="enga")
    b = await _thread_with_bot(client, handle="engb")
    await _run(services, a["id"], "running", handle="enga")
    assert (await _detail(client, a["id"]))["active"] is True
    assert (await _detail(client, b["id"]))["active"] is False
    assert (await _listed(client, b["id"]))["active"] is False


async def test_active_covers_waiting_human_but_not_queued(client, services):
    """ACTIVE_RUN_STATUSES is running/waiting_human: a run parked on the human is still live here,
    while a queued run (no worker has picked it up) is not what the dot calls running."""
    t = await _thread_with_bot(client)
    await _run(services, t["id"], "waiting_human")
    assert (await _detail(client, t["id"]))["active"] is True
    async with services.session_factory() as s:
        run = (await s.execute(select(Run).where(Run.thread_id == t["id"]))).scalars().first()
        run.status = "queued"
        await s.commit()
    assert (await _detail(client, t["id"]))["active"] is False
    assert (await _listed(client, t["id"]))["active"] is False

