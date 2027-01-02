from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openbot.api.actors import handle_taken
from openbot.api.deps import get_services, get_session
from openbot.api.schemas import (
    MODEL_OPTIONAL,
    BotCatalogEntryOut,
    BotCatalogInstall,
    BotCreate,
    BotInboxItemOut,
    BotOut,
    BotUpdate,
    DirectPost,
    MemoryOut,
    MessageOut,
    PurgeOut,
    ScratchpadOut,
    bot_out,
)
from openbot.api.tool_validation import known_skill_names, known_tool
from openbot.db.models import (
    ACTIVE_RUN_STATUSES,
    ACTIVE_SCHEDULED_STATUSES,
    OPEN_RUN_STATUSES,
    Actor,
    BotProfile,
    BotScratchpad,
    InboxItem,
    Message,
    Run,
    ScheduledMessage,
    Thread,
)
from openbot.runtime import memory
from openbot.runtime.cli_agents import adapter_for
from openbot.runtime.cli_agents.base import settings_error
from openbot.runtime.delivery import create_thread, human_actor, post_message
from openbot.services import Services

router = APIRouter(prefix="/bots", tags=["bots"])
ACTOR_FIELDS = ("handle", "name", "description", "enabled")
USAGE_FIELDS = ("model_calls", "prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "cost_usd")


async def _usage_for(session: AsyncSession, actor_id: str) -> dict[str, int | float]:
    cols = [func.coalesce(func.sum(getattr(Run, field)), 0).label(field) for field in USAGE_FIELDS]
    row = (await session.execute(select(*cols).where(Run.actor_id == actor_id))).one()
    return dict(zip(USAGE_FIELDS, row, strict=True))


def _validate_tools(services: Services, tool_names: list[str], approval_tools: list[str],
                    skill_names: list[str] | None = None) -> None:
    if tool_names:
        unknown = [t for t in tool_names if not known_tool(services, t)]
        if unknown:
            raise HTTPException(422, f"unknown tools: {unknown}")
    extra = [t for t in approval_tools if t not in tool_names]
    if extra:
        raise HTTPException(422, f"approval_tools must be a subset of tool_names: {extra}")
    if skill_names:
        known = known_skill_names(services)
        unknown = [s for s in skill_names if s.lower() not in known]
        if unknown:
            raise HTTPException(422, f"unknown skills: {unknown}")


def _validate_model(provider: str, model: str, model_settings: dict | None = None) -> None:
    if provider not in MODEL_OPTIONAL and not model:
        raise HTTPException(422, 'model is required unless provider is "auto" or a CLI')
    cli = adapter_for(provider)
    if cli is not None:
        error = settings_error(cli, model, model_settings)
        if error:
            raise HTTPException(422, error)


async def _get_bot_or_404(session: AsyncSession, bot_id: str) -> Actor:
    actor = await session.get(Actor, bot_id)
    if not actor or actor.kind != "bot":
        raise HTTPException(404, "bot not found")
    return actor


@router.get("", response_model=list[BotOut])
async def list_bots(session: AsyncSession = Depends(get_session)):
    actors = (await session.execute(select(Actor).where(Actor.kind == "bot").order_by(Actor.created_at))).scalars().all()
    active_ids = set((await session.execute(select(Run.actor_id).where(Run.status.in_(ACTIVE_RUN_STATUSES)).distinct())).scalars().all())
    usage_rows = (await session.execute(
        select(Run.actor_id, *[func.coalesce(func.sum(getattr(Run, field)), 0).label(field) for field in USAGE_FIELDS])
        .group_by(Run.actor_id)
    )).all()
    usage = {row[0]: dict(zip(USAGE_FIELDS, row[1:], strict=True)) for row in usage_rows}
    return [bot_out(a, active=a.id in active_ids, usage=usage.get(a.id)) for a in actors]


@router.post("", response_model=BotOut, status_code=201)
async def create_bot(body: BotCreate, session: AsyncSession = Depends(get_session),
                     services: Services = Depends(get_services)):
    _validate_tools(services, body.tool_names, body.approval_tools, body.skill_names)
    _validate_model(body.provider, body.model, body.model_settings)
    if await handle_taken(session, body.handle):
        raise HTTPException(409, "handle already exists")
    data = body.model_dump()
    actor = Actor(kind="bot", **{k: data.pop(k) for k in ACTOR_FIELDS}, bot=BotProfile(**data))
    session.add(actor)
    await session.commit()
    await services.bus.publish("bots.updated", None, bot_out(actor).model_dump(mode="json"))
    return bot_out(actor)


@router.get("/catalog", response_model=list[BotCatalogEntryOut])
async def list_catalog() -> list[BotCatalogEntryOut]:
    from openbot.bots.catalog import CATALOG
    return [
        BotCatalogEntryOut(
            **{
                **entry,
                "approval_tools": entry.get("approval_tools", []),
                "model_settings": entry.get("model_settings", {}),
                "load_repository_instructions": entry.get("load_repository_instructions", False),
            }
        )
        for entry in CATALOG
    ]


@router.post("/catalog/{entry_id}/install", response_model=BotOut, status_code=201)
async def install_catalog_entry(entry_id: str, body: BotCatalogInstall | None = None,
                                session: AsyncSession = Depends(get_session),
                                services: Services = Depends(get_services)):
    from openbot.bots.catalog import CATALOG_BY_ID, BotCatalogEntry, load_instructions
    entry = CATALOG_BY_ID.get(entry_id)
    if entry is None:
        raise HTTPException(404, "unknown bot catalog entry")
    item = BotCatalogEntry.model_validate(entry)
    handle = (body.handle if body else None) or item.handle
    if await handle_taken(session, handle):
        raise HTTPException(409, "handle already exists")
    instructions = load_instructions(item)
    data = {"handle": handle, "name": item.name, "description": item.description, "icon": item.icon,
            "instructions": instructions, "provider": "auto", "model": "", "model_settings": item.model_settings,
            "tool_names": list(item.tool_names), "approval_tools": list(item.approval_tools),
            "skill_names": list(item.skill_names),
            "memory_enabled": True, "load_repository_instructions": item.load_repository_instructions, "enabled": True}
    _validate_tools(services, data["tool_names"], data["approval_tools"], data["skill_names"])
    actor = Actor(kind="bot", **{k: data.pop(k) for k in ACTOR_FIELDS}, bot=BotProfile(**data))
    session.add(actor)
    try:
        await session.flush()
        await session.commit()
    except Exception as exc:
        await session.rollback()
        raise HTTPException(422, f"could not install bot catalog entry: {exc}") from exc
    await services.bus.publish("bots.updated", None, bot_out(actor).model_dump(mode="json"))
    return bot_out(actor)


@router.get("/{bot_id}", response_model=BotOut)
async def get_bot(bot_id: str, session: AsyncSession = Depends(get_session)):
    actor = await _get_bot_or_404(session, bot_id)
    active = (await session.execute(select(Run.id).where(Run.actor_id == bot_id, Run.status.in_(ACTIVE_RUN_STATUSES)).limit(1))).first() is not None
    return bot_out(actor, active=active, usage=await _usage_for(session, bot_id))


async def _retarget_scheduled(session: AsyncSession, handle: str, new_handle: str | None) -> None:
    """Scheduled messages name their recipients by handle, and one unknown handle fails the whole message:
    follow a rename, and drop a deleted bot."""
    jobs = (await session.execute(select(ScheduledMessage).where(ScheduledMessage.status.in_(ACTIVE_SCHEDULED_STATUSES)))).scalars()
    for job in jobs:
        if handle in job.to_handles:
            job.to_handles = [new_handle if h == handle else h for h in job.to_handles if new_handle or h != handle]


@router.patch("/{bot_id}", response_model=BotOut)
async def update_bot(bot_id: str, body: BotUpdate, session: AsyncSession = Depends(get_session),
                     services: Services = Depends(get_services)):
    actor = await _get_bot_or_404(session, bot_id)
    data = body.model_dump(exclude_unset=True)
    _validate_tools(services, data.get("tool_names", actor.bot.tool_names), data.get("approval_tools", actor.bot.approval_tools),
                    # A granted skill whose file is gone since must not block saving the rest.
                    [s for s in data.get("skill_names") or [] if s not in actor.bot.skill_names])
    _validate_model(data.get("provider", actor.bot.provider), data.get("model", actor.bot.model),
                    data.get("model_settings", actor.bot.model_settings))
    if "handle" in data and data["handle"] != actor.handle:
        if await handle_taken(session, data["handle"]):
            raise HTTPException(409, "handle already exists")
        await _retarget_scheduled(session, actor.handle, data["handle"])
    for k, v in data.items():
        setattr(actor if k in ACTOR_FIELDS else actor.bot, k, v)
    await session.commit()
    active = (await session.execute(select(Run.id).where(Run.actor_id == bot_id, Run.status.in_(ACTIVE_RUN_STATUSES)).limit(1))).first() is not None
    out = bot_out(actor, active=active)
    await services.bus.publish("bots.updated", None, out.model_dump(mode="json"))
    return out


@router.delete("/{bot_id}", status_code=204)
async def delete_bot(bot_id: str, session: AsyncSession = Depends(get_session),
                     services: Services = Depends(get_services)):
    actor = await _get_bot_or_404(session, bot_id)
    if (await session.execute(select(Run.id).where(Run.actor_id == bot_id, Run.status.in_(OPEN_RUN_STATUSES)))).first():
        raise HTTPException(409, "bot has open runs")
    for thread in (await session.execute(select(Thread).where(Thread.default_bot_actor_id == bot_id))).scalars():
        thread.default_bot_actor_id = None
    await _retarget_scheduled(session, actor.handle, None)
    await session.delete(actor)
    await session.commit()
    await services.bus.publish("bots.updated", None, {"id": bot_id, "deleted": True})


# --- inbox --------------------------------------------------------------------------------------------------

# A bot's inbox is unbounded history (it can grow forever), so the page is served only the newest slice:
# the operator looks at recent activity, not the full log. The cap is enforced in the query below, not in
# the browser, so the response payload is bounded too. Callers may ask for less (and a test pins the
# bounds), but never more than this.
BOT_INBOX_LIMIT = 100


async def _bot_inbox_rows(session: AsyncSession, bot: Actor, items: list[InboxItem]) -> list[BotInboxItemOut]:
    msg_ids = [i.message_id for i in items if i.message_id]
    run_ids = [i.run_id for i in items if i.run_id]
    thread_ids = list({i.thread_id for i in items})
    msgs = {m.id: m for m in (await session.execute(select(Message).where(Message.id.in_(msg_ids)))).scalars()} if msg_ids else {}
    runs = {r.id: r for r in (await session.execute(select(Run).where(Run.id.in_(run_ids)))).scalars()} if run_ids else {}
    replies: dict[str, Message] = {}
    if run_ids:
        q = select(Message).where(Message.run_id.in_(run_ids), Message.sender_actor_id == bot.id).order_by(Message.created_at)
        for m in (await session.execute(q)).scalars():
            replies[m.run_id] = m           # the last message a run posted is its reply
    kinds = {t.id: t.kind for t in (await session.execute(select(Thread).where(Thread.id.in_(thread_ids)))).scalars()} if thread_ids else {}
    out = []
    for it in items:
        o = BotInboxItemOut.model_validate(it)
        o.message = MessageOut.model_validate(msgs[it.message_id]) if it.message_id in msgs else None
        o.thread_kind = kinds.get(it.thread_id, "chat")
        run = runs.get(it.run_id) if it.run_id else None
        o.run_status = run.status if run else None
        o.reply = MessageOut.model_validate(replies[it.run_id]) if it.run_id in replies else None
        out.append(o)
    return out


@router.get("/{bot_id}/inbox", response_model=list[BotInboxItemOut])
async def bot_inbox(bot_id: str, limit: int = Query(BOT_INBOX_LIMIT, ge=1, le=200),
                    session: AsyncSession = Depends(get_session)):
    """The bot's mailbox as the operator sees it: the newest `limit` items, newest first, with the run's
    status and reply. The inbox grows without bound, so the query caps the slice (`BOT_INBOX_LIMIT`)."""
    bot = await _get_bot_or_404(session, bot_id)
    items = (await session.execute(select(InboxItem).where(InboxItem.actor_id == bot.id)
                                   .order_by(InboxItem.created_at.desc()).limit(limit))).scalars().all()
    return await _bot_inbox_rows(session, bot, list(items))


@router.post("/{bot_id}/inbox", response_model=BotInboxItemOut, status_code=201)
async def post_to_bot_inbox(bot_id: str, body: DirectPost, session: AsyncSession = Depends(get_session),
                            services: Services = Depends(get_services)):
    """Post straight into a bot's inbox. Each post gets its own hidden one-message thread, so the bot sees only
    this message plus its memories: an inbox is a queue of independent messages, not a conversation."""
    bot = await _get_bot_or_404(session, bot_id)
    if not bot.enabled:
        raise HTTPException(409, "bot is disabled")
    you = await human_actor(session)
    content = body.content.strip()
    title = content.splitlines()[0][:60]
    thread = await create_thread(services, session, title=title, handles=[bot.handle], created_by=you, kind="direct")
    res = await post_message(services, session, thread_id=thread.id, sender=you, content=content, to_handles=[bot.handle])
    item = next(i for i in res.items if i.actor_id == bot.id)
    return (await _bot_inbox_rows(session, bot, [item]))[0]


# --- scratchpad ---------------------------------------------------------------------------------------------

@router.get("/{bot_id}/scratchpad", response_model=ScratchpadOut)
async def bot_scratchpad(bot_id: str, session: AsyncSession = Depends(get_session)):
    """The bot's persistent scratchpad — its cross-thread working memory, written by the scratchpad
    tool and injected into every run's system prompt. Empty content (not a 404) when the bot has
    never written one."""
    await _get_bot_or_404(session, bot_id)
    pad = await session.get(BotScratchpad, bot_id)
    return ScratchpadOut(content=pad.content if pad else "", updated_at=pad.updated_at if pad else None)


@router.post("/{bot_id}/purge", response_model=PurgeOut)
async def purge_bot(bot_id: str, session: AsyncSession = Depends(get_session), services: Services = Depends(get_services)):
    """Cancel whatever the bot is doing (a live run, or one waiting on a question) and drop everything queued
    for it. The operator's way out when a bot is wedged: nothing is deleted, items and runs are marked cancelled."""
    await _get_bot_or_404(session, bot_id)
    return PurgeOut(**await services.actors.purge(bot_id))


# --- memory -------------------------------------------------------------------------------------------------

@router.get("/{bot_id}/memories", response_model=list[MemoryOut])
async def bot_memories(bot_id: str, session: AsyncSession = Depends(get_session), services: Services = Depends(get_services)):
    await _get_bot_or_404(session, bot_id)
    if services.store is None:
        return []
    return [MemoryOut(**row) for row in await memory.list_memories(services.store, bot_id)]


@router.delete("/{bot_id}/memories/{key}", status_code=204)
async def delete_bot_memory(bot_id: str, key: str, session: AsyncSession = Depends(get_session),
                            services: Services = Depends(get_services)):
    await _get_bot_or_404(session, bot_id)
    if services.store is None or not await memory.delete_memory(services.store, bot_id, key):
        raise HTTPException(404, "memory not found")
    return Response(status_code=204)
