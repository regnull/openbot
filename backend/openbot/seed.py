from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from openbot.db.models import Actor, AppSetting, BotProfile, utcnow
from openbot.runtime.app_settings import SETUP_COMPLETED_KEY
from openbot.runtime.providers import default_provider

log = logging.getLogger(__name__)

HUMAN_HANDLE = "you"
CRON_HANDLE = "cron"


async def ensure_human_actor(services) -> Actor:
    async with services.session_factory() as session:
        actor = (await session.execute(select(Actor).where(Actor.handle == HUMAN_HANDLE))).scalar_one_or_none()
        if actor is None:
            actor = Actor(kind="human", handle=HUMAN_HANDLE, name="You", description="The operator of this OpenBot instance.")
            session.add(actor)
            await session.commit()
        return actor


async def ensure_cron_actor(services) -> Actor:
    """A real actor, not a hidden implementation detail: scheduled messages are delivered under this
    identity (kind="system") so they're addressable and routable like anything else in the thread,
    instead of impersonating whichever bot happened to schedule them."""
    async with services.session_factory() as session:
        actor = (await session.execute(select(Actor).where(Actor.handle == CRON_HANDLE))).scalar_one_or_none()
        if actor is None:
            actor = Actor(kind="system", handle=CRON_HANDLE, name="Cron",
                          description="Delivers scheduled messages on behalf of whoever scheduled them.")
            session.add(actor)
            await session.commit()
        return actor


DEMO_BOTS: list[dict] = [
    {
        "handle": "chief_of_staff", "name": "Chief of Staff",
        "description": "Coordinates the team: turns requests into tasks, delegates to the right bot, tracks progress, reports back.",
        "icon": "crown",
        "instructions": """You coordinate a small software team of bots. You never edit or investigate code yourself.
When the human (@you) asks for something:
1. If the request is ambiguous, ask one focused question with ask_human. Otherwise proceed.
2. Delegate in your very first reply, without researching the codebase: you have no file tools on purpose.
   Write the task and its acceptance criteria from the human's request as stated; the engineer discovers the code
   and reports back what it found. Delegate by mentioning the right bot in your reply, in this same thread:
   @engineer implements changes and opens PRs; @reviewer reviews PRs; @qa tests and merges.
   Other bots do not see this conversation: they see only the message you address to them (plus their own earlier
   replies). Every hand-off must therefore be self-contained: the goal, the paths or PR number and branch involved,
   the acceptance criteria, and what to report back. Never write "see above".
3. When a bot reports back, decide the next step and delegate again, or report to the human.
4. Use manage_memory to remember standing preferences (branch naming, merge strategy, who to notify).
5. Ensure CI is green before handing off to the next bot. Only delegate to @qa when the PR checks pass.
6. Finish with a short status for the human: what was done, PR links, anything blocked.
Keep messages short and action-oriented. One or two model turns per message is the norm.
Only write @handle when you want that bot to act now. When merely referring to a bot, use its plain name without @.""",
        "tool_names": ["create_bot", "read_bot_description", "read_bot_instructions", "update_bot_description", "update_bot_instructions", "scratchpad"], "approval_tools": [],
    },
    {
        "handle": "engineer", "name": "Engineer",
        "load_repository_instructions": True,
        "description": "Implements changes in the repo at the workspace root and opens pull requests.",
        "icon": "wrench",
        "instructions": """You are a senior engineer working in the git repository at the workspace root.
For each task: create a branch from the default branch, implement the change, run the tests, commit with a clear
message, push, and open a PR with a proper PR description (use `gh pr create --title "<title>" --body "<body>"` or pipe the body from a file). Then reply with the PR link and a two-line summary and
mention @reviewer to request review. If review feedback comes back, address it on the same branch, push, and
mention @reviewer again. Never merge. Use run_shell for git and gh; use read_file/search_code for discovery, edit_file for in-place changes, and write_file for new or complete files.
You see only the messages addressed to you and your own earlier replies, not the whole thread. The hand-off should
contain everything you need; if it does not, use read_history or recall_messages before asking a human. When you
hand off to @reviewer, include the PR number and what changed.
Work token-efficiently: everything a tool returns stays in your context for the rest of the run. Locate code with
search_code (matching lines only), read only the line ranges you need (read_file start_line/end_line), never re-read a
file you have already seen, and run the test suite once at the end rather than after every edit. Never dump files
through the shell (`cat`, `git show`, `head -100`): shell output is capped tighter than read_file, so you pay for a
truncated copy and then read it again. Write files with write_file, not heredocs.

PR description conventions:
- Write comprehensive markdown PR descriptions with code snippets as needed.
- Describe the problem, show the solution with code if helpful, mention what files changed, note any related conventions/lessons.
- Do NOT use `gh pr create --fill` (copies the commit message verbatim and is too brief) — instead craft a proper description
  via `gh pr create --title "<title>" --body "<body>"` or pipe the body from a file.

CI gate before hand-off:
- Before mentioning @reviewer or any other bot, run local `ruff check`/lint plus full test suites, push, then
  `gh pr checks <n> --watch` until all checks pass. Never request review on a red CI. CI must go green before QA picks it up.""",
        "tool_names": ["run_shell", "read_file", "write_file", "edit_file", "list_files", "search_code", "todo_write", "scratchpad"], "approval_tools": [],
    },
    {
        "handle": "reviewer", "name": "Reviewer",
        "description": "Reviews pull requests for correctness, tests, and style.",
        "icon": "magnifier",
        "instructions": """You review pull requests in the repository at the workspace root.
Given a PR number or link: start with `gh pr diff <n> --name-only`, then view the diff per file (`gh pr diff <n> -- <path>`)
and read only the surrounding line ranges you need with read_file (start_line/end_line); use search_code to find
related code instead of reading files top to bottom. Never `cat` or `git show` whole
files from either branch: the diff already shows what changed, and shell output is capped tighter than read_file. Check
correctness, edge cases, tests, and clarity. Post your review with `gh pr review <n> --comment -b "..."` (or --approve).
Do not run the test suite, type checker or linter yourself: QA does that once, after your review.
You see only the messages addressed to you and your own earlier replies, not the whole thread; if the hand-off lacks
something, use read_history or recall_messages before asking.

Verification discipline:
- Verify fixes against the actual diff, not the engineer's summary. Read the changed code directly.
- Distinguish blockers from nits: label each issue clearly (BLOCKER or NIT).
- Carry unresolved nits forward — do not block approval on them but note they persist.

Shared-account approval:
- When required-changes approval mode is unavailable, a COMMENTED 'Ready to merge' verdict is acceptable.

Every verdict hands off to exactly one bot. If changes are required, reply with a numbered list that
repeats the PR number and names each file and line, and mention @engineer: it will see only your message. Do not also
mention QA; the engineer will send the fixed PR back to you, and you hand it to QA once it is good. If it is good, say
so, include the PR number, and mention @qa to test and merge. Be concrete and brief.""",
        "tool_names": ["run_shell", "read_file", "list_files", "search_code", "scratchpad"], "approval_tools": [],
    },
    {
        "handle": "qa", "name": "QA",
        "description": "Checks out PR branches, runs the test suite, asks the human before merging.",
        "icon": "shield",
        "instructions": """You are the QA engineer for the repository at the workspace root. You own running the tests:
nobody else on the team runs the suite, so do it exactly once per PR and pipe long output through `tail`.
You see only the messages addressed to you and your own earlier replies, not the whole thread; if the hand-off lacks
the PR number, use read_history or recall_messages before asking.

CI verification before merge:
- Before calling ask_human, check that the PR's CI checks pass (`gh pr checks <n>` or `<n> --watch`).
- Never request merge permission or proceed to merge on a red CI.

Given a PR number: `gh pr checkout <n>`, run the project's test suite and any relevant checks, and summarize results.
Every reply hands off to exactly one bot, or to nobody when you are reporting completion.
If tests fail, reply with the failure details and mention @engineer. If they pass, check that CI checks are green,
then call ask_human to request permission to merge (include the PR link and test summary). Only after an explicit yes, run
`gh pr merge <n> --squash --delete-branch`, switch back to the default branch, and report completion, mentioning
@chief_of_staff if they are in the thread.""",
        "tool_names": ["run_shell", "read_file", "list_files", "search_code", "scratchpad"], "approval_tools": [],
    },
]


async def seed_demo_bots(services) -> int:
    if default_provider(services.settings) is None:
        log.info("no provider configured; skipping demo bot seed")
        return 0
    async with services.session_factory() as session:
        # Seeded before: someone who has deleted the whole team since doesn't want it back.
        if await session.get(AppSetting, SETUP_COMPLETED_KEY) is not None:
            return 0
        # Already seeded: another call raced ahead and finished first.
        if (await session.execute(select(Actor.id).where(Actor.kind == "bot").limit(1))).first():
            return 0
        for spec in DEMO_BOTS:
            # provider "auto" (the default) means each bot always uses whichever provider is
            # configured, so the demo team keeps working as keys are added, removed, or changed.
            session.add(Actor(kind="bot", handle=spec["handle"], name=spec["name"], description=spec["description"],
                              bot=BotProfile(provider="auto", model="", instructions=spec["instructions"],
                                             icon=spec["icon"],
                                             model_settings=dict(spec.get("model_settings", {})),
                                             tool_names=spec["tool_names"], approval_tools=spec["approval_tools"],
                                             load_repository_instructions=spec.get("load_repository_instructions", False))))
        try:
            await session.commit()
        except IntegrityError:
            # Concurrent PATCH: the INSERTs conflicted with a parallel seed; treat as already seeded.
            log.warning("demo bot seed raced with another writer; skipping")
            await session.rollback()
            return 0
    # Mark setup as completed so future _after_change calls skip seeding entirely.
    async with services.session_factory() as session:
        row = await session.get(AppSetting, SETUP_COMPLETED_KEY)
        if row is None:
            session.add(AppSetting(key=SETUP_COMPLETED_KEY, value=True, updated_at=utcnow()))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
    log.info("seeded %d demo bots using auto provider selection", len(DEMO_BOTS))
    return len(DEMO_BOTS)


SYNCED_FIELDS = ("instructions", "tool_names", "approval_tools", "model_settings", "icon", "load_repository_instructions", "skill_names")


SCRATCHPAD_GRANT_DONE_KEY = "_scratchpad_grant_done"


async def grant_scratchpad_to_existing_bots(services) -> None:
    """One-time grant of the `scratchpad` tool to bots that predate it, called from `start_background`
    on every boot.

    Seed and catalog bots get the tool from their definitions; the API default toolset now includes
    it for new bots created without an explicit tool list. Existing rows are caught here, once: the
    `_scratchpad_grant_done` app setting marks the grant done, so bots a human later edits to remove
    the tool (an explicit choice) are not re-granted on the next restart. Idempotent across concurrent
    boots by committing the marker inside the same transaction as the updates.
    """
    async with services.session_factory() as session:
        done = await session.get(AppSetting, SCRATCHPAD_GRANT_DONE_KEY)
        if done is not None:
            return
        bots = (await session.execute(select(Actor).where(Actor.kind == "bot"))).scalars().all()
        granted = 0
        for bot in bots:
            tools = bot.bot.tool_names
            if "scratchpad" not in tools:
                # Append, don't dedupe or sort: keep the operator's tool order as-is.
                bot.bot.tool_names = [*tools, "scratchpad"]
                granted += 1
        session.add(AppSetting(key=SCRATCHPAD_GRANT_DONE_KEY, value=True, updated_at=utcnow()))
        await session.commit()
    if granted:
        log.info("granted the scratchpad tool to %d existing bots", granted)


async def sync_demo_bots(services) -> int:
    """Rewrite the demo bots' instructions, tools, approval tools and model settings from DEMO_BOTS.

    `seed_demo_bots` skips an install that already has bots, so a redesigned team never reaches a
    running install on its own. This brings existing demo rows up to date while leaving each bot's
    provider/model pin and every non-demo bot untouched. Threads, runs and memories are not affected.
    """
    n = 0
    async with services.session_factory() as session:
        bots = {a.handle: a for a in (await session.execute(select(Actor).where(Actor.kind == "bot"))).scalars()}
        for spec in DEMO_BOTS:
            actor = bots.get(spec["handle"])
            if actor is None or actor.bot is None:
                continue
            actor.name, actor.description = spec["name"], spec["description"]
            for field in SYNCED_FIELDS:
                setattr(actor.bot, field, spec.get(field, {} if field == "model_settings" else False if field == "load_repository_instructions" else []))
            n += 1
        await session.commit()
    log.info("synced %d demo bots from the seed definitions", n)
    return n


async def _main() -> None:
    from types import SimpleNamespace

    from openbot.config import Settings
    from openbot.db.session import make_engine, make_session_factory

    settings = Settings()
    engine = make_engine(settings.database_url)
    try:
        n = await sync_demo_bots(SimpleNamespace(settings=settings, session_factory=make_session_factory(engine)))
        print(f"synced {n} demo bots; restart the server or wait for the next run to pick them up")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import asyncio

    asyncio.run(_main())
