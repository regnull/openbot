"""Session-level tests for the rich renderer's optional hooks.

The renderer tests prove the managed screen paints correctly. These tests prove
the session feeds it the right facts: initial hydration, per-turn detail, live
title/run/tool updates, usage refreshes, connection transitions, and the turn-active
window that decides what Ctrl-C means. Plain/inline renderers do not implement the
rich hooks and keep their original single-stream behaviour.
"""

from __future__ import annotations

import threading
import time

from openbot_cli.repl import (
    TurnState,
    _EventPump,
    _handle_connection,
    _seed_rich_state,
    run_session,
)
from tests._rich_session_helpers import RichFakeClient, RichRecordingUI, turn_events


def test_rich_session_hydrates_header_usage_and_closes_without_parting_on_exit():
    detail = {
        "id": "t1",
        "title": "Renamed thread",
        "messages": [
            {"id": "h1", "sender_kind": "human", "sender_name": "you", "content": "earlier"}
        ],
        "participants": [
            {"handle": "gauss", "actor_id": "a1", "kind": "bot", "name": "Gauss"}
        ],
        "runs": [],
        "waiters": [],
        "working_directory": "/tmp/work",
    }
    client = RichFakeClient(details=[detail])
    ui = RichRecordingUI(["/exit"])

    code = run_session(client, "t1", title="Old title", ui=ui, quiet_grace=0.01)

    assert code == 0
    assert ui.names()[:3] == ["splash", "start", "thread_state"]
    assert ("thread_state", "t1", "Renamed thread") in ui.calls
    usage = next(call[1] for call in ui.calls if call[0] == "usage")
    assert usage == {"model_calls": 1, "prompt_tokens": 10, "completion_tokens": 4, "cost_usd": 0.25}
    assert client.thread_fetches == 1
    assert client.usage_fetches == 1
    assert not any(call[0] == "run_started" for call in ui.calls)  # no open runs
    assert ui.closed is True
    assert "close" in ui.names()
    # /exit is intentionally silent; EOF is the path that prints the parting line.
    assert "finish" not in ui.names()


def test_rich_session_routes_title_runs_deltas_tools_and_usage():
    events = [
        {"event": "thread.updated", "data": {"id": "t1", "title": "Renamed live"}},
        *turn_events(delta="hello "),
        {
            "event": "run.event",
            "data": {
                "run_id": "r1",
                "type": "tool_call",
                "payload": {"id": "c1", "name": "run_shell", "args": {"command": "ls"}},
            },
        },
        {
            "event": "run.event",
            "data": {
                "run_id": "r1",
                "type": "tool_result",
                "payload": {
                    "tool_call_id": "c1",
                    "name": "run_shell",
                    "status": "success",
                    "content": "ok",
                },
            },
        },
        {"event": "run.updated", "data": {"id": "r1", "status": "completed", "actor_id": "a1"}},
    ]
    client = RichFakeClient(events=events)
    ui = RichRecordingUI(["@gauss go", "/exit"])

    code = run_session(
        client,
        "t1",
        ui=ui,
        quiet_grace=0.02,
        reconcile_seconds=0.2,
        start_timeout=0.5,
    )

    assert code == 0
    assert ("thread_title", "Renamed live") in ui.calls
    assert ("run_started", "r1", "gauss") in ui.calls
    assert ("run_delta", "r1", "hello ") in ui.calls
    assert ("run_tool", "r1", "run_shell", "c1", "running", "") in ui.calls
    assert ("run_tool", "r1", "run_shell", "c1", "success", "ok") in ui.calls
    assert ("run_finished", "r1", "completed") in ui.calls
    assert ("user", "@gauss go") in ui.calls
    assert ("activity", "sending") in ui.calls
    assert ("activity", "waiting") in ui.calls
    assert ("activity", "ready") in ui.calls
    assert ui.turn_active_calls == [True, False]
    # Initial hydration plus the per-turn baseline both reach the renderer.
    assert [call for call in ui.calls if call[0] == "thread_state"] == [
        ("thread_state", "t1", "Rich thread"),
        ("thread_state", "t1", "Rich thread"),
        ("thread_state", "t1", "Rich thread"),
    ]
    assert client.thread_fetches == 3
    assert client.usage_fetches >= 2


def test_plain_session_never_calls_rich_state_fetches():
    """The optional hooks are capability-gated, not a new protocol requirement."""

    class PlainOnlyUI(RichRecordingUI):
        thread_state = None  # type: ignore[assignment]
        usage = None  # type: ignore[assignment]
        connection = None  # type: ignore[assignment]
        activity = None  # type: ignore[assignment]
        run_started = None  # type: ignore[assignment]
        run_delta = None  # type: ignore[assignment]
        run_finished = None  # type: ignore[assignment]
        run_tool = None  # type: ignore[assignment]
        thread_title = None  # type: ignore[assignment]
        turn_active = None  # type: ignore[assignment]
        close = None  # type: ignore[assignment]

    client = RichFakeClient(events=turn_events())
    ui = PlainOnlyUI(["@gauss hi", "/exit"])
    code = run_session(client, "t1", ui=ui, quiet_grace=0.02, start_timeout=0.5)

    assert code == 0
    # No rich state seed, no usage call, and the original one-shot stream.
    assert client.thread_fetches == 1  # only the turn's own baseline
    assert client.usage_fetches == 0
    assert client.streams == 1
    assert "thread_state" not in ui.names()
    assert ("bot_started", "gauss") in ui.calls
    assert ("reply_delta", "hello") in ui.calls


def test_connection_callback_is_rich_only_and_reconnect_rehydrates(monkeypatch):
    """The pump reports transitions only for rich UIs; reconnect re-reads state."""
    state_client = RichFakeClient()
    ui = RichRecordingUI([])
    state = TurnState(state_client, ui, thread_id="t1")

    _handle_connection(state, False)
    _handle_connection(state, True)

    assert ("connection", False) in ui.calls
    assert ("connection", True) in ui.calls
    # Only the connected transition re-runs hydration; the disconnected signal
    # just changes the footer, because the state fetched while down may be stale.
    assert [call for call in ui.calls if call[0] == "thread_state"] == [
        ("thread_state", "t1", "Rich thread")
    ]
    assert [call[1]["model_calls"] for call in ui.calls if call[0] == "usage"] == [1]

    seen: list[bool] = []
    wake = threading.Event()

    class _Stream:
        def stream_events(self, thread_id=None):
            wake.set()
            yield from ()

    def _on_connection(connected: bool) -> None:
        seen.append(connected)
        if len(seen) >= 2:
            wake.set()

    pump = _EventPump(
        _Stream(),  # type: ignore[arg-type]
        "t1",
        on_connection=_on_connection,
        reconnect_seconds=0.01,
    )
    pump.start()
    assert wake.wait(1.0)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not (True in seen and False in seen):
        time.sleep(0.005)
    pump.stop()
    assert True in seen
    assert False in seen


def test_ctrl_c_stops_watching_without_poisoning_the_next_prompt(monkeypatch):
    """A turn interrupted by Ctrl-C returns to a working prompt.

    The managed renderer raises KeyboardInterrupt into the watch loop only after
    Ctrl-C; the session must catch it, clear turn-active, and let the next ask()
    proceed normally. Type-ahead already queued must stay ahead of later input.
    """

    from openbot_cli import repl

    def _stop_watching(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(repl, "_run_turn", _stop_watching)

    client = RichFakeClient(events=[])
    ui = RichRecordingUI(["@gauss go", "/exit"])
    code = run_session(client, "t1", ui=ui, quiet_grace=0.01, start_timeout=0.5)

    assert code == 0
    assert ("info", "\nStopped watching; the bots keep working in this thread.") in ui.calls
    assert ("activity", "interrupted") in ui.calls
    assert ui.turn_active_calls == [True, False]
    assert client.sent == ["@gauss go"]
    assert "finish" not in ui.names()  # the next prompt accepted /exit normally
    assert "close" in ui.names()


def test_reconnect_hydration_adopts_open_runs_without_fabricating_messages():
    """A reconnect snapshot must reattach the renderer to runs still in flight."""
    detail = {
        "id": "t1",
        "title": "Rich thread",
        "messages": [],
        "participants": [{"actor_id": "a1", "handle": "gauss", "kind": "bot", "name": "Gauss"}],
        "runs": [
            {
                "id": "r-open",
                "actor_id": "a1",
                "status": "waiting_human",
                "interrupt": None,
            }
        ],
        "waiters": [],
    }
    client = RichFakeClient(details=[detail])
    ui = RichRecordingUI([])
    state = TurnState(client, ui, thread_id="t1", handles={"a1": "gauss"})

    _handle_connection(state, True)

    assert ("thread_state", "t1", "Rich thread") in ui.calls
    assert ("run_started", "r-open", "gauss") in ui.calls
    assert ("activity", "interrupted") in ui.calls
    # Hydration adopts the run but never invents streamed/final content.
    assert not any(call[0] in {"run_delta", "message"} for call in ui.calls)
    assert state.open_runs["r-open"]["status"] == "waiting_human"


def test_seed_rich_state_is_a_noop_without_the_rich_hook():
    class BasicUI(RichRecordingUI):
        thread_state = None  # type: ignore[assignment]
        usage = None  # type: ignore[assignment]

    client = RichFakeClient()
    state = TurnState(client, BasicUI([]), thread_id="t1")
    _seed_rich_state(client, state)
    assert client.thread_fetches == 0
    assert client.usage_fetches == 0


def test_plain_ui_has_no_rich_import_or_rich_hook():
    import subprocess
    import sys

    code = (
        "from openbot_cli.ui import PlainUI; "
        "ui = PlainUI(); "
        "print(hasattr(ui, 'thread_state'), hasattr(ui, 'run_delta'))"
    )
    assert subprocess.check_output([sys.executable, "-c", code], text=True).strip() == "False False"