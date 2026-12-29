"""What Telegram, Slack and Discord chats share: which events go out as text, and what a reply means.

A bot that stops for a person can be answered from the chat when it asked a question: the next message
is the answer. Approvals are only announced there; giving one stays in the OpenBot app.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openbot.db.models import Actor, Run, Thread
from openbot.runtime.actors import NotWaiting
from openbot.runtime.delivery import answer_run, post_message
from openbot.services import Services

STILL_WAITING = "I'm still waiting for an approval in the OpenBot app. I'll read your message after that."


def outgoing_text(event: dict) -> str | None:
    """The text a bus event sends to the chat: a bot's message, or what it just stopped to ask."""
    data = event.get("data") or {}
    if event.get("event") == "message.created":
        return data.get("content") if data.get("sender_kind") == "bot" else None
    interrupt = data.get("interrupt") or {}
    if event.get("event") != "run.updated" or data.get("status") != "waiting_human" or interrupt.get("answered"):
        return None
    if interrupt.get("kind") == "question":
        return interrupt.get("question")
    tools = ", ".join(dict.fromkeys(a["name"] for a in interrupt.get("actions", [])))
    return f"I need approval to use {tools} before I can continue. It has to be given in the OpenBot app."


def split_text(text: str, limit: int) -> list[str]:
    """Split a reply into messages of at most `limit` characters, at a line break or else a space if there is one."""
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 1, limit + 1), 0) or max(text.rfind(" ", 1, limit + 1), 0)
        parts.append(text[:cut or limit])
        text = text[cut + 1 if cut else limit:]
    return [part for part in [*parts, text] if part.strip()]    # the chat apps refuse a blank message


async def receive_text(services: Services, session: AsyncSession, thread: Thread, sender: Actor, text: str) -> str | None:
    """Take a chat message as the answer to the thread's oldest open question, or post it if there is
    none. Returns text to send back right away, if any."""
    runs = (await session.execute(select(Run).where(Run.thread_id == thread.id, Run.status == "waiting_human")
                                  .order_by(Run.created_at))).scalars().all()
    waiting = [r for r in runs if not r.interrupt.get("answered")]
    question = next((r for r in waiting if r.interrupt["kind"] == "question"), None)
    if question is not None:
        try:
            await answer_run(services, session, question, text, sender)
            return None
        except NotWaiting:
            pass    # answered in the app meanwhile: this is an ordinary message
    needs_approval = {r.actor_id for r in waiting if r.interrupt["kind"] == "approval"}
    posted = await post_message(services, session, thread_id=thread.id, sender=sender, content=text, to_handles=[])
    return STILL_WAITING if needs_approval & {bot.id for bot in posted.addressed} else None
