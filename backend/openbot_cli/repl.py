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
from collections.abc import Callable
from typing import Any

from openbot_cli.client import OpenBotClient, OpenBotClientError
from openbot_cli.ui import UI, PlainUI

# Run statuses that mean "a bot is still working on this thread" (frontend
# src/lib/threadState.ts OPEN_RUN_STATUSES).
OPEN_RUN_STATUSES = frozenset({"queued", "running", "waiting_human"})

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

    def __init__(self, client: OpenBotClient, thread_id: str) -> None:
        self._client = client
        self._thread_id = thread_id
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._drain, name="openbot-cli-sse", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _drain(self) -> None:
        try:
            for item in self._client.stream_events(thread_id=self._thread_id):
                if self._stop.is_set():
                    return
                self.queue.put(item)
        except (OpenBotClientError, OSError):
            # The stream dropped; the reconcile pass will pick up the final state.
            return
        except Exception:  # noqa: BLE001 - a background reader must never kill the session
            return


class TurnState:
    """What the client knows about a thread's live work, reduced from bus events."""

    def __init__(
        self,
        client: OpenBotClient,
        ui: UI,
        *,
        handles: dict[str, str] | None = None,
    ) -> None:
        self.client = client
        self.ui = ui
        self.open_runs: dict[str, dict[str, Any]] = {}
        self.waiters: list[dict[str, Any]] = []
        self.seen_messages: set[str] = set()
        self.streaming_run: str | None = None
        # Set once any run/waiting bot has been seen this turn; distinguishes "no bot
        # ever picked the message up" from "a bot ran and finished".
        self.ever_active = False
        # Maps an actor id to its bot handle, so a run can be announced by name.
        self.handles = handles or {}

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

    # The splash runs once, before the banner: the TUI clears the screen and draws a
    # random art, the plain renderer does nothing. The loop does not care which — it just
    # calls the protocol method, so there is no `isatty` or flag branch here.
    ui.splash()
    ui.start(thread_id, title)
    handles = _fetch_handles(client, ui)

    state = TurnState(client, ui, handles=handles)
    # The stream is opened once for the whole session, before the first message, so a
    # run started by that message cannot begin before we are listening (published
    # events are not replayed). One long-lived reader is also cheaper than reconnecting
    # for every turn.
    pump = _EventPump(client, thread_id)
    pump.start()
    try:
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

            # Anything the pump has already queued (the previous turn's tail) is
            # drained first, so this turn starts from a clean baseline.
            _drain_queued(state, pump)
            try:
                result = client.send_message(thread_id, text)
            except OpenBotClientError as e:
                ui.info(f"Could not send message: {e}")
                continue
            ui.user(text)
            sent_id = (result.get("message") or {}).get("id")
            if sent_id:
                state.seen_messages.add(sent_id)  # its echo on the stream is not news
            if result.get("unaddressed"):
                # The server already knows no bot was addressed, so no run can start and
                # there is nothing to wait for — say so and return the prompt at once.
                ui.info("(no bot was addressed — mention one with @handle)")
                continue
            if not result.get("addressed"):
                # An unknown or disabled @handle: also nothing to wait for.
                ui.info("(no bot received this — /bots lists the ones on this server)")
                continue
            try:
                _run_turn(client, thread_id, state, pump,
                          quiet_grace=quiet_grace, reconcile_seconds=reconcile_seconds,
                          start_timeout=start_timeout)
            except KeyboardInterrupt:
                ui.end_reply()
                ui.info("\nStopped watching; the bots keep working in this thread.")
    finally:
        pump.stop()


def _drain_queued(state: TurnState, pump: _EventPump) -> None:
    while True:
        try:
            item = pump.queue.get_nowait()
        except queue.Empty:
            return
        _handle_event(state, item)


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
        state.seed(client.get_thread(thread_id))
    except OpenBotClientError as e:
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

    if event == "message.created":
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
    elif event == "waiters.updated":
        state.waiters = list(data.get("waiters") or [])
        if state.waiters:
            state.ever_active = True


def _handle_run_updated(state: TurnState, run: dict[str, Any]) -> None:
    run_id = run.get("id")
    if not run_id:
        return
    status = run.get("status")
    state.ever_active = True
    if status in OPEN_RUN_STATUSES:
        if run_id not in state.open_runs:
            # First time this run is seen open: name the bot that picked the message up.
            state.ui.bot_started(state.handle_for(run))
        state.open_runs[run_id] = run
    else:
        state.open_runs.pop(run_id, None)
        if state.streaming_run == run_id:
            state.streaming_run = None
    interrupt = run.get("interrupt") or {}
    if status == "waiting_human" and interrupt and not interrupt.get("answered"):
        _answer_interrupt(state, run)


def _handle_run_event(state: TurnState, data: dict[str, Any]) -> None:
    if data.get("type") != "text_delta":
        return
    delta = (data.get("payload") or {}).get("delta")
    if not delta:
        return
    state.streaming_run = data.get("run_id")
    state.ui.reply_delta(str(delta))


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
        _resume(state, run["id"], {"answer": answer})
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
    _resume(state, run["id"], {"decisions": decisions})


def _resume(state: TurnState, run_id: str, body: dict[str, Any]) -> None:
    try:
        state.client.resume_run(run_id, **body)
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
