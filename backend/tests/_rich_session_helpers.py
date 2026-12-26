"""Fakes shared by the rich session-integration tests.

Kept as a module (not a fixture) because the two test files exercise different
layers: the managed renderer and the session loop. A session test should only need
to look at the recorded hook calls, not at prompt_toolkit.
"""

from __future__ import annotations

import threading
import time


class RichRecordingUI:
    """A UI implementing the optional rich hooks, recording every call."""

    def __init__(self, lines=(), *, interrupt_after: str | None = None) -> None:
        self.lines = iter(lines)
        self.calls: list[tuple] = []
        self.turn_active_calls: list[bool] = []
        self.closed = False
        self._interrupt_after = interrupt_after
        self._raised = False

    def _record(self, name, *args) -> None:
        self.calls.append((name,) + args)

    def start(self, thread_id, title=""):
        self._record("start", thread_id, title)

    def splash(self):
        self._record("splash")

    def finish(self, message):
        self._record("finish", message)

    def info(self, text):
        self._record("info", text)

    def user(self, text):
        self._record("user", text)

    def bot_started(self, handle):
        self._record("bot_started", handle)

    def reply_delta(self, text):
        self._record("reply_delta", text)

    def end_reply(self):
        self._record("end_reply")

    def message(self, m):
        self._record("message", m.get("id"))

    def ask(self, label):
        if self._interrupt_after == "turn" and not self._raised:
            # Simulate the managed renderer's "Ctrl-C while watching" result: the
            # watch raises KeyboardInterrupt, and the next prompt works again.
            self._raised = True
            raise KeyboardInterrupt
        try:
            return next(self.lines)
        except StopIteration:
            raise EOFError from None

    def thread_state(self, detail):
        self._record("thread_state", detail.get("id"), detail.get("title"))

    def usage(self, usage):
        self._record("usage", usage)

    def connection(self, connected):
        self._record("connection", connected)

    def activity(self, activity):
        self._record("activity", activity.kind)

    def run_started(self, run_id, handle):
        self._record("run_started", run_id, handle)

    def run_delta(self, run_id, text):
        self._record("run_delta", run_id, text)

    def run_finished(self, run_id, status=None):
        self._record("run_finished", run_id, status)

    def run_tool(self, run_id, name, args=None, *, tool_call_id=None, status="running", content=""):
        self._record("run_tool", run_id, name, tool_call_id, status, content)

    def turn_active(self, active):
        self.turn_active_calls.append(active)
        self._record("turn_active", active)

    def thread_title(self, title):
        self._record("thread_title", title)

    def close(self):
        self.closed = True
        self._record("close")

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


class RichFakeClient:
    """A fake OpenBot client covering the rich session's read paths.

    ``details`` is consulted in order; the last value is sticky. The stream can
    be reconnected: each connection yields the configured events once, then
    blocks briefly, which gives the pump a reason to emit a reconnect.
    """

    def __init__(self, events=(), *, details=(), reconnects: bool = False) -> None:
        self.events = list(events)
        self.details = list(details)
        self.reconnects = reconnects
        self.thread_fetches = 0
        self.usage_fetches = 0
        self.streams = 0
        self.sent: list[str] = []
        self.resumed: list[tuple[str, dict]] = []
        self._sent = threading.Event()

    def list_bots(self):
        return [{"id": "a1", "handle": "gauss", "name": "Gauss", "enabled": True, "active": True}]

    def get_thread(self, thread_id, limit=50):
        self.thread_fetches += 1
        if not self.details:
            return {
                "id": thread_id,
                "title": "Rich thread",
                "messages": [
                    {"id": "h1", "sender_kind": "human", "sender_name": "you", "content": "earlier"}
                ],
                "participants": [],
                "runs": [],
                "waiters": [],
                "working_directory": "/tmp/work",
            }
        index = min(self.thread_fetches - 1, len(self.details) - 1)
        return self.details[index]

    def get_thread_usage(self, thread_id):
        self.usage_fetches += 1
        return {
            "model_calls": self.usage_fetches,
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "cost_usd": 0.25,
        }

    def send_message(self, thread_id, content, to=None, sender=None):
        self.sent.append(content)
        self._sent.set()
        return {"message": {"id": "m1"}, "addressed": ["gauss"], "unaddressed": False}

    def get_run(self, run_id):
        return {"id": run_id, "status": "completed", "interrupt": None}

    def resume_run(self, run_id, *, answer=None, decisions=None, interrupt_id=None):
        body = {}
        if answer is not None:
            body["answer"] = answer
        if decisions:
            body["decisions"] = decisions
        self.resumed.append((run_id, body))
        return {"id": run_id, "status": "running"}

    def stream_events(self, thread_id=None):
        self.streams += 1
        self._sent.wait(2.0)
        yield from self.events
        if self.reconnects:
            # Look like a dropped SSE connection to the pump. The session should
            # re-open the stream and report a connected/disconnected transition.
            time.sleep(0.01)
            return
        time.sleep(2.0)
        yield from ()


def turn_events(*, run_id="r1", actor_id="a1", delta="hello") -> list[dict]:
    return [
        {"event": "run.updated", "data": {"id": run_id, "status": "running", "actor_id": actor_id}},
        {
            "event": "run.event",
            "data": {
                "run_id": run_id,
                "type": "text_delta",
                "payload": {"delta": delta},
            },
        },
        {"event": "run.updated", "data": {"id": run_id, "status": "completed", "actor_id": actor_id}},
    ]