import asyncio
import sys

import pytest
from langgraph.types import Command
from sqlalchemy import select

from openbot.db.models import Actor, InboxItem, Message, Run, RunEvent
from openbot.runtime.delivery import create_thread, human_actor, post_message
from openbot.runtime.runner import Runner, normalize_interrupt
from tests.conftest import build_test_services
from tests.factories import bot_actor
from tests.fakes import ScriptedChatModel, ai, call


async def make(settings, scripts, *, working_directory=None, **profile):
    services = await build_test_services(settings, scripts)
    services.actors = None  # drive the runner directly in these tests
    services.runner = Runner(services)
    async with services.session_factory() as s:
        eng, rev = (
            bot_actor("eng", description="builds", **profile),
            bot_actor("rev", description="reviews"),
        )
        s.add_all([eng, rev])
        await s.commit()
        you = await human_actor(s)
        t = await create_thread(
            services,
            s,
            title="t",
            handles=["eng"],
            created_by=you,
            working_directory=working_directory,
        )
        res = await post_message(services, s, thread_id=t.id, sender=you, content="please build it")
        item = res.items[0]
        run = Run(actor_id=eng.id, thread_id=t.id)
        s.add(run)
        await s.flush()
        item.run_id, item.status = run.id, "processing"
        await s.commit()
    return services, eng, t, run


async def get(services, model, id_):
    async with services.session_factory() as s:
        return await s.get(model, id_)


async def messages(services, thread_id):
    async with services.session_factory() as s:
        return (
            (
                await s.execute(
                    select(Message)
                    .where(Message.thread_id == thread_id)
                    .order_by(Message.created_at)
                )
            )
            .scalars()
            .all()
        )


async def events(services, run_id):
    async with services.session_factory() as s:
        return (
            (
                await s.execute(
                    select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
                )
            )
            .scalars()
            .all()
        )


def test_normalize_interrupt():
    assert normalize_interrupt({"kind": "question", "question": "q"}) == {
        "kind": "question",
        "question": "q",
    }
    v = normalize_interrupt(
        {"action_requests": [{"name": "run_shell", "args": {"command": "ls"}, "description": "d"}]}
    )
    assert v == {"kind": "approval", "actions": [{"name": "run_shell", "args": {"command": "ls"}}]}
    assert normalize_interrupt("raw") == {"kind": "question", "question": "raw"}


async def test_simple_reply_and_handoff(settings):
    ScriptedChatModel.seen.clear()
    services, eng, t, run = await make(settings, {"eng": [ai("Built it. @rev please review")]})
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "completed" and run.finished_at is not None
    msgs = await messages(services, t.id)
    assert msgs[-1].sender_actor_id == eng.id and msgs[-1].hop == 1 and msgs[-1].run_id == run.id
    async with services.session_factory() as s:
        rev_items = (
            (
                await s.execute(
                    select(InboxItem).where(
                        InboxItem.message_id == msgs[-1].id, InboxItem.kind == "message"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert {i.actor_id for i in rev_items} >= {msgs[-1].mentions[0]}
    sent = ScriptedChatModel.seen[0]
    assert (
        sent[0].type == "system"
        and "@rev" in str(sent[0].content)
        and "[You] (new): please build it" in sent[-1].content
    )
    assert [e.type for e in await events(services, run.id)] == ["text", "message"]


async def test_runner_uses_thread_working_directory_for_tools(settings):
    (settings.workspace_root / "project").mkdir(parents=True)
    ScriptedChatModel.seen.clear()
    # Git Bash on Windows prints /e/...; `pwd -W` gives the drive-letter form (with forward slashes).
    project = settings.workspace_root / "project"
    pwd, shown = (
        ("pwd -W", project.as_posix()) if sys.platform == "win32" else ("pwd", str(project))
    )
    services, _eng, _t, run = await make(
        settings,
        {"eng": [ai(tool_calls=[call("run_shell", command=pwd)]), ai("done")]},
        working_directory="project",
        tool_names=["run_shell"],
    )
    await services.runner.execute(run.id)

    # The text of the prompt: str() of its content blocks is a repr, which doubles Windows backslashes.
    assert str(settings.workspace_root / "project") in ScriptedChatModel.seen[0][0].text
    assert any(
        e.type == "tool_result" and shown in e.payload["content"]
        for e in await events(services, run.id)
    )


async def test_tool_call_events(settings):
    settings.tools_dir.mkdir(parents=True)
    (settings.tools_dir / "p.py").write_text(
        'from langchain.tools import tool\n@tool\ndef ping() -> str:\n    """Ping."""\n    return "pong"\n'
    )
    services, _eng, _t, run = await make(
        settings, {"eng": [ai(tool_calls=[call("ping")]), ai("pong received")]}, tool_names=["ping"]
    )
    await services.runner.execute(run.id)
    ev = await events(services, run.id)
    assert [e.type for e in ev] == ["tool_call", "tool_result", "text", "message"]
    assert ev[0].payload["name"] == "ping" and ev[1].payload["content"] == "pong"


async def test_ask_human_and_resume(settings):
    services, _eng, _t, run = await make(
        settings,
        {
            "eng": [
                ai(tool_calls=[call("ask_human", question="Merge?")]),
                ai("Merging as you said."),
            ]
        },
    )
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "waiting_human" and run.interrupt == {
        "kind": "question",
        "question": "Merge?",
        "id": run.interrupt["id"],
    }
    async with services.session_factory() as s:
        qs = (
            (await s.execute(select(InboxItem).where(InboxItem.kind == "question"))).scalars().all()
        )
    assert (
        len(qs) == 1
        and qs[0].payload["interrupt"]["question"] == "Merge?"
        and qs[0].run_id == run.id
    )
    await services.runner.execute(run.id, resume=Command(resume="yes"))
    run = await get(services, Run, run.id)
    assert run.status == "completed" and run.interrupt is None
    ev = await events(services, run.id)
    assert [e.type for e in ev] == [
        "tool_call",
        "interrupt",
        "resumed",
        "tool_result",
        "text",
        "message",
    ]
    assert "yes" in ev[3].payload["content"]


async def test_ask_human_with_no_human_in_thread_fails_the_run(settings):
    # A bot-to-bot delegation thread with nobody to ask (see router.py's bot handoffs) must not leave
    # the run "waiting_human" forever -- deliver_question only addresses human/external participants,
    # so with none the question can never be answered and the bot would show as busy indefinitely.
    services = await build_test_services(
        settings, {"eng": [ai(tool_calls=[call("ask_human", question="Merge?")])]}
    )
    services.actors = None
    services.runner = Runner(services)
    async with services.session_factory() as s:
        eng = bot_actor("eng", description="builds")
        s.add(eng)
        await s.commit()
        t = await create_thread(
            services, s, title="t", handles=["eng"], created_by=None, include_human=False
        )
        run = Run(actor_id=eng.id, thread_id=t.id)
        s.add(run)
        await s.flush()
        await s.commit()
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "failed" and "no human or external participant" in run.error
    msgs = await messages(services, t.id)
    assert msgs[-1].sender_kind == "system" and "tried to ask a question" in msgs[-1].content
    async with services.session_factory() as s:
        qs = (
            (await s.execute(select(InboxItem).where(InboxItem.kind == "question"))).scalars().all()
        )
    assert qs == []


async def test_tool_approval(settings):
    services, _eng, _t, run = await make(
        settings,
        {"eng": [ai(tool_calls=[call("run_shell", command="echo hi")]), ai("done")]},
        tool_names=["run_shell"],
        approval_tools=["run_shell"],
    )
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert (
        run.status == "waiting_human"
        and run.interrupt["kind"] == "approval"
        and run.interrupt["actions"][0]["name"] == "run_shell"
    )
    await services.runner.execute(
        run.id, resume=Command(resume={"decisions": [{"type": "approve"}]})
    )
    run = await get(services, Run, run.id)
    assert run.status == "completed"
    assert any(
        e.type == "tool_result" and "hi" in e.payload["content"]
        for e in await events(services, run.id)
    )


async def test_failure_posts_system_message(settings):
    services, eng, t, run = await make(settings, {"eng": [RuntimeError("provider down")]})
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "failed" and "provider down" in run.error
    msgs = await messages(services, t.id)
    assert msgs[-1].sender_kind == "system" and "@eng failed" in msgs[-1].content
    async with services.session_factory() as s:
        bot_items = (
            (await s.execute(select(InboxItem).where(InboxItem.actor_id == eng.id))).scalars().all()
        )
    assert len(bot_items) == 1  # the system message did not create new work for the bot


async def test_failure_mid_stream_records_error_after_earlier_events(settings):
    settings.tools_dir.mkdir(parents=True)
    (settings.tools_dir / "p.py").write_text(
        'from langchain.tools import tool\n@tool\ndef ping() -> str:\n    """Ping."""\n    return "pong"\n'
    )
    services, _eng, t, run = await make(
        settings,
        {"eng": [ai(tool_calls=[call("ping")]), RuntimeError("provider down")]},
        tool_names=["ping"],
    )
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "failed" and "provider down" in run.error
    ev = await events(services, run.id)
    assert [e.type for e in ev] == ["tool_call", "tool_result", "error"]
    assert [e.seq for e in ev] == [0, 1, 2]
    msgs = await messages(services, t.id)
    assert msgs[-1].sender_kind == "system" and "@eng failed" in msgs[-1].content


async def test_failure_status_survives_a_broken_error_event(settings, monkeypatch):
    services, _eng, t, run = await make(settings, {"eng": [RuntimeError("provider down")]})

    async def boom(*_a, **_k):
        raise RuntimeError("run_events table is gone")

    monkeypatch.setattr(Runner, "_record", boom)
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "failed" and "provider down" in run.error and run.finished_at is not None
    assert not await events(services, run.id)
    msgs = await messages(services, t.id)  # bookkeeping continued past the broken step
    assert msgs[-1].sender_kind == "system" and "@eng failed" in msgs[-1].content


async def test_reflection_failure_does_not_fail_a_completed_run(settings):
    services, _eng, t, run = await make(settings, {"eng": [ai("Built it.")]})

    def boom(*_a, **_k):
        raise RuntimeError("reflector exploded")

    services.reflector.schedule = boom
    await services.runner.execute(run.id)
    run = await get(services, Run, run.id)
    assert run.status == "completed" and run.error is None
    msgs = await messages(services, t.id)
    assert msgs[-1].sender_kind == "bot" and msgs[-1].content == "Built it."
    assert not [m for m in msgs if m.sender_kind == "system"]
    assert [e.type for e in await events(services, run.id)] == ["text", "message"]


async def test_memory_reflection_scheduled(settings):
    services, _eng, _t, run = await make(settings, {"eng": [ai("ok")]})
    scheduled = []
    services.reflector.schedule = lambda bot, msgs, *, thread_id: scheduled.append(
        (bot.handle, len(msgs), thread_id)
    )
    await services.runner.execute(run.id)
    assert (
        scheduled and scheduled[0][0] == "eng" and scheduled[0][1] >= 2 and scheduled[0][2] == _t.id
    )


async def test_langsmith_id_is_the_pinned_trace_root(settings, monkeypatch):
    """The run card must link the `bot:<handle>` root. Under LangGraph streaming the runs that
    collect_runs() returns all look parentless in memory (LangSmith only links them server-side
    from dotted_order), so the root id is pinned in the config up front and stored from there."""
    from openbot.runtime import runner as runner_mod

    seen: dict = {}
    original = Runner._stream

    async def spy(self, agent, inputs, config, ctx, run, seq, *rest):
        seen["config_run_id"] = config.get("run_id")
        return await original(self, agent, inputs, config, ctx, run, seq, *rest)

    monkeypatch.setattr(Runner, "_stream", spy)
    # collect_runs() yields nothing without a tracer, and then no LangSmith id may be stored.
    monkeypatch.setattr(runner_mod, "collect_runs", _collecting(["nested-child-run"]))

    services, _eng, _t, run = await make(settings, {"eng": [ai("done")]})
    await services.runner.execute(run.id)

    run = await get(services, Run, run.id)
    assert run.langsmith_run_id == str(seen["config_run_id"]) != "nested-child-run"


async def test_no_langsmith_id_when_nothing_is_traced(settings, monkeypatch):
    from openbot.runtime import runner as runner_mod

    monkeypatch.setattr(runner_mod, "collect_runs", _collecting([]))
    services, _eng, _t, run = await make(settings, {"eng": [ai("done")]})
    await services.runner.execute(run.id)
    assert (await get(services, Run, run.id)).langsmith_run_id is None


def _collecting(traced):
    from contextlib import contextmanager

    @contextmanager
    def fake():
        yield type("CB", (), {"traced_runs": traced})()

    return fake


async def test_runner_logs_run_context_and_tool_activity(settings, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="openbot")
    (settings.workspace_root / "project").mkdir(parents=True)
    services, eng, _t, run = await make(
        settings,
        {"eng": [ai(tool_calls=[call("list_files", path=".")]), ai("done")]},
        working_directory="project",
        tool_names=["list_files"],
    )
    await services.runner.execute(run.id)

    lines = [r.getMessage() for r in caplog.records if r.name.startswith("openbot.runtime.runner")]
    start = next(l for l in lines if l.startswith(f"run {run.id} started"))
    assert "bot=@eng" in start and "working_directory=project" in start
    assert f"tool_root={(settings.workspace_root / 'project').resolve()}" in start
    assert f"model={eng.bot.provider}/{eng.bot.model}" in start
    assert any(
        l.startswith(f"run {run.id} tool_call list_files") and '"path": "."' in l for l in lines
    )
    assert any(
        l.startswith(f"run {run.id} tool_result list_files") and "status=success" in l
        for l in lines
    )
    assert any(l.startswith(f"run {run.id} completed") for l in lines)
    debug = [
        r
        for r in caplog.records
        if r.levelno == logging.DEBUG and "system prompt" in r.getMessage()
    ]
    assert debug and str((settings.workspace_root / "project").resolve()) in debug[0].getMessage()


async def test_model_sees_trigger_messages_marked_new(settings):
    ScriptedChatModel.seen.clear()
    services, _eng, _t, run = await make(settings, {"eng": [ai("ok")]})
    await services.runner.execute(run.id)
    last_human = [m for m in ScriptedChatModel.seen[0] if m.type == "human"][-1]
    assert "[You] (new): please build it" in last_human.content


async def _checkpoint(services, run_id):
    return await services.checkpointer.aget_tuple({"configurable": {"thread_id": run_id}})


async def test_checkpoint_is_kept_while_waiting_and_deleted_when_the_run_ends(settings):
    """The agent transcript is checkpointed under the run id only so a paused run can resume. Once
    the run is terminal (and reflection has taken its copy) nothing reads it again, so it goes."""
    services, _eng, _t, run = await make(
        settings, {"eng": [ai(tool_calls=[call("ask_human", question="Merge?")]), ai("Merged.")]}
    )
    await services.runner.execute(run.id)
    assert (await get(services, Run, run.id)).status == "waiting_human"
    assert await _checkpoint(services, run.id) is not None
    await services.runner.execute(run.id, resume=Command(resume="yes"))
    assert (await get(services, Run, run.id)).status == "completed"
    assert await _checkpoint(services, run.id) is None


async def test_checkpoint_deleted_after_a_failed_run(settings):
    services, _eng, _t, run = await make(
        settings,
        {"eng": [ai(tool_calls=[call("read_history")]), RuntimeError("provider down")]},
    )
    await services.runner.execute(run.id)
    assert (await get(services, Run, run.id)).status == "failed"
    assert await _checkpoint(services, run.id) is None


async def test_reflection_still_gets_the_transcript_before_the_checkpoint_goes(settings):
    services, _eng, _t, run = await make(settings, {"eng": [ai("ok")]})
    scheduled = []
    services.reflector.schedule = lambda bot, msgs, *, thread_id: scheduled.append(len(msgs))
    await services.runner.execute(run.id)
    assert scheduled == [2] or (scheduled and scheduled[0] >= 2)
    assert await _checkpoint(services, run.id) is None


async def test_a_report_sent_alongside_a_tool_call_reaches_the_thread(settings):
    from openbot.runtime.runner import REPORT_MIN_CHARS
    report = "## Frontend report\n" + "finding. " * (REPORT_MIN_CHARS // 9 + 1)
    script = [
        ai("Let me look.", tool_calls=[call("read_file", cid="c1", path="a.txt")]),
        ai(report, tool_calls=[call("read_file", cid="c2", path="b.txt")]),
        ai("The report above is complete."),
    ]
    services, _eng, t, run = await make(settings, {"eng": script}, tool_names=["read_file"])
    await services.runner.execute(run.id)
    last = (await messages(services, t.id))[-1].content
    assert last.startswith("## Frontend report") and last.endswith("The report above is complete.")
    assert "Let me look." not in last                     # short narration is still left out


async def test_mentions_inside_an_earlier_report_wake_nobody(settings):
    from openbot.runtime.runner import REPORT_MIN_CHARS
    report = "Status: I'll ask @rev once tests pass. " + "detail. " * (REPORT_MIN_CHARS // 8 + 1)
    script = [ai(report, tool_calls=[call("read_file", cid="c1", path="a.txt")]), ai("done")]
    services, _eng, t, run = await make(settings, {"eng": script}, tool_names=["read_file"])
    await services.runner.execute(run.id)
    last = (await messages(services, t.id))[-1]
    assert "@rev" in last.content and last.mentions == []
    async with services.session_factory() as s:
        rev = (await s.execute(select(Actor).where(Actor.handle == "rev"))).scalar_one()
        assert (await s.execute(select(InboxItem).where(InboxItem.actor_id == rev.id))).scalars().all() == []


async def test_the_model_call_limit_covers_the_whole_run_across_a_question(settings):
    """Each answer to a question started the count over, so a run that keeps asking never reached the limit."""
    settings.max_model_calls_per_run = 2
    ScriptedChatModel.seen.clear()
    services, _bot, _thread, run = await make(settings, {"eng": [
        ai(tool_calls=[call("ask_human", question="which?")]),
        ai(tool_calls=[call("list_scheduled_messages", "b")]),
        ai("one call too many"),
    ]})
    await services.runner.execute(run.id)
    assert (await get(services, Run, run.id)).status == "waiting_human"
    await services.runner.execute(run.id, resume=Command(resume="first"))
    assert (await get(services, Run, run.id)).status == "completed"
    assert len(ScriptedChatModel.seen) == 2


async def test_a_report_written_before_ask_human_survives_the_resume(settings):
    from openbot.runtime.runner import REPORT_MIN_CHARS
    report = "## Findings\n" + "finding. " * (REPORT_MIN_CHARS // 9 + 1)
    script = [ai(report, tool_calls=[call("ask_human", question="Ship it?")]), ai("Shipping, per the report above.")]
    services, _eng, t, run = await make(settings, {"eng": script})
    await services.runner.execute(run.id)
    await services.runner.execute(run.id, resume=Command(resume="yes"))
    last = (await messages(services, t.id))[-1].content
    assert last.startswith("## Findings") and last.endswith("Shipping, per the report above.")


async def test_an_approved_tool_call_is_counted_and_reported_once(settings):
    """Resuming after an approval streams the message that asked for it again. It is not a new model call."""
    settings.workspace_root.mkdir(parents=True, exist_ok=True)
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    report = "report " * 90 + "end"
    services, _bot, thread, run = await make(
        settings,
        {"eng": [ai(report, tool_calls=[call("write_file", path="f", content="ok")], usage=usage), ai("done", usage=usage)]},
        tool_names=["write_file"],
        approval_tools=["write_file"],
    )
    await services.runner.execute(run.id)
    assert (await get(services, Run, run.id)).status == "waiting_human"
    await services.runner.execute(run.id, resume=Command(resume={"decisions": [{"type": "approve"}]}))
    row = await get(services, Run, run.id)
    assert (row.status, row.model_calls, row.total_tokens) == ("completed", 2, 220)
    assert [e.type for e in await events(services, run.id)].count("tool_call") == 1
    assert (await messages(services, thread.id))[-1].content == f"{report}\n\ndone"


@pytest.mark.parametrize("text", ["Saving it now.", ""])
async def test_a_run_cancelled_after_an_approved_tool_keeps_what_it_had(settings, text):
    settings.workspace_root.mkdir(parents=True, exist_ok=True)
    services, _bot, thread, run = await make(
        settings,
        {"eng": [ai(text, tool_calls=[call("write_file", path="f", content="ok")]), ai("done")]},
        tool_names=["write_file"],
        approval_tools=["write_file"],
    )
    await services.runner.execute(run.id)
    record, ran = services.runner._record, asyncio.Event()

    async def stop_after_the_tool(r, seq, type_, payload):
        seq = await record(r, seq, type_, payload)
        if type_ == "tool_result":
            ran.set()
            await asyncio.Event().wait()
        return seq

    services.runner._record = stop_after_the_tool
    resumed = asyncio.create_task(
        services.runner.execute(run.id, resume=Command(resume={"decisions": [{"type": "approve"}]}))
    )
    await asyncio.wait_for(ran.wait(), 5)
    resumed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resumed
    kept = [(m.content, m.meta) for m in await messages(services, thread.id) if m.run_id == run.id]
    assert kept == [(text, {"interrupted": True})]
