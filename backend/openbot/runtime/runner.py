from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    HumanInTheLoopMiddleware,
    ModelCallLimitMiddleware,
    ModelRequest,
    SummarizationMiddleware,
)
from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import count_tokens_approximately, trim_messages
from langchain_core.tracers.context import collect_runs
from langgraph.types import Command
from sqlalchemy import func, select

from openbot.api.schemas import RunEventOut, RunOut, to_json
from openbot.db.models import (
    Actor,
    InboxItem,
    Message,
    Run,
    RunEvent,
    Thread,
    ThreadParticipant,
    utcnow,
)
from openbot.runtime import activity, memory, thread_summary
from openbot.runtime.caching import caching_middleware
from openbot.runtime.cli_agents import CliAgentError, adapter_for
from openbot.runtime.cli_agents.run import execute_cli_turn
from openbot.runtime.context_limits import (
    TRIGGER_SHARE,
    derive_trigger_thresholds,
    model_context_limits,
)
from openbot.runtime.delivery import DEFAULT_BOT_HANDLE, deliver_question, post_message
from openbot.runtime.prompt import build_history, build_system_prompt_parts
from openbot.runtime.providers import builtin_tools, default_provider, effective_bot_profile
from openbot.runtime.retry import ModelRetryMiddleware
from openbot.runtime.snapshot import RunWindows, SnapshotStore, store_for_run
from openbot.runtime.tool_failures import ToolFailureMiddleware
from openbot.runtime.tool_loading import LOAD_TOOLS, DeferredToolsMiddleware
from openbot.runtime.upstream import (
    OpenRouterChatOpenAI,
    StickyUpstreamMiddleware,
    UpstreamPins,
    upstream_of,
)
from openbot.skills import enabled_skills
from openbot.tools.builtin.core import CORE_TOOLS
from openbot.tools.builtin.scheduling import SCHEDULING_TOOLS
from openbot.tools.builtin.scratchpad import load_scratchpad
from openbot.tools.builtin.todo import load_todos, todo_list_section
from openbot.tools.builtin.workspace import thread_workspace_root
from openbot.tools.context import RunContext

log = logging.getLogger(__name__)
TOOL_RESULT_CAP = 4000
LOG_PREVIEW_CAP = 500
CLEARED_ARG_CAP = 120  # chars of each argument kept on a cleared tool call
CLEARED_PREVIEW_CAP = 160  # chars of the result's opening kept in its digest
USAGE_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
    "model_calls",
)


def empty_usage() -> dict[str, int | float]:
    return {**dict.fromkeys(USAGE_KEYS, 0), "cost_usd": 0.0}


def add_usage(
    total: dict[str, int | float], message: AIMessage, price: dict[str, Any] | None = None
) -> dict[str, int | float] | None:
    """Fold one model reply's usage_metadata into `total`, including estimated USD cost.

    Pricing tiers follow OpenCode's session cost calculation: the tier selected by the prompt size
    prices the complete input, rather than only the tokens above the tier boundary.
    """
    um = getattr(message, "usage_metadata", None)
    if not um:
        return None
    input_details = um.get("input_token_details") or {}
    output_details = um.get("output_token_details") or {}
    inc: dict[str, int | float] = {
        "prompt_tokens": int(um.get("input_tokens") or 0),
        "completion_tokens": int(um.get("output_tokens") or 0),
        "cache_read_tokens": int(input_details.get("cache_read") or 0),
        "cache_write_tokens": int(input_details.get("cache_write") or 0),
        "reasoning_tokens": int(output_details.get("reasoning") or um.get("reasoning_tokens") or 0),
        "total_tokens": int(um.get("total_tokens") or 0),
        "model_calls": 1,
    }
    if price:
        rates = price
        tiers = [
            t
            for t in price.get("tiers", [])
            if isinstance(t, dict) and isinstance(t.get("tier"), dict)
        ]
        if tiers:
            applicable = [t for t in tiers if int(t["tier"].get("size", 0)) <= inc["prompt_tokens"]]
            if applicable:
                rates = {**price, **applicable[-1]}
        uncached_input = max(
            0, inc["prompt_tokens"] - inc["cache_read_tokens"] - inc["cache_write_tokens"]
        )
        inc["cost_usd"] = (
            uncached_input * float(rates.get("input") or 0)
            + inc["completion_tokens"] * float(rates.get("output") or 0)
            + inc["cache_read_tokens"] * float(rates.get("cache_read") or 0)
            + inc["cache_write_tokens"] * float(rates.get("cache_write") or 0)
        ) / 1_000_000
    else:
        inc["cost_usd"] = 0.0
    for k, v in inc.items():
        total[k] += v
    return inc


def _preview(value: Any, cap: int = LOG_PREVIEW_CAP) -> str:
    """Single-line, size-capped rendering of tool args/results for the diagnostic log."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = text.replace("\n", "\\n")
    return text if len(text) <= cap else text[:cap] + f"... [{len(text) - cap} more chars]"


def normalize_interrupt(value: Any) -> dict:
    if isinstance(value, dict):
        if value.get("kind") == "question":
            return {"kind": "question", "question": str(value.get("question", ""))}
        if "action_requests" in value:
            return {
                "kind": "approval",
                "actions": [
                    {"name": a.get("name"), "args": a.get("args", {})}
                    for a in value["action_requests"]
                ],
            }
    return {"kind": "question", "question": str(value)}


def _text(m) -> str:
    # langchain-core >= 1.6 exposes .text as a str-like accessor; older versions as a method.
    t = getattr(m, "text", None)
    if isinstance(t, str):
        return str(t)
    return t() if callable(t) else ""


# Text this long that a turn sends alongside tool calls is a report, not narration ("Let me check X").
REPORT_MIN_CHARS = 500


def compose_reply(reports: list[str], final_text: str) -> str:
    """The thread message a run posts. Only the last turn's text used to be posted, so an engineer that
    wrote its full report next to one more tool call, then closed with "report above is complete",
    handed the other bots a pointer to a report nobody could see. Reports come first, in order. Only
    the final text addresses anyone: the poster parses mentions from it alone (see `mention_text`)."""
    parts = [r for r in reports if r != final_text.strip()]
    if not parts:
        return final_text
    return "\n\n".join([*parts, final_text.strip()]) if final_text.strip() else "\n\n".join(parts)


@dataclass(slots=True)
class RunProgress:
    """What a run has produced so far, kept outside `_stream` so a cancelled run can still post it."""

    reply: str = ""  # text of the last finished model turn
    streaming: str = ""  # text of the turn still streaming
    tool_calls: int = 0
    reports: list[str] = field(default_factory=list)  # long text sent alongside tool calls; see compose_reply
    stop_reason: str = ""  # finish_reason / stop_reason of the turn that ended the run
    summary_update: thread_summary.SummaryUpdate | None = None


def _message_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = [p if isinstance(p, str) else p.get("text", "") for p in content or [] if isinstance(p, (str, dict))]
    return "\n".join(p for p in parts if p)


def _clip(value: str, cap: int) -> str:
    return value if len(value) <= cap else f"{value[:cap]}… [{len(value)} chars]"


def cleared_digest(tool_message: ToolMessage, content: str) -> str:
    """The one line a cleared tool result is replaced with: did it work, how big was it, how did it start."""
    failed = tool_message.status == "error" or content.lstrip().lower().startswith("error")
    opening = _clip(" ".join(content.split()), CLEARED_PREVIEW_CAP)
    return (
        f"[cleared to save context: {'error' if failed else 'ok'}, {len(content)} chars, began: {opening!r}. "
        "This call already ran; repeat it only if you need its exact output again]"
    )


def _shorten_tool_call_args(message: AIMessage, tool_call_id: str) -> AIMessage:
    """`message` with the args of call `tool_call_id` clipped to `CLEARED_ARG_CAP` chars each."""

    def shorten(value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        return value if len(text) <= CLEARED_ARG_CAP else _clip(text, CLEARED_ARG_CAP)

    calls = [
        {**c, "args": {k: shorten(v) for k, v in (c.get("args") or {}).items()}}
        if c.get("id") == tool_call_id
        else c
        for c in message.tool_calls
    ]
    metadata = dict(message.response_metadata or {})
    entry = dict(metadata.get("context_editing", {}))
    entry["cleared_tool_inputs"] = sorted({*entry.get("cleared_tool_inputs", []), tool_call_id})
    metadata["context_editing"] = entry
    return message.model_copy(update={"tool_calls": calls, "response_metadata": metadata})


@dataclass(slots=True)
class ClearOlderTurnsEdit(ClearToolUsesEdit):
    """`ClearToolUsesEdit` that works in model turns, not in single results.

    The parent keeps the `keep` most recent tool results. A coding bot reads ten files in one turn, so
    with `keep=3` seven of the results it asked for one call ago came back as placeholders, it asked
    for them again, and the run cycled without ever writing a file. Here everything the last
    `keep_turns` model turns asked for is protected, however many results that is; older turns are
    cleared oldest first until `clear_at_least` tokens are reclaimed.

    A cleared call is shortened, not erased. The parent sets its args to `{}` and its result to one
    fixed placeholder, so the model could no longer tell which URL it had fetched or that the fetch had
    failed: an engineer run hunted the same missing file three times in 30 minutes. Here the call keeps
    each argument clipped to `CLEARED_ARG_CAP` chars and the result becomes a one-line digest (status,
    size, opening words), a few dozen tokens instead of thousands."""

    keep_turns: int = 2

    def apply(self, messages, *, count_tokens) -> None:
        tokens = count_tokens(messages)
        if tokens <= self.trigger:
            return
        protected: set[str] = set()
        turns = 0
        for m in reversed(messages):
            if isinstance(m, AIMessage) and m.tool_calls:
                protected.update(tc["id"] for tc in m.tool_calls)
                turns += 1
                if turns >= self.keep_turns:
                    break
        candidates = [
            (i, m)
            for i, m in enumerate(messages)
            if isinstance(m, ToolMessage) and m.tool_call_id not in protected
        ]
        if self.keep:
            candidates = candidates[: -self.keep] if self.keep < len(candidates) else []
        excluded = set(self.exclude_tools)
        for idx, tool_message in candidates:
            if tool_message.response_metadata.get("context_editing", {}).get("cleared"):
                continue
            ai_message = next(
                (m for m in reversed(messages[:idx]) if isinstance(m, AIMessage)), None
            )
            if ai_message is None:
                continue
            tool_call = next(
                (c for c in ai_message.tool_calls if c.get("id") == tool_message.tool_call_id), None
            )
            if tool_call is None or (tool_message.name or tool_call["name"]) in excluded:
                continue
            content = _message_text(tool_message.content)
            digest = cleared_digest(tool_message, content)
            messages[idx] = tool_message.model_copy(
                update={
                    "artifact": None,
                    "content": digest if len(digest) < len(content) else content,
                    "response_metadata": {
                        **tool_message.response_metadata,
                        "context_editing": {"cleared": True, "strategy": "clear_tool_uses"},
                    },
                }
            )
            if self.clear_tool_inputs:
                ai_index = messages.index(ai_message)
                messages[ai_index] = _shorten_tool_call_args(ai_message, tool_message.tool_call_id)
            if self.clear_at_least > 0 and tokens - count_tokens(messages) >= self.clear_at_least:
                break


# LangChain's summary prompt, plus two sections a coding run needs to stop rediscovering things: what
# it has already established, and what it already tried that did not work.
RUN_SUMMARY_PROMPT = DEFAULT_SUMMARY_PROMPT.replace(
    "\n## ARTIFACTS\n",
    """
## FACTS ESTABLISHED

Concrete findings later steps rely on: where things live (file paths, line ranges, function names, URLs
that worked), how the code behaves, and answers to questions already settled. Record moved or renamed
things as "X is not at A; it is at B".

## DEAD ENDS

Every attempt that failed or found nothing: missing files and URLs (with the exact path or URL), commands
that errored, searches with no hits, approaches rejected. Later steps must not repeat these.

## ARTIFACTS
""",
    1,
)


class RunMessagesSummarization(SummarizationMiddleware):
    """Summarize on the size of the run's own messages only.

    The parent has a second trigger: it also summarizes whenever the model's reported `total_tokens` for
    the previous call passes the threshold. That total counts the system prompt and every tool schema,
    30k+ tokens for a bot with an MCP server, so it fired on every call, folded the model's fresh file
    reads into a summary each time, and the model read them again: a deterministic loop that ran until
    the model-call limit. `summary_trigger_tokens` means the run's messages, so that trigger is off."""

    def _should_summarize_based_on_reported_tokens(self, messages, threshold) -> bool:
        return False

    def _trim_messages_for_summary(self, messages):
        """The opening task message plus the newest messages that fit `trim_tokens_to_summarize`.

        The parent trims to the newest messages and then drops everything before the first human
        message. In an agent run the only human message is the task at the top, so whenever the
        span to summarize passed the budget (4k tokens by default) nothing was left, the summary
        model was never called, and the history became "Previous conversation was too long to
        summarize." The span is serialized as text for the summary model, so it need not start on a
        human message or keep tool calls paired."""
        budget = self.trim_tokens_to_summarize
        if budget is None or not messages or self.token_counter(messages) <= budget:
            return messages
        head = messages[:1] if isinstance(messages[0], HumanMessage) else []
        tail = trim_messages(
            messages[len(head):],
            max_tokens=max(1, budget - self.token_counter(head)),
            token_counter=self.token_counter,
            strategy="last",
            allow_partial=True,
        )
        return [*head, *tail] or messages[-1:]

    async def abefore_model(self, state, runtime):
        """Summarize as the parent does, then put the bot's saved todo list into the summary.

        The todo_write calls that built the list may be among the messages folded into the summary,
        and the system prompt only holds the list as it was when the run started."""
        update = await super().abefore_model(state, runtime)
        ctx = getattr(runtime, "context", None)
        if update is None or not isinstance(ctx, RunContext):
            return update
        async with ctx.services.session_factory() as session:
            todos = await load_todos(session, ctx.thread_id, ctx.actor_id)
        if not todos:
            return update
        section = todo_list_section(todos)
        messages = [
            m.model_copy(update={"content": f"{m.content}\n\n{section}"})
            if isinstance(m, HumanMessage) and m.additional_kwargs.get("lc_source") == "summarization"
            else m
            for m in update["messages"]
        ]
        return {**update, "messages": messages}

    async def compact_for_overflow(self, request: ModelRequest) -> ModelRequest | None:
        """The failed request with its older messages folded into a summary, for one retry.

        `ModelRetryMiddleware` calls this when the provider refused a call as too long for its
        context window. The trigger has not fired (it counts the run's messages, not the system
        prompt and tool schemas, and may be derived from a window the catalog got wrong), so this
        summarizes now, cutting where the normal path would and never between a tool call and its
        result. It then lowers this run's trigger to `TRIGGER_SHARE` of what overflowed, so the
        graph's own summarization folds the stored history on the next turn instead of every later
        call overflowing again. Each run builds its own middleware, so the lowered trigger and
        the summary stay with the run that overflowed. None when there is nothing to fold."""
        messages = list(request.messages)
        cutoff = self._determine_cutoff_index(messages)
        if cutoff <= 0:
            # Too few messages for the keep count: keep only the latest one (or its tool-call turn).
            cutoff = self._find_safe_cutoff(messages, 1)
        if cutoff <= 0:
            return None
        to_summarize, kept = self._partition_messages(messages, cutoff)
        try:
            summary = await self._acreate_summary(to_summarize)
        except Exception:
            log.exception("summarizing after a context overflow failed")
            return None
        if not summary:
            return None
        current = next((c["tokens"] for c in self._trigger_clauses if "tokens" in c), None)
        lowered = max(1, int(self.token_counter(messages) * TRIGGER_SHARE))
        if current is None or lowered < current:
            self.trigger = ("tokens", lowered)
            self._trigger_clauses = self._normalize_trigger(self.trigger)
            self._trigger_conditions = self._legacy_trigger_conditions(self.trigger)
        return request.override(messages=[*self._build_new_messages(summary), *kept])


class Runner:
    def __init__(self, services) -> None:
        self.s = services
        # Each bot's last OpenRouter upstream, so its next call lands on the same warm prompt cache.
        self.upstream_pins = UpstreamPins()
        # Snapshot before-trees captured at run start, keyed by run id; consumed when the
        # run ends (runtime/snapshot.py). Kept in memory: captures happen on the same
        # worker that ends the run, and a crash loses nothing but a diff.
        self._snapshot_before: dict[str, tuple[SnapshotStore, str]] = {}
        # Which runs are active in which workspace, so a diff can say other runs shared its window.
        self._snapshot_windows = RunWindows()
        # After-captures run in the background once the run's status is recorded; held here
        # so they are not garbage-collected mid-flight (and so tests can wait for them).
        self._snapshot_tasks: set[asyncio.Task] = set()

    async def _run_turn_triggers(
        self, provider: str, model: str, system_prompt: SystemMessage | None = None
    ) -> tuple[int, int]:
        """(summarize, clear) thresholds for this turn's model, honoring the settings' precedence.

        Both trigger settings default to None: derive both thresholds from the model's context
        window (see `openbot/runtime/context_limits.py`). An explicit runtime value (env or the
        runtime-settings UI) pins the threshold for every model. A model the catalog has never
        heard of falls back to the built-in defaults (60k/40k), keeping today's behavior for
        hand-typed models. The system prompt rides along on every call but the triggers count only
        the run's messages, so its size comes out of the derived window.
        """
        window, output = await model_context_limits(provider, model, getattr(self.s, "model_catalog", None))
        return derive_trigger_thresholds(
            window,
            summary_trigger=self.s.settings.summary_trigger_tokens,
            clear_trigger=self.s.settings.context_trigger_tokens,
            output_limit=output,
            fixed_tokens=count_tokens_approximately([system_prompt]) if system_prompt is not None else 0,
        )

    def _model_price(self, bot: Actor) -> dict[str, float | None] | None:
        catalog = getattr(self.s, "model_catalog", None)
        if catalog is None:
            return None
        provider, model = effective_bot_profile(bot.bot, self.s.settings)
        result = getattr(catalog, "price_for", None)
        return result(provider, model) if result is not None else None

    async def _set_status(
        self,
        run_id: str,
        status: str,
        *,
        interrupt: dict | None = None,
        error: str | None = None,
        langsmith_run_id: str | None = None,
        usage: dict[str, int | float] | None = None,
    ) -> Run | None:
        async with self.s.session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None:
                # Its row went away under a live run (a hard delete of the thread or bot). Updating
                # nothing beats an AttributeError that turns the run's ending into a crash.
                log.warning("run %s no longer exists; status %s not recorded", run_id, status)
                return None
            run.status, run.interrupt = status, interrupt
            if error is not None:
                run.error = error
            if langsmith_run_id:
                run.langsmith_run_id = langsmith_run_id
            if usage and usage.get("model_calls"):
                for k in (*USAGE_KEYS, "cost_usd"):
                    setattr(run, k, (getattr(run, k) or 0) + usage[k])
            if status == "running" and run.started_at is None:
                run.started_at = utcnow()
            if status in ("completed", "failed", "cancelled"):
                run.finished_at = utcnow()
            await activity.record(
                self.s,
                "run.status",
                session=session,
                level="error" if status == "failed" else "info",
                thread_id=run.thread_id,
                actor_id=run.actor_id,
                run_id=run.id,
                summary=f"run {status}"
                + (f": {error}" if error else "")
                + (f" ({interrupt.get('kind')})" if interrupt else ""),
                status=status,
                error=error,
                interrupt_kind=interrupt.get("kind") if interrupt else None,
                usage=usage,
                langsmith_run_id=langsmith_run_id,
            )
            await session.commit()
            await self.s.bus.publish("run.updated", run.thread_id, to_json(RunOut, run))
            if status in ("running", "waiting_human", "completed", "failed", "cancelled"):
                await self.s.bus.publish(
                    "bots.updated",
                    None,
                    {"id": run.actor_id, "active": status in ("running", "waiting_human")},
                )
            return run

    async def _snapshot_capture_before(self, run_id: str, thread: Thread) -> None:
        """Fingerprint the workspace before the run works in it.  Best effort: a failed
        capture just leaves the run without a diff (runtime/snapshot.py).

        A resumed run re-enters execute(); its original before-tree must survive the
        pause so the final diff spans every segment of the run."""
        if run_id in self._snapshot_before:
            return
        store = store_for_run(self.s.settings, thread)
        if store is None:
            return
        # Open the window before capturing: a run that starts editing while this capture
        # waits for the store lock must count as overlapping.
        self._snapshot_windows.open(store.workspace_root, run_id)
        tree = None
        try:
            tree = await store.capture(pin=run_id)
        except Exception:
            log.exception("could not capture snapshot before run %s", run_id)
        finally:
            if tree:
                self._snapshot_before[run_id] = (store, tree)
            else:
                self._snapshot_windows.close(store.workspace_root, run_id)

    async def _end_run(self, run_id: str, status: str, **status_kwargs) -> Run | None:
        """Record the run's terminal status, then diff its workspace in the background.

        The status is written first and the snapshot never runs inline: a slow `git add`
        on a big workspace must not delay a run's ending, and a second cancellation while
        it ran would otherwise skip the rest of the cancel path and leave the run "running"."""
        run = await self._set_status(run_id, status, **status_kwargs)
        self.snapshot_run_ended(run_id)
        return run

    def snapshot_run_ended(self, run_id: str) -> None:
        """A run ended: start its after-capture in the background, if it has a before-tree.
        Anything that ends a run outside execute() (cancelling a run parked on a human) must
        call this too, or the run's workspace window stays open and flags every later run."""
        entry = self._snapshot_before.pop(run_id, None)
        if entry is None:
            return
        task = asyncio.create_task(self._snapshot_finish(run_id, *entry), name=f"snapshot-{run_id}")
        self._snapshot_tasks.add(task)
        task.add_done_callback(self._snapshot_tasks.discard)

    async def wait_snapshots(self) -> None:
        """Wait for in-flight after-captures (tests, and anything that reads diffs right away)."""
        while self._snapshot_tasks:
            await asyncio.gather(*list(self._snapshot_tasks), return_exceptions=True)

    async def _snapshot_finish(self, run_id: str, store: SnapshotStore, before: str) -> None:
        """Diff the workspace against the run's before-tree and attach the result to the run.
        Best effort: any failure leaves the run's change columns NULL."""
        try:
            try:
                after = await store.capture()
            finally:
                # Closed only once the after-tree is taken: a run that started editing while
                # this one waited for the store lock is inside the window too.
                shared = self._snapshot_windows.close(store.workspace_root, run_id)
            rd = await store.diff(before, after) if after else None
            if rd is None:
                return
            async with self.s.session_factory() as session:
                run = await session.get(Run, run_id)
                if run is None:
                    return
                run.changed_files, run.diff, run.changes_shared = rd.changed_files, rd.diff, shared
                await session.commit()
                await self.s.bus.publish("run.updated", run.thread_id, to_json(RunOut, run))
        except Exception:
            log.exception("could not attach snapshot diff to run %s", run_id)
        finally:
            await store.unpin(run_id)

    async def _reports_so_far(self, run_id: str) -> list[str]:
        async with self.s.session_factory() as session:
            rows = (await session.execute(select(RunEvent.payload).where(RunEvent.run_id == run_id, RunEvent.type == "text")
                                          .order_by(RunEvent.seq))).scalars().all()
        return [p["content"].strip() for p in rows if p.get("report")]

    async def _record(self, run: Run, seq: int, type_: str, payload: dict) -> int:
        async with self.s.session_factory() as session:
            ev = RunEvent(run_id=run.id, seq=seq, type=type_, payload=payload)
            session.add(ev)
            await session.commit()
            await self.s.bus.publish("run.event", run.thread_id, to_json(RunEventOut, ev))
        return seq + 1

    async def _next_seq(self, run_id: str) -> int:
        async with self.s.session_factory() as session:
            n = (
                await session.execute(
                    select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
                )
            ).scalar()
        return 0 if n is None else n + 1

    async def _system_message(self, thread_id: str, content: str) -> None:
        async with self.s.session_factory() as session:
            await post_message(self.s, session, thread_id=thread_id, sender=None, content=content)

    async def _post_interrupted(
        self, bot: Actor, thread: Thread, run: Run, hop: int, progress: RunProgress
    ) -> None:
        """Keep what a cancelled run had written: the reply still streaming, else the last finished turn.
        Not delivered, so a half-written @mention wakes nobody. Best-effort: the cancel must still land."""
        text = compose_reply(progress.reports, progress.streaming if progress.streaming.strip() else progress.reply)
        if not text.strip() and not progress.tool_calls:
            return
        try:
            async with self.s.session_factory() as session:
                # A cancel that lands while the finished reply is being posted must not post it twice.
                if (
                    await session.execute(
                        select(Message.id).where(Message.run_id == run.id).limit(1)
                    )
                ).first():
                    return
                res = await post_message(
                    self.s,
                    session,
                    thread_id=thread.id,
                    sender=bot,
                    content=text,
                    hop=hop,
                    run_id=run.id,
                    meta={"interrupted": True},
                    deliver=False,
                )
            await self._record(
                run, await self._next_seq(run.id), "message", {"message_id": res.message.id}
            )
        except Exception:
            log.exception("could not post the interrupted reply for run %s", run.id)

    async def _drop_checkpoint(self, run_id: str) -> None:
        """The agent transcript is checkpointed under the run id only so a `waiting_human` run can
        resume. Once the run is terminal nothing reads it again (reflection already holds its copy),
        so delete it rather than let `.langgraph.db` grow with every run ever made."""
        try:
            await self.s.checkpointer.adelete_thread(run_id)
        except Exception:
            log.exception("could not delete the checkpoint for run %s", run_id)

    async def _prepare(
        self, bot: Actor, thread: Thread, run: Run, progress: RunProgress | None = None,
    ) -> tuple[str, dict, int]:
        st = self.s.settings
        async with self.s.session_factory() as session:
            all_actors = (await session.execute(select(Actor))).scalars().all()
            rows = (
                (
                    await session.execute(
                        select(Message)
                        .where(Message.thread_id == thread.id)
                        .order_by(Message.created_at.desc(), Message.id.desc())
                        .limit(st.history_max_messages * 2)
                    )
                )
                .scalars()
                .all()
            )
            total = (
                await session.execute(
                    select(func.count()).select_from(Message).where(Message.thread_id == thread.id)
                )
            ).scalar() or 0
            parts = (
                (
                    await session.execute(
                        select(ThreadParticipant).where(ThreadParticipant.thread_id == thread.id)
                    )
                )
                .scalars()
                .all()
            )
            trigger_ids = [
                i.message_id
                for i in (
                    await session.execute(
                        select(InboxItem).where(
                            InboxItem.run_id == run.id, InboxItem.kind == "message"
                        )
                    )
                ).scalars()
                if i.message_id
            ]
            triggers = (
                (await session.execute(select(Message).where(Message.id.in_(trigger_ids))))
                .scalars()
                .all()
                if trigger_ids
                else []
            )
            # The list the bot saved with todo_write, so it carries over into this run.
            todos = (
                await load_todos(session, thread.id, bot.id)
                if "todo_write" in bot.bot.tool_names
                else []
            )
            # The bot's cross-thread working memory, injected at the start of every run. Loaded for
            # every bot: one indexed lookup, and every bot gets the tool granted.
            scratchpad = await load_scratchpad(session, bot.id)
        by_id = {a.id: a for a in all_actors}
        by_handle = {a.handle: a for a in all_actors}
        participants = [by_id[p.actor_id].name for p in parts if p.actor_id in by_id]
        default_bot_handle = (
            by_id[thread.default_bot_actor_id].handle
            if thread.default_bot_actor_id in by_id
            else None
        )
        if default_bot_handle is None and DEFAULT_BOT_HANDLE in by_handle:
            default_bot_handle = DEFAULT_BOT_HANDLE
        # Who sees the whole thread: the default bot (it coordinates, so it needs the conversation) and the
        # only bot in a thread (nobody is delegating to it). Every other bot is a delegate and sees just the
        # messages addressed to it plus its own earlier replies: the hand-off has to be self-contained, and
        # read_history / recall_messages fetch the rest when it is not. Cuts each delegate call from
        # thread-sized to hand-off-sized, and keeps one bot's chatter out of another's context.
        bots_in_thread = {
            p.actor_id for p in parts if p.actor_id in by_id and by_id[p.actor_id].kind == "bot"
        }
        is_default = (
            default_bot_handle is not None
            and by_handle.get(default_bot_handle) is not None
            and by_handle[default_bot_handle].id == bot.id
        )
        scoped = not is_default and len(bots_in_thread) > 1
        trigger_ids = {m.id for m in triggers}
        if scoped:
            rows = [
                m
                for m in rows
                if thread_summary.visible_to(m, bot.id) or m.id in trigger_ids
            ]
        summary = None
        if self.s.store is not None:
            try:
                summary = await thread_summary.load_summary(self.s.store, thread.id, bot.id, scoped)
                if progress is not None:
                    progress.summary_update = thread_summary.plan_update(st, thread.id, scoped, rows, summary)
            except Exception:
                log.exception("could not load thread summary for run %s", run.id)
        history, older = build_history(
            list(rows),
            bot.id,
            token_budget=st.history_token_budget,
            max_messages=st.history_max_messages,
            trigger_ids=trigger_ids,
            summary=summary,
        )
        older += max(0, total - len(rows))
        query = "\n".join(m.content for m in triggers)
        memories = (
            await memory.relevant_memories(self.s.store, bot.id, query)
            if self.s.store is not None
            else []
        )
        workspace_root = thread_workspace_root(st.workspace_root, thread.working_directory)
        # Skills the bot has enabled: only ids/names/descriptions go into the prompt;
        # the load_skill tool fetches the body on demand.
        skills = (
            enabled_skills(bot.bot, workspace_root, self.s.settings)
            if "load_skill" in bot.bot.tool_names
            else []
        )
        deferred = set(self.deferred_tool_names(bot))
        stable_prompt, dynamic_prompt = build_system_prompt_parts(
            bot=bot,
            all_bots=list(all_actors),
            participants=participants,
            memories=memories,
            workspace_root=str(workspace_root),
            older_count=older,
            # Only tools that will actually be bound: an MCP server that is down
            # must not be advertised, or the model calls a tool it does not have.
            # Tools loaded on demand are listed in their own section instead (runtime/tool_loading.py).
            tool_names=[
                *(n for n in bot.bot.tool_names if self.s.registry.has(n) and n not in deferred),
                *([LOAD_TOOLS] if deferred else []),
            ],
            default_bot_handle=default_bot_handle,
            scoped=scoped,
            todos=todos,
            scratchpad=scratchpad,
            skills=skills,
            deferred_tools=[n for n in bot.bot.tool_names if n in deferred],
        )
        prompt = SystemMessage(
            content=[
                {"type": "text", "text": stable_prompt},
                {"type": "text", "text": dynamic_prompt},
            ]
        )
        hop = max([m.hop for m in triggers], default=0) + 1
        return prompt, {"messages": history}, hop

    def model_call_limit(self, bot: Actor) -> int:
        """Model turns allowed per run: the bot's own `model_settings.max_model_calls`, else the global cap."""
        own = (bot.bot.model_settings or {}).get("max_model_calls")
        try:
            return max(1, int(own)) if own else int(self.s.settings.max_model_calls_per_run)
        except (TypeError, ValueError):
            return int(self.s.settings.max_model_calls_per_run)

    def recursion_limit(self, agent, bot: Actor) -> int:
        """Graph steps to allow: one per node per model turn, for one turn more than the call limit, plus
        room for the closing steps. Every middleware `before_model`/`after_model` hook is its own node."""
        nodes = [n for n in agent.get_graph().nodes if n not in ("__start__", "__end__")]
        return len(nodes) * (self.model_call_limit(bot) + 2) + 10

    def build_middleware(self, bot: Actor, model, triggers: tuple[int, int] | None = None) -> list:
        """The run's context controls, in the order LangChain expects them to compose.

        Two tiers keep a long run's context from growing without bound. Summarization folds older
        history into one structured message once the context passes the summary trigger, keeping
        the last `summary_keep_messages` verbatim; it preserves decisions and file lists that plain
        clearing would lose. Context editing then clears tool results from turns before the last two,
        and their call arguments (e.g. the full content passed to write_file), once the context passes
        the clear trigger, reclaiming at least `context_clear_at_least` per clearing. Each edit to earlier context costs a
        prompt-cache miss from that point, so both fire rarely and in large steps rather than a little
        on every turn. Editing runs after summarization so it respects what was already summarized.

        `triggers` is the run's (summarize, clear) pair, resolved in `execute` from the model's
        context window (`_run_turn_triggers`): an argument rather than Runner state, because one
        Runner serves concurrent runs on different models. Without it, the settings' explicit values
        or the built-in fallbacks apply (see `openbot/runtime/context_limits.py`). On a
        context-overflow error the retry middleware hands the failed request to this run's
        summarizer (`RunMessagesSummarization.compact_for_overflow`) and retries once on the result.
        """
        st = self.s.settings
        p = bot.bot
        summary_trigger, clear_trigger = triggers or derive_trigger_thresholds(
            None, summary_trigger=st.summary_trigger_tokens, clear_trigger=st.context_trigger_tokens
        )
        summarizer = RunMessagesSummarization(
            model,
            trigger=("tokens", summary_trigger),
            keep=("messages", st.summary_keep_messages),
            summary_prompt=RUN_SUMMARY_PROMPT,
            # What the summary call may read: as much as the trigger lets a run hold, which the
            # model's window was sized for (langchain's default is 4k tokens).
            trim_tokens_to_summarize=summary_trigger,
        )
        middleware = [
            # Retries transient upstream provider failures (rate limit, 5xx, "model stopped before
            # completing") so one bad provider turn does not abort the whole run. Before the cache
            # middleware: only the failing attempt pays, and the retried request is cache-warm.
            ModelRetryMiddleware(
                st.model_retry_max_attempts,
                st.model_retry_base_delay,
                st.model_retry_backoff_cap,
                on_overflow=summarizer.compact_for_overflow,
            ),
            *caching_middleware(model, st),
            # Keeps the bot on the OpenRouter upstream that served its last call (each upstream has its
            # own prompt cache), unless openrouter_provider_order says otherwise.
            *(
                [StickyUpstreamMiddleware(self.upstream_pins, bot.id, model.model_name, st)]
                if isinstance(model, OpenRouterChatOpenAI)
                else []
            ),
            # Stops a run that keeps calling the model instead of answering; "end" posts a notice as the reply.
            # LangChain's "thread" is one OpenBot run; its "run" starts over each time a question is answered.
            ModelCallLimitMiddleware(thread_limit=self.model_call_limit(bot), exit_behavior="end"),
            # Marks "error: ..." tool results as errors and ends a run stuck repeating one failing call.
            ToolFailureMiddleware(st.max_repeated_tool_failures, st.tool_output_cap),
            summarizer,
            ContextEditingMiddleware(
                edits=[
                    ClearOlderTurnsEdit(
                        trigger=clear_trigger,
                        keep=0,
                        keep_turns=2,
                        clear_at_least=st.context_clear_at_least,
                        clear_tool_inputs=True,
                        exclude_tools=("ask_human", "manage_memory", "todo_write"),
                    )
                ]
            ),
        ]
        if p.approval_tools:
            middleware.append(
                HumanInTheLoopMiddleware(
                    interrupt_on={
                        t: {"allowed_decisions": ["approve", "reject"]} for t in p.approval_tools
                    },
                    description_prefix="Tool execution requires approval",
                )
            )
        deferred_names = self.deferred_tool_names(bot)
        if deferred_names:
            middleware.append(DeferredToolsMiddleware(self.s.registry.resolve(deferred_names)))
        return middleware

    def deferred_tool_names(self, bot: Actor) -> list[str]:
        """The bot's MCP tools, which are bound but sent to the model only once it loads them
        (runtime/tool_loading.py). None when deferral is off, or for a CLI-agent bot, which never
        goes through create_agent."""
        if (
            self.s.registry is None
            or not getattr(self.s.settings, "defer_mcp_tools", True)
            or adapter_for(bot.bot.provider) is not None
        ):
            return []
        # Approval-gated tools stay loaded: the human-in-the-loop check runs before the deferred
        # middleware's refusal, so a call to one never loaded would be approved, refused, and need
        # approving again on the retry.
        gated = set(bot.bot.approval_tools or ())
        return [
            n
            for n in bot.bot.tool_names
            if n not in gated and (self.s.registry.source(n) or "").startswith("mcp:")
        ]

    def _build_agent(self, bot: Actor, system_prompt: str, triggers: tuple[int, int] | None = None):
        p = bot.bot
        tools = [
            # The scratchpad's saved content is injected into every run's system prompt, so every
            # agent carries the tool even when a profile or old row omits it from its tool list.
            *self.s.registry.resolve(["scratchpad"]),
            *self.s.registry.resolve(list(p.tool_names)),
            *CORE_TOOLS,
            *SCHEDULING_TOOLS,
            *memory.memory_tools(bot.id, self.s.store),
            *builtin_tools(p, self.s.settings),
        ]
        model = self.s.model_factory(bot)
        return create_agent(
            model,
            tools=tools,
            system_prompt=system_prompt,
            middleware=self.build_middleware(bot, model, triggers),
            checkpointer=self.s.checkpointer,
            store=self.s.store,
            context_schema=RunContext,
        )

    async def _stream(
        self,
        agent,
        inputs,
        config,
        ctx: RunContext,
        run: Run,
        seq: int,
        progress: RunProgress | None = None,
        price: dict[str, float | None] | None = None,
    ) -> tuple[str, dict | None, int, dict[str, int | float]]:
        progress = progress if progress is not None else RunProgress()
        final_text, interrupt = "", None
        usage = empty_usage()
        # Middleware nodes that rewrite state (summarization: RemoveMessage(all) + summary + kept messages)
        # re-emit earlier AI messages in their update. Those are not new model calls: counting them again
        # tripled the usage totals, logged every old tool_call again and showed each reply twice in the UI.
        seen_replies: set[str] = set()
        if isinstance(inputs, Command):
            # Resuming after an approval re-emits the message that asked for it, counted before the pause.
            state = await agent.aget_state(config)
            replies = [m for m in state.values.get("messages", []) if isinstance(m, AIMessage)]
            seen_replies = {m.id for m in replies if m.id}
            if replies:     # still what a cancel has to keep until the next turn
                progress.reply, progress.tool_calls = _text(replies[-1]), len(replies[-1].tool_calls)
        async for mode, data in agent.astream(
            inputs, config=config, context=ctx, stream_mode=["messages", "updates"]
        ):
            if mode == "messages":
                token, meta = data
                if (
                    isinstance(token, AIMessageChunk)
                    and _text(token)
                    and meta.get("langgraph_node") == "model"
                ):
                    progress.streaming += _text(token)
                    await self.s.bus.publish(
                        "run.event",
                        run.thread_id,
                        {
                            "run_id": run.id,
                            "type": "text_delta",
                            "payload": {"delta": _text(token)},
                        },
                    )
                continue
            for source, update in data.items():
                if source == "__interrupt__":
                    if interrupt is not None:
                        continue    # another question of the same turn: it comes back once this one is answered
                    # The id ties an answer to this pause, so it cannot answer the run's next one.
                    interrupt = {**normalize_interrupt(update[0].value), "id": update[0].id}
                    seq = await self._record(run, seq, "interrupt", interrupt)
                    await activity.record(
                        self.s,
                        "run.interrupt",
                        thread_id=run.thread_id,
                        actor_id=run.actor_id,
                        run_id=run.id,
                        summary=f"agent paused for a {interrupt.get('kind')}: {activity.preview(interrupt, 200)}",
                        kind=interrupt.get("kind"),
                        interrupt=activity.preview(interrupt),
                    )
                elif source == "tools" and isinstance(update, dict):
                    for m in update.get("messages", []):
                        if isinstance(m, ToolMessage):
                            log.info(
                                "run %s tool_result %s status=%s len=%d: %s",
                                run.id,
                                m.name,
                                m.status,
                                len(_text(m)),
                                _preview(_text(m)),
                            )
                            seq = await self._record(
                                run,
                                seq,
                                "tool_result",
                                {
                                    "tool_call_id": m.tool_call_id,
                                    "name": m.name,
                                    "status": m.status,
                                    "content": _text(m)[:TOOL_RESULT_CAP],
                                },
                            )
                            await activity.record(
                                self.s,
                                "run.tool_result",
                                level="warning" if m.status == "error" else "debug",
                                thread_id=run.thread_id,
                                actor_id=run.actor_id,
                                run_id=run.id,
                                summary=f"{m.name} -> {m.status} ({len(_text(m))} chars)",
                                name=m.name,
                                status=m.status,
                                chars=len(_text(m)),
                                content=activity.preview(_text(m)),
                            )
                elif isinstance(update, dict):
                    # "model" is the LLM turn; middleware nodes (e.g. the model-call limit ending the run with a
                    # notice) also emit AI messages, and those must become the reply too.
                    for m in update.get("messages", []):
                        if not isinstance(m, AIMessage):
                            continue
                        if m.id:
                            if m.id in seen_replies:
                                continue
                            seen_replies.add(m.id)
                        # Before any await: a cancel in between must find this turn, not the one before.
                        progress.streaming, progress.reply = "", _text(m) or progress.reply
                        progress.tool_calls += len(m.tool_calls)
                        inc = add_usage(usage, m, price)
                        if inc is not None:
                            log.info(
                                "run %s model call %d: prompt=%d (cache_read=%d) completion=%d upstream=%s",
                                run.id,
                                usage["model_calls"],
                                inc["prompt_tokens"],
                                inc["cache_read_tokens"],
                                inc["completion_tokens"],
                                upstream_of(m) or "-",
                            )
                            # Persist each provider-reported turn before processing its tools. This keeps
                            # live run/thread/bot totals current and makes a tool round visible immediately.
                            await self._set_status(run.id, "running", usage=inc)
                        await activity.record(
                            self.s,
                            "run.model_call",
                            level="debug",
                            thread_id=run.thread_id,
                            actor_id=run.actor_id,
                            run_id=run.id,
                            summary=f"model replied: {len(m.tool_calls)} tool call(s), {len(_text(m))} chars of text",
                            tool_calls=[tc["name"] for tc in m.tool_calls],
                            text_chars=len(_text(m)),
                            usage=inc if self.s.settings.include_llm_call_details else None,
                            calls_so_far=usage["model_calls"],
                        )
                        for tc in m.tool_calls:
                            log.info(
                                "run %s tool_call %s(%s)", run.id, tc["name"], _preview(tc["args"])
                            )
                            seq = await self._record(
                                run,
                                seq,
                                "tool_call",
                                {"id": tc["id"], "name": tc["name"], "args": tc["args"]},
                            )
                            await activity.record(
                                self.s,
                                "run.tool_call",
                                level="debug",
                                thread_id=run.thread_id,
                                actor_id=run.actor_id,
                                run_id=run.id,
                                summary=f"{tc['name']}({activity.preview(tc['args'], 200)})",
                                name=tc["name"],
                                args=activity.preview(tc["args"]),
                            )
                        if not m.tool_calls:
                            # The turn that ends the run is the reply, even when it is empty: an earlier
                            # "Let me check X" written next to a tool call is not an answer.
                            final_text = _text(m)
                            meta = m.response_metadata or {}
                            progress.stop_reason = str(meta.get("finish_reason") or meta.get("stop_reason") or "")
                        if _text(m):
                            final_text = _text(m)
                            report = bool(m.tool_calls) and len(final_text.strip()) >= REPORT_MIN_CHARS
                            if report:
                                progress.reports.append(final_text.strip())
                            seq = await self._record(run, seq, "text", {"content": final_text, "report": report})
        return final_text, interrupt, seq, usage

    async def execute(self, run_id: str, resume: Command | None = None) -> None:
        """Run (or resume) one run.  However it leaves -- finished, failed, cancelled at any
        await, or bailing out early -- a run that is not parked on a human gets its workspace
        snapshot finished, so its window never stays open (runtime/snapshot.py)."""
        try:
            await self._execute(run_id, resume)
        except BaseException:
            self.snapshot_run_ended(run_id)
            raise
        if run_id in self._snapshot_before:
            async with self.s.session_factory() as session:
                run = await session.get(Run, run_id)
                parked = run is not None and run.status == "waiting_human"
            if not parked:
                self.snapshot_run_ended(run_id)

    async def _execute(self, run_id: str, resume: Command | None = None) -> None:
        async with self.s.session_factory() as session:
            run = await session.get(Run, run_id)
            if run is None or run.status not in ("queued", "waiting_human"):
                return
            bot = await session.get(Actor, run.actor_id)
            thread = await session.get(Thread, run.thread_id)
        if thread is None or thread.deleted_at is not None:
            # Picked up in the window between the thread's delete closing its work and this run starting.
            await self._set_status(run.id, "cancelled", error="thread was deleted")
            await self._drop_checkpoint(run.id)
            return
        await self._set_status(run.id, "running")
        seq = await self._next_seq(run.id)
        if resume is not None:
            seq = await self._record(
                run, seq, "resumed", {"value": getattr(resume, "resume", None)}
            )
            if (run.interrupt or {}).get("id"):     # a turn can ask several questions: say which one this answers
                resume = Command(resume={run.interrupt["id"]: resume.resume})
        # Pin the id of the trace's root run instead of reading one back afterwards: under LangGraph's
        # streaming the runs collect_runs() hands back each look like roots in memory (their parent is
        # only established server-side from dotted_order), so the first one is a nested ChatOpenAI call
        # and linking it drops the reader into the middle of the trace.
        trace_id = uuid.uuid4()
        config = {
            "configurable": {"thread_id": run.id},
            "metadata": {"bot": bot.handle, "thread_id": thread.id, "run_id": run.id},
            "run_name": f"bot:{bot.handle}",
            "run_id": trace_id,
        }
        started = time.monotonic()
        progress, hop = RunProgress(), 0
        if resume is not None:
            # A run paused on ask_human resumes in a fresh _stream; reports from before the pause belong
            # in its reply too.
            progress.reports = await self._reports_so_far(run.id)
        try:
            system_prompt, inputs, hop = await self._prepare(bot, thread, run, progress)
            workspace_root = thread_workspace_root(
                self.s.settings.workspace_root, thread.working_directory
            )
            await self._snapshot_capture_before(run.id, thread)
            eff_provider, eff_model = effective_bot_profile(bot.bot, self.s.settings)
            triggers = await self._run_turn_triggers(eff_provider, eff_model, system_prompt)
            log.info(
                "run %s started: bot=@%s thread=%s hop=%d resume=%s working_directory=%s tool_root=%s model=%s/%s tools=%s",
                run.id,
                bot.handle,
                thread.id,
                hop,
                resume is not None,
                thread.working_directory or ".",
                workspace_root,
                eff_provider,
                eff_model,
                ",".join(
                    [
                        *bot.bot.tool_names,
                        *(
                            t.get("name") or t["type"]
                            for t in builtin_tools(bot.bot, self.s.settings)
                        ),
                    ]
                )
                or "-",
            )
            # The text, not the message: its repr escapes every newline and backslash of the prompt.
            log.debug("run %s system prompt:\n%s", run.id, _text(system_prompt))
            await activity.record(
                self.s,
                "run.started",
                thread_id=thread.id,
                actor_id=bot.id,
                run_id=run.id,
                summary=f"@{bot.handle} run started (hop {hop}, {eff_provider}/{eff_model})"
                + (" resuming" if resume is not None else ""),
                hop=hop,
                resume=resume is not None,
                provider=eff_provider,
                model=eff_model,
                working_directory=thread.working_directory or ".",
                tool_root=str(workspace_root),
                tools=list(bot.bot.tool_names),
                history_messages=len(inputs.get("messages", [])),
                model_call_limit=self.model_call_limit(bot),
            )
            cli = adapter_for(bot.bot.provider)
            if cli is not None:
                # The turn runs in a coding agent CLI instead of create_agent (runtime/cli_agents).
                await execute_cli_turn(
                    self, cli, bot, thread, run, seq, system_prompt, inputs["messages"],
                    workspace_root, hop, progress, started,
                )
                if progress.summary_update and default_provider(self.s.settings) is not None:
                    progress.summary_update.schedule(self.s, bot)
                return
            ctx = RunContext(
                bot.id,
                bot.handle,
                bot.name,
                thread.id,
                run.id,
                workspace_root,
                self.s,
                thread.working_directory,
                hop,
                tool_output_cap=self.s.settings.tool_output_cap,
                shell_output_cap=self.s.settings.shell_output_cap,
                shell_user=self.s.settings.shell_user,
                shell_containers=self.s.shell_containers,
            )
            agent = self._build_agent(bot, system_prompt, triggers)
            # The model-call limit is the real cap; the graph's recursion limit only has to be high enough
            # that the limit middleware ends the run first, and is derived from the graph so adding a
            # middleware hook (each is a node every turn traverses) can never make it the binding limit.
            config["recursion_limit"] = self.recursion_limit(agent, bot)
            with collect_runs() as cb:
                final_text, interrupt, seq, usage = await self._stream(
                    agent,
                    resume if resume is not None else inputs,
                    config,
                    ctx,
                    run,
                    seq,
                    progress,
                    self._model_price(bot),
                )
            ls_id = str(trace_id) if cb.traced_runs else None
            usage_line = (
                f"model_calls={usage['model_calls']} prompt_tokens={usage['prompt_tokens']} "
                f"cache_read_tokens={usage['cache_read_tokens']} completion_tokens={usage['completion_tokens']}"
            )
            if interrupt is not None:
                log.info(
                    "run %s waiting_human after %.1fs (%s): %s",
                    run.id,
                    time.monotonic() - started,
                    usage_line,
                    _preview(interrupt),
                )
                run = await self._set_status(
                    run.id, "waiting_human", interrupt=interrupt, langsmith_run_id=ls_id
                ) or run
                delivered = await deliver_question(self.s, run, interrupt)
                if not delivered:
                    # deliver_question only addresses human/external participants. A thread with none
                    # (e.g. a bot-to-bot delegation nobody added the human to) would otherwise leave this
                    # run "waiting_human" forever -- unresumable, and showing the bot as busy everywhere.
                    err = "ask_human has no human or external participant in this thread to ask"
                    log.warning("run %s waiting_human but undeliverable: %s", run.id, err)
                    await self._end_run(run.id, "failed", error=err)
                    await self._record(run, await self._next_seq(run.id), "error", {"error": err})
                    await self._system_message(
                        thread.id, f"@{bot.handle} tried to ask a question, but {err}."
                    )
                    await self._drop_checkpoint(run.id)
                return
            reply = compose_reply(progress.reports, final_text)
            if not reply.strip():
                # An empty last turn (often a reasoning model that spent max_tokens thinking) used to
                # end the run "completed" with nothing in the thread: the user saw no reply at all.
                cut = progress.stop_reason in ("length", "max_tokens")
                reply = "(The model returned an empty reply" + (
                    ": it hit its output token limit." if cut else ".") + " Try again or rephrase.)"
                log.warning("run %s: empty final reply (stop_reason=%s)", run.id, progress.stop_reason or "-")
            if reply.strip():
                async with self.s.session_factory() as session:
                    res = await post_message(
                        self.s,
                        session,
                        thread_id=thread.id,
                        sender=bot,
                        content=reply,
                        mention_text=final_text,
                        hop=hop,
                        run_id=run.id,
                    )
                seq = await self._record(run, seq, "message", {"message_id": res.message.id})
            await self._end_run(run.id, "completed", langsmith_run_id=ls_id)
            if progress.summary_update:
                progress.summary_update.schedule(self.s, bot)
            log.info(
                "run %s completed in %.1fs: reply=%d chars %s langsmith_run_id=%s",
                run.id,
                time.monotonic() - started,
                len(final_text),
                usage_line,
                ls_id,
            )
            if bot.bot.memory_enabled and self.s.reflector is not None:
                # The run is already complete and its reply posted; reflection must never undo that.
                try:
                    state = await agent.aget_state(config)
                    self.s.reflector.schedule(
                        bot, list(state.values.get("messages", [])), thread_id=thread.id
                    )
                except Exception:
                    log.exception("could not schedule memory reflection for run %s", run.id)
            await self._drop_checkpoint(run.id)
        except asyncio.CancelledError:
            log.info("run %s cancelled after %.1fs", run.id, time.monotonic() - started)
            await self._post_interrupted(bot, thread, run, hop, progress)
            await self._end_run(run.id, "cancelled")
            await self._system_message(thread.id, f"@{bot.handle} run was cancelled.")
            await self._drop_checkpoint(run.id)
            raise
        except Exception as e:
            log.exception("run %s failed", run.id)
            err = (str(e) if isinstance(e, CliAgentError) else f"{type(e).__name__}: {e}")[:2000]
            # Status first: the bookkeeping below is best-effort and must never leave the run in "running".
            await self._end_run(run.id, "failed", error=err)
            try:
                # Re-read the sequence: events recorded inside _stream are not visible to `seq` here.
                await self._record(run, await self._next_seq(run.id), "error", {"error": err})
            except Exception:
                log.exception("could not record the error event for run %s", run.id)
            try:
                await self._system_message(thread.id, f"@{bot.handle} failed: {err}")
            except Exception:
                log.exception("could not post the failure notice for run %s", run.id)
            await self._drop_checkpoint(run.id)
