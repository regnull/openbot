"""Thread-level display state shared by the terminal renderers.

The Electron thread screen's header and status affordances are driven by a
couple of small, pure projections:

* ``ThreadPage.tsx`` derives the header's participant list, ``cwd``, default
  bot and the four usage counters (``calls``, ``tokens in``, ``tokens out``,
  ``cost``) from ``GET /threads/{id}`` + ``GET /threads/{id}/usage``.
* ``MessageList.tsx`` treats ``queued``/``running``/``waiting_human`` as open
  runs and renders a busy row for one that has no content yet.
* ``BotBusyIndicator`` / ``RunCard`` name the bot and its state while a reply
  is in flight.

This module mirrors exactly those semantics with values the CLI can actually
fetch through the existing REST API. Nothing is fabricated: a value that is
not available (usage for a thread that has never run, an unknown cwd) is
represented by ``None`` and rendered as the UI renders it — absent, or ``—``
while loading — never as a plausible-looking zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: The open states, matching ``ACTIVE`` in MessageList.tsx and
#: ``OPEN_RUN_STATUSES`` in threadState.ts.
OPEN_RUN_STATUSES = frozenset({"queued", "running", "waiting_human"})


@dataclass(frozen=True)
class Participant:
    """One row of the thread's participant list (``ParticipantOut``)."""

    actor_id: str
    kind: str
    handle: str
    name: str

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> Participant:
        return cls(
            actor_id=str(data.get("actor_id", "")),
            kind=str(data.get("kind", "")),
            handle=str(data.get("handle", "")),
            name=str(data.get("name", "")),
        )


@dataclass
class HeaderState:
    """The information the Electron sticky header shows.

    ``participant_list`` mirrors ``participantList`` (``@handle`` joined by
    spaces, or "No participants yet"). ``cwd`` mirrors ``working_directory ??
    "."``. The usage counters are ``None`` until loaded, matching the odometers'
    ``loading`` state, and remain ``None`` when the server has no usage for the
    thread; a real zero is only shown when the endpoint reports one.
    """

    thread_id: str = ""
    title: str = ""
    participants: list[Participant] = field(default_factory=list)
    default_bot_handle: str | None = None
    working_directory: str | None = None
    usage: dict[str, int | float] | None = None
    usage_loaded: bool = False
    connected: bool = True

    @classmethod
    def from_detail(cls, thread_id: str, detail: dict[str, Any]) -> HeaderState:
        return cls(
            thread_id=thread_id,
            title=str(detail.get("title") or ""),
            participants=[
                Participant.from_payload(p)
                for p in detail.get("participants", [])
                if isinstance(p, dict)
            ],
            default_bot_handle=detail.get("default_bot_handle") or None,
            working_directory=detail.get("working_directory") or None,
        )

    @property
    def display_title(self) -> str:
        return self.title or "Untitled thread"

    @property
    def participant_list(self) -> str:
        return " ".join(f"@{p.handle}" for p in self.participants if p.handle) or "No participants yet"

    @property
    def cwd(self) -> str:
        return self.working_directory or "."

    def usage_value(self, key: str) -> int | float | None:
        """A usage counter, or ``None`` when it is not available yet."""
        if not self.usage_loaded or self.usage is None:
            return None
        value = self.usage.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value


@dataclass
class Activity:
    """The current state of the conversation, for the always-visible footer.

    ``kind`` is the semantic state (Electron's ``openRuns`` + the waiting
    indicator + the composer state), and the other fields are the facts the UI
    shows for it. The text is rendered by the UI layer so it can be truncated
    to the terminal width.
    """

    kind: str = "ready"  # ready | sending | waiting | responding | approval | interrupted | error
    bot: str | None = None
    detail: str = ""
    tool: str | None = None
    error: str | None = None

    @classmethod
    def ready(cls, *, detail: str = "") -> Activity:
        return cls(kind="ready", detail=detail)

    @classmethod
    def sending(cls) -> Activity:
        return cls(kind="sending", detail="sending message")

    @classmethod
    def waiting(cls, bot: str | None = None) -> Activity:
        return cls(kind="waiting", bot=bot, detail=f"@{bot} is thinking" if bot else "waiting for a bot")

    @classmethod
    def responding(cls, bot: str | None = None, *, tool: str | None = None) -> Activity:
        if tool:
            detail = f"@{bot} is using {tool}" if bot else f"using {tool}"
            return cls(kind="responding", bot=bot, tool=tool, detail=detail)
        return cls(kind="responding", bot=bot, detail=f"@{bot} is responding" if bot else "bot is responding")

    @classmethod
    def approval(cls, bot: str | None, what: str) -> Activity:
        return cls(kind="approval", bot=bot, detail=what)

    @classmethod
    def interrupted(cls, bot: str | None = None) -> Activity:
        return cls(kind="interrupted", bot=bot, detail=f"paused waiting for @{bot}" if bot else "paused")

    @classmethod
    def failed(cls, message: str) -> Activity:
        return cls(kind="error", error=message, detail=message)


@dataclass
class FooterStatus:
    """Everything the footer renders, as one value (easy to snapshot/test)."""

    activity: Activity = field(default_factory=Activity.ready)
    thread_id: str = ""
    connected: bool = True
    hint: str = ""

    @property
    def text(self) -> str:
        """The one-line status text, without width truncation."""
        left = self.activity.detail or self.activity.kind
        parts = [left]
        if self.thread_id:
            parts.append(f"thread {self.thread_id}")
        if not self.connected:
            parts.append("disconnected")
        if self.hint:
            parts.append(self.hint)
        return " · ".join(parts)


def bot_label(handle: str | None) -> str:
    """``@handle`` for a known bot; an honest generic label when unknown."""
    return f"@{handle}" if handle else "bot"


def usage_refresh_reason(event: str, data: dict[str, Any]) -> bool:
    """True when the footer/header usage counters should be refetched.

    Mirrors ``ThreadPage``'s SSE hook: usage is written when a run leaves
    ``running``, plus every ``run.updated`` (which covers reconnects).
    """
    if event == "run.updated":
        return True
    if event == "message.created":
        return True
    if event == "waiters.updated":
        return False
    return data.get("status") == "running" if isinstance(data, dict) else False