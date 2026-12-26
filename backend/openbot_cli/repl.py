"""The interactive single-thread session loop.

One session = one thread. The user types a message, it is posted to the thread, and
the client then follows the thread's Server-Sent-Events stream until the bots have
gone quiet, printing replies and streamed text as they arrive. That is the same
model the Electron UI uses (post a message, reduce the bus events on top of a
thread fetch), narrowed to one thread and one terminal.

Two deliberate differences from the browser UI, both because a terminal has no
inbox and no second window:

* the thread is never "acked" — there is no inbox badge to keep honest;
* the turn ends when the thread is quiescent (no open runs, no waiting bots), so
  the prompt comes back on its own instead of the user having to guess.

Presentation lives behind :class:`openbot_cli.ui.UI`: this module decides *what*
happens and the renderer decides *how it looks*. By default the session runs the
line-oriented :class:`~openbot_cli.ui.PlainUI`; the CLI swaps in the
``prompt_toolkit``-based :class:`~openbot_cli.ui.TuiUI` when both streams are a
terminal. Keeping the loop renderer-agnostic means the TUI and the fallback cannot
drift, and this file has no ``isatty`` branches in it.

Everything a renderer prints happens on the main thread only; the SSE reader runs on
a background thread and merely enqueues events. That keeps streamed bot text from
interleaving with the prompt.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from openbot_cli.client import OpenBotClient, OpenBotClientError
from openbot_cli.state import Activity, usage_refresh_reason
from openbot_cli.ui import UI, PlainUI

# Run statuses that mean "a bot is still working on this thread" (frontend
# src/lib/threadState.ts OPEN_RUN_STATUSES).
OPEN_RUN_STATUSES = frozenset({"queued", "running", "waiting_human"})

#: Internal pseudo-event used by the SSE pump to tell the main loop that the
#: stream dropped or came back. It shares the queue so connection transitions are
#: handled in order with real server events.
CONNECTION_EVENT = "__openbot_connection__"

# A turn is over once nothing is open and no event has arrived for this long after a
# bot has been seen working. The grace period absorbs the small gap between the last
# event and the run's status update being published.
QUIET_GRACE_SECONDS = 1.5
# How long to wait for a bot to pick up a freshly posted message before giving up and
# returning the prompt. Covers server round-trips; a bot that never replies (nobody
# addressed, or all bots disabled) must not leave the user stuck.
TURN_START_TIMEOUT_SECONDS = 20.0
# How long to block on the event queue before doing a reconcile pass.
POLL_SECONDS = 0.25
# How often to re-fetch the thread while runs are open, to catch a run that ended
# while the stream was down (the UI's `missedRunEnds` reconciliation).
RECONCILE_SECONDS = 3.0

HELP_TEXT = """\
Commands:
  /help          Show this help
  /bots          List the bots available on this server
  /exit          End the session (also: /quit, exit, quit, Ctrl-D)
Anything else is sent to the thread as a message. Address a bot with @handle.
Ctrl-C at the prompt ends the session; Ctrl-C while a bot is replying just stops
watching (the bot keeps working in the thread)."""


class _EventPump:
    """Reads the SSE stream on a background thread and enqueues parsed events.

    A blocking generator cannot be polled with a timeout, and the turn loop needs to
    interleave event handling with periodic reconciliation, so the stream is drained
    here and handed over through a queue.
    """

    def __init__(
        self,
        client: OpenBotClient,
        thread_id: str,
        *,
        on_connection: Callable[[bool], None] | None = None,
        reconnect_seconds: float = 1.0,
    ) -> None:
        self._client = client
        self._thread_id = thread_id
        self._on_connection = on_connection
        self._reconnect_seconds = reconnect_seconds
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._drain, name="openbot-cli-sse", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _emit_connection(self, connected: bool) -> None:
        if self._on_connection is None:
            return
        self._on_connection(connected)
        # The main loop also handles the transition, so a reconnect can re-fetch the
        # thread and usage while a turn is active.
        self.queue.put({"event": CONNECTION_EVENT, "data": {"connected": connected}})

    def _drain(self) -> None:
        while not self._stop.is_set():
            try:
                self._emit_connection(True)
                for item in self._client.stream_events(thread_id=self._thread_id):
                    if self._stop.is_set():
                        return
                    self.queue.put(item)
                if self._stop.is_set():
                    return
                if self._on_connection is None:
                    # Preserve the original one-shot behaviour for the plain/injected
                    # client path; tests and scripts see exactly one stream.
                    return
                self._emit_connection(False)
            except (OpenBotClientError, OSError):
                # The stream dropped; the reconcile pass will pick up the final state.
                if self._on_connection is None:
                    return
                self._emit_connection(False)
            except Exception:  # noqa: BLE001 - a background reader must never kill the session
                if self._on_connection is None:
                    return
                self._emit_connection(False)
            if self._stop.wait(self._reconnect_seconds):
                return


class TurnState:
    """What the client knows about a thread's live work, reduced from bus events."""

    def __init__(
        self,
        client: OpenBotClient,
        ui: UI,
        *,
        handles: dict[str, str] | None = None,
        thread_id: str = "",
    ) -> None:
        self.client = client
        self.ui = ui
        self.thread_id = thread_id
        self.open_runs: dict[str, dict[str, Any]] = {}
        self.waiters: list[dict[str, Any]] = []
        self.seen_messages: set[str] = set()
        self.streaming_run: str | None = None
        # Set once any run/waiting bot has been seen this turn; distinguishes "no bot
        # ever picked the message up" from "a bot ran and finished".
        self.ever_active = False
        # Maps an actor id to its bot handle, so a run can be announced by name.
        self.handles = handles or {}
        # True when the boot hydration read the thread, so the first stream
        # "connected" (which only confirms that same read) can skip a re-fetch.
        self.boot_seeded = False

    def seed(self, detail: dict[str, Any]) -> None:
        """Adopt a thread fetch as the baseline, like the UI's `hydrate`."""
        self.open_runs = {r["id"]: r for r in detail.get("runs", []) if r.get("status") in OPEN_RUN_STATUSES}
        self.waiters = list(detail.get("waiters") or [])
        self.seen_messages.update(m["id"] for m in detail.get("messages", []) if "id" in m)

    @property
    def busy(self) -> bool:
        return bool(self.open_runs or self.waiters)

    def handle_for(self, run: dict[str, Any]) -> str:
        actor_id = run.get("actor_id")
        if actor_id and actor_id in self.handles:
            return self.handles[actor_id]
        return "bot"


def _rich_hook(ui: UI, name: str) -> Callable[..., Any] | None:
    """Return an optional rich renderer hook, or ``None`` when unsupported.

    ``PlainUI``, the inline ``TuiUI``, test fakes, and any third-party renderer keep
    the original protocol; the managed renderer opts into these richer updates.
    """
    hook = getattr(ui, name, None)
    return hook if callable(hook) else None


def _set_activity(ui: UI, activity: Activity) -> None:
    hook = _rich_hook(ui, "activity")
    if hook is not None:
        hook(activity)


@contextmanager
def _watching_turn(ui: UI) -> Iterator[None]:
    """Mark the interval in which Ctrl-C means "stop watching this turn".

    Only the managed renderer implements ``turn_active``; plain/inline/fake UIs
    keep the ordinary SIGINT-like behaviour. The ``finally`` matters: an
    interrupted, failed, or unaddressed turn must not leave the binding thinking
    the next prompt is a turn.
    """
    hook = _rich_hook(ui, "turn_active")
    if hook is not None:
        hook(True)
    try:
        yield
    finally:
        if hook is not None:
            hook(False)


def _refresh_usage(client: OpenBotClient, state: TurnState) -> None:
    hook = _rich_hook(state.ui, "usage")
    if hook is None:
        return
    fetch = getattr(client, "get_thread_usage", None)
    if not callable(fetch):
        return
    try:
        usage = fetch(state.thread_id)
    except (OpenBotClientError, OSError):
        return
    if isinstance(usage, dict):
        hook(usage)


def _seed_thread_state(client: OpenBotClient, state: TurnState) -> None:
    """Re-read the thread detail and feed it to the rich renderer, if any.

    This is the single place that hydrates the persistent header/transcript. Both
    the initial session seed and each turn's baseline use it, so a renamed thread,
    a newly joined participant, or a final message that arrived while the stream
    was between events cannot leave the managed screen stale.
    """
    detail = client.get_thread(state.thread_id)
    if not isinstance(detail, dict):
        return
    state.seed(detail)
    hook = _rich_hook(state.ui, "thread_state")
    if hook is not None:
        hook(detail)
    # Thread detail lists the runs that are *currently open*. Reconnecting does
    # not replay the run events published while the stream was down, so the
    # renderer must learn those runs from the snapshot too — else their next
    # deltas arrive with no bot-owned stream and the footer keeps reporting an
    # idle/disconnected-looking turn. `run_started` is the renderer's idempotent
    # "adopt this run" hook (it does not invent text).
    started = _rich_hook(state.ui, "run_started")
    if started is not None:
        for run in detail.get("runs", []) or []:
            if not isinstance(run, dict):
                continue
            run_id = run.get("id")
            if not run_id:
                continue
            handle = state.handle_for(run)
            started(str(run_id), handle)
            status = run.get("status")
            if status == "waiting_human":
                _set_activity(state.ui, Activity.interrupted(handle))
            elif status == "queued":
                _set_activity(state.ui, Activity.waiting(handle))


def _seed_rich_state(client: OpenBotClient, state: TurnState) -> bool:
    """Hydrate the persistent header/transcript from the existing REST surface.

    Returns whether a hydration actually happened, so the first connection
    transition — which merely confirms the stream the boot seed already read
    from — can be told from a genuine reconnect that may have missed events.
    """
    if _rich_hook(state.ui, "thread_state") is None:
        return False
    try:
        _seed_thread_state(client, state)
    except (OpenBotClientError, OSError):
        return False
    _refresh_usage(client, state)
    return True


def _connection_handler(ui: UI) -> Callable[[bool], None] | None:
    """Only the managed renderer needs live connection transitions."""
    if _rich_hook(ui, "connection") is None:
        return None

    def _changed(connected: bool) -> None:
        hook = _rich_hook(ui, "connection")
        if hook is not None:
            hook(connected)

    return _changed


def _close_ui(ui: UI) -> None:
    hook = _rich_hook(ui, "close")
    if hook is not None:
        hook()


def run_session(
    client: OpenBotClient,
    thread_id: str,
    *,
    title: str = "",
    ui: UI | None = None,
    input_fn: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    quiet_grace: float = QUIET_GRACE_SECONDS,
    reconcile_seconds: float = RECONCILE_SECONDS,
    start_timeout: float = TURN_START_TIMEOUT_SECONDS,
) -> int:
    """Run the interactive loop against one thread; returns a process exit code.

    Pass ``ui`` to choose the renderer; without one, a line-oriented
    :class:`~openbot_cli.ui.PlainUI` is built from ``input_fn``/``output`` (which is
    also what keeps the existing tests driving the plain path).
    """
    if ui is None:
        ui = PlainUI(input_fn=input_fn, output=output)

    # Everything from the first renderer call onward lives inside the try:
    # ``ui.start()`` is what enters the managed alternate screen, so any failure
    # after it — a transport error the client's own mapping does not cover, a
    # decoding surprise — must still reach the finally that closes the screen.
    # On the old inline renderer the same window leaked nothing (start only
    # printed a banner); the managed one would leave the tty stranded.
    pump: _EventPump | None = None
    try:
        # The splash runs once, before the banner: the TUI clears the screen and draws a
        # random art, the plain renderer does nothing. The loop does not care which — it just
        # calls the protocol method, so there is no `isatty` or flag branch here.
        ui.splash()
        ui.start(thread_id, title)
        handles = _fetch_handles(client, ui)

        state = TurnState(client, ui, handles=handles, thread_id=thread_id)
        # Recorded so the first "connected" transition (below) does not re-fetch
        # what this boot seed just read; a later reconnect still re-hydrates.
        state.boot_seeded = _seed_rich_state(client, state)
        # The stream is opened once for the whole session, before the first message, so a
        # run started by that message cannot begin before we are listening (published
        # events are not replayed). One long-lived reader is also cheaper than reconnecting
        # for every turn. With a rich UI the pump also reports connection transitions so the
        # footer can go honest about a dropped stream; the plain path keeps its original
        # single-stream behaviour.
        pump = _EventPump(
            client,
            thread_id,
            on_connection=_connection_handler(ui),
        )
        pump.start()
        while True:
            try:
                line = ui.ask("you> ")
            except EOFError:
                ui.finish("\nEnding session.")
                return 0
            except KeyboardInterrupt:
                ui.finish("\nEnding session.")
                return 0

            text = line.strip()
            if not text:
                continue
            if text in {"/exit", "/quit", "exit", "quit"}:
                return 0
            if text == "/help":
                ui.info(HELP_TEXT)
                continue
            if text == "/bots":
                _print_bots(client, ui)
                continue

            # Tell the renderer that a turn is being watched until this iteration ends.
            # Rich UIs use that to route Ctrl-C to the main-thread interrupt that
            # stops the watch; the prompt path ends the session instead. The
            # interrupt is caught around the WHOLE window below — draining the
            # pump's backlog and posting the message included, not just the
            # watch — because the renderer routes Ctrl-C here for the entire
            # turn-active interval and a stray interrupt must land as
            # "stopped watching", never as a traceback.
            sent = False
            with _watching_turn(ui):
                try:
                    _set_activity(ui, Activity.sending())

                    # Anything the pump has already queued (the previous turn's tail) is
                    # drained first, so this turn starts from a clean baseline.
                    _drain_queued(state, pump)
                    try:
                        result = client.send_message(thread_id, text)
                    except OpenBotClientError as e:
                        ui.info(f"Could not send message: {e}")
                        continue
                    sent = True
                    ui.user(text)
                    sent_id = (result.get("message") or {}).get("id")
                    if sent_id:
                        state.seen_messages.add(sent_id)  # its echo on the stream is not news
                    if result.get("unaddressed"):
                        # The server already knows no bot was addressed, so no run can start and
                        # there is nothing to wait for — say so and return the prompt at once.
                        ui.info("(no bot was addressed — mention one with @handle)")
                        _set_activity(ui, Activity.ready())
                        continue
                    if not result.get("addressed"):
                        # An unknown or disabled @handle: also nothing to wait for.
                        ui.info("(no bot received this — /bots lists the ones on this server)")
                        _set_activity(ui, Activity.ready())
                        continue
                    _run_turn(client, thread_id, state, pump,
                              quiet_grace=quiet_grace, reconcile_seconds=reconcile_seconds,
                              start_timeout=start_timeout)
                except KeyboardInterrupt:
                    ui.end_reply()
                    if sent:
                        ui.info("\nStopped watching; the bots keep working in this thread.")
                        _set_activity(ui, Activity.interrupted())
                    else:
                        # Interrupted before the message was posted (or while it
                        # was in flight): nothing is running to watch, so the
                        # honest state is ready, and the prompt returns.
                        _set_activity(ui, Activity.ready())
    finally:
        # Close the screen before stopping the pump: if an exception escaped
        # before the pump existed, there is nothing to stop, and if the pump is
        # somehow wedged the alternate screen must still come down.
        # /exit returns before finish() (preserving its historical silence), and an
        # unexpected exception must not leave the managed alternate screen running.
        # Plain and inline renderers have no close hook, so this is a no-op for them.
        _close_ui(ui)
        if pump is not None:
            pump.stop()


def _drain_queued(state: TurnState, pump: _EventPump) -> None:
    while True:
        try:
            item = pump.queue.get_nowait()
        except queue.Empty:
            return
        _handle_event(state, item)


def _handle_connection(state: TurnState, connected: bool) -> None:
    hook = _rich_hook(state.ui, "connection")
    if hook is not None:
        hook(connected)
    if connected:
        # A reconnect may have missed message, run, title, and usage transitions.
        # `_seed_rich_state` refreshes usage as part of the same hydration; do not
        # fetch it twice for every connection event. The very first "connected"
        # only confirms the stream the boot seed already read from, so it must
        # not re-fetch: ``run_session`` records that the boot seed happened
        # (``state.boot_seeded``) and this handler consumes that record exactly
        # once. Every later transition is a genuine reconnect and re-hydrates.
        if state.boot_seeded:
            state.boot_seeded = False
            return
        _seed_rich_state(state.client, state)


def _fetch_handles(client: OpenBotClient, ui: UI) -> dict[str, str]:
    """Fetch the bot list once and build an actor-id → handle map.

    Also warns when the server has no bots at all: a silent session that never answers
    is the symptom of pointing at the wrong database.
    """
    try:
        bots = client.list_bots()
    except OpenBotClientError:
        return {}  # a failing server reports itself on the first message
    if not bots:
        ui.info("Warning: this server has no bots, so nobody will answer. Is it using the database you expect?\n")
        return {}
    return {b["id"]: b["handle"] for b in bots if b.get("id") and b.get("handle")}


def _print_bots(client: OpenBotClient, ui: UI) -> None:
    try:
        bots = client.list_bots()
    except OpenBotClientError as e:
        ui.info(f"Could not list bots: {e}")
        return
    if not bots:
        ui.info("No bots on this server.")
        return
    for b in bots:
        state = "active" if b.get("active") else ("disabled" if not b.get("enabled") else "idle")
        ui.info(f"@{b.get('handle')}  {b.get('name', '')}  [{state}]")


def _run_turn(
    client: OpenBotClient,
    thread_id: str,
    state: TurnState,
    pump: _EventPump,
    *,
    quiet_grace: float,
    reconcile_seconds: float,
    start_timeout: float,
) -> None:
    """Follow the thread until the bots are quiet, showing replies as they arrive.

    The turn only ends once a bot has actually been seen working (or the start
    timeout expires). Ending on a mere quiet gap would race the bot: posting returns
    as soon as the message is stored, and the run it wakes may be published a moment
    later.
    """
    ui = state.ui
    try:
        # This fetch is also the turn's baseline; let the rich renderer consume
        # the same detail so its header/transcript cannot drift from the stream.
        _seed_thread_state(client, state)
    except (OpenBotClientError, OSError) as e:
        ui.info(f"Could not read the thread: {e}")
        return

    state.ever_active = False
    last_event = time.monotonic()
    last_reconcile = time.monotonic()
    started = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            quiet = not state.busy and (
                (state.ever_active and now - last_event >= quiet_grace)
                or (not state.ever_active and now - started >= start_timeout)
            )
            if quiet:
                break
            if state.open_runs and now - last_reconcile >= reconcile_seconds:
                last_reconcile = now
                _reconcile(client, thread_id, state)
            try:
                item = pump.queue.get(timeout=POLL_SECONDS)
            except queue.Empty:
                continue
            last_event = time.monotonic()
            _handle_event(state, item)
    finally:
        ui.end_reply()


def _handle_event(state: TurnState, item: dict[str, Any]) -> None:
    event = item.get("event", "message")
    data = item.get("data")
    if not isinstance(data, dict):
        data = {}

    if event == CONNECTION_EVENT:
        _handle_connection(state, bool(data.get("connected")))
    elif event == "message.created":
        mid = data.get("id")
        if mid and mid in state.seen_messages:
            return
        if mid:
            state.seen_messages.add(mid)
        state.ui.message(data)
    elif event == "run.updated":
        _handle_run_updated(state, data)
    elif event == "run.event":
        _handle_run_event(state, data)
    # Match the Electron thread page's invalidation rule: usage is refetched when
    # a run/message changes or a run reports `running`, not on every text delta.
    if usage_refresh_reason(event, data):
        _refresh_usage(state.client, state)
    elif event == "thread.updated":
        title = data.get("title")
        hook = _rich_hook(state.ui, "thread_title")
        if isinstance(title, str) and hook is not None:
            hook(title)
    elif event == "waiters.updated":
        state.waiters = list(data.get("waiters") or [])
        if state.waiters:
            state.ever_active = True
            _set_activity(state.ui, Activity.approval(None, "a bot is waiting for you"))


def _handle_run_updated(state: TurnState, run: dict[str, Any]) -> None:
    run_id = run.get("id")
    if not run_id:
        return
    status = run.get("status")
    state.ever_active = True
    handle = state.handle_for(run)
    started = _rich_hook(state.ui, "run_started")
    finished = _rich_hook(state.ui, "run_finished")
    if status in OPEN_RUN_STATUSES:
        if run_id not in state.open_runs:
            # First time this run is seen open: name the bot that picked the message up.
            # Rich renderers get the run id so concurrent runs cannot share a stream.
            if started is not None:
                started(run_id, handle)
            else:
                state.ui.bot_started(handle)
        state.open_runs[run_id] = run
        if status == "waiting_human":
            _set_activity(state.ui, Activity.interrupted(handle))
        else:
            _set_activity(state.ui, Activity.waiting(handle))
    else:
        state.open_runs.pop(run_id, None)
        if state.streaming_run == run_id:
            state.streaming_run = None
        if finished is not None:
            finished(run_id, status)
        if status == "failed":
            _set_activity(state.ui, Activity.failed("run failed"))
        elif not state.open_runs:
            _set_activity(state.ui, Activity.ready())
    # Ask at most once per question: a parked run stays `waiting_human` until its
    # bot is free, so a repeat event would otherwise prompt for an answer again.
    interrupt = run.get("interrupt") or {}
    if status == "waiting_human" and interrupt and not interrupt.get("answered"):
        _answer_interrupt(state, run)


def _handle_run_event(state: TurnState, data: dict[str, Any]) -> None:
    run_id = data.get("run_id")
    kind = data.get("type")
    payload = data.get("payload") or {}
    if kind == "text_delta":
        delta = payload.get("delta")
        if not delta:
            return
        state.streaming_run = run_id
        rich_delta = _rich_hook(state.ui, "run_delta")
        if rich_delta is not None and run_id:
            rich_delta(run_id, str(delta))
        else:
            state.ui.reply_delta(str(delta))
        return
    if kind == "tool_call":
        hook = _rich_hook(state.ui, "run_tool")
        if hook is not None:
            hook(
                run_id,
                str(payload.get("name") or "tool"),
                payload.get("args"),
                tool_call_id=payload.get("id"),
                status="running",
            )
        return
    if kind == "tool_result":
        hook = _rich_hook(state.ui, "run_tool")
        if hook is not None:
            hook(
                run_id,
                str(payload.get("name") or "tool"),
                tool_call_id=payload.get("tool_call_id"),
                status=str(payload.get("status") or "success"),
                content=str(payload.get("content") or ""),
            )


def _answer_interrupt(state: TurnState, run: dict[str, Any]) -> None:
    """A bot has stopped for a person: ask the question here, like the UI's card."""
    ui = state.ui
    interrupt = run.get("interrupt") or {}
    if interrupt.get("kind") == "question":
        ui.end_reply()
        ui.info(f"\n[bot is waiting] {interrupt.get('question', '')}")
        try:
            answer = ui.ask("answer> ")
        except (EOFError, KeyboardInterrupt):
            ui.info("(no answer given; the bot stays paused)")
            return
        if not answer.strip():
            return
        _resume(state, run, {"answer": answer})
        return
    actions = interrupt.get("actions") or []
    ui.end_reply()
    ui.info(f"\n[bot is waiting for approval of {len(actions)} tool call(s)]")
    for a in actions:
        ui.info(f"  {a.get('name')} {a.get('args')}")
    try:
        reply = ui.ask("approve all? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        ui.info("(no decision given; the bot stays paused)")
        return
    decisions = ["approve" if reply in {"y", "yes"} else "reject"] * len(actions)
    _resume(state, run, {"decisions": decisions})


def _resume(state: TurnState, run: dict[str, Any], body: dict[str, Any]) -> None:
    try:
        state.client.resume_run(run["id"], interrupt_id=run["interrupt"].get("id"), **body)
    except OpenBotClientError as e:
        state.ui.info(f"Could not resume the run: {e}")


def _reconcile(
    client: OpenBotClient,
    thread_id: str,
    state: TurnState,
) -> None:
    """Drop runs that finished while the stream was down.

    ``GET /threads/{id}`` lists every *open* run, so a run we still hold as open that
    the fetch no longer lists has ended; its final state has to be fetched directly
    or the turn would never see the thread go quiet.
    """
    try:
        detail = client.get_thread(thread_id)
    except OpenBotClientError:
        return
    listed = {r["id"] for r in detail.get("runs", [])}
    for run_id in list(state.open_runs):
        if run_id in listed:
            continue
        try:
            final = client.get_run(run_id)
        except OpenBotClientError:
            state.open_runs.pop(run_id, None)
            continue
        _handle_run_updated(state, final)
    state.waiters = list(detail.get("waiters") or [])
