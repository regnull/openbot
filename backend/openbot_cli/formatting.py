"""Human-readable rendering helpers for OpenBot API payloads.

Pure functions: no I/O, no terminal side effects beyond what the caller prints.
Keeping them separate makes them trivially unit-testable without a server.
"""

from __future__ import annotations

from datetime import UTC, datetime


def format_ts(value: str | None) -> str:
    """Render an ISO timestamp in the local timezone, or a dash when missing."""
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, OSError):
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def format_message(m: dict) -> str:
    """Render one thread message as ``[time] sender → @mentions`` + body."""
    sender = m.get("sender_name") or m.get("sender_actor_id", "?")
    ts = format_ts(m.get("created_at"))
    content = m.get("content", "")
    header = f"[{ts}] {sender}"
    if m.get("mentions"):
        header += " → " + " ".join(f"@{h}" for h in m["mentions"])
    if len(content) > 500:
        content = content[:500] + f"\n... [{len(content) - 500} more chars]"
    return f"{header}:\n{content}"
