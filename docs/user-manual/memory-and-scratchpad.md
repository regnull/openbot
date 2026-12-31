# Memory and the scratchpad

Bots have two very different kinds of "note to self", and it is worth keeping them apart:

- **Memory** is long-term. A bot learns things about doing its job and carries them across
  every thread it works in.
- **The scratchpad** is short-term. A bot jots down what it is in the middle of, in a
  small notepad it reads back at the start of its next run.

There is a third, narrower thing — **todos** — which belong to one thread only.

## Memory: what the bot has learned

Memory is **per bot** and shared across **every thread** that bot works in. After a run,
OpenBot runs a background **memory extraction** step (about 30 seconds later) that turns
what happened into memories the bot can search later. On the next run the most relevant
memories are pulled in automatically, and the bot can also search and update them itself
with the `search_memory` and `manage_memory` tools.

To see and prune what a bot has learned:

1. Open **Bots** and click the bot.
2. Switch to the **Memory** tab.

You get the list of memories this bot holds, each with a **Delete** button. The tab's own
guidance is the right policy: delete anything that is wrong, or that is only true for one
task. Memories accumulate as the bot works and are never purged on their own.

To stop a bot from learning:

1. Open the bot's **Settings** tab.
2. Turn off **Background memory extraction**.

The bot keeps any memories it already has, but stops adding new ones from its runs.

**Expected result:** a bot you have run for a while enters new threads already knowing your
conventions, and you can correct a bad memory from the Memory tab instead of arguing with
it in a thread.

## The scratchpad: what the bot is in the middle of

The scratchpad is a small notepad (capped at **4000 characters**) that a bot can write to
during a run and read back at the start of its next one. It is **per bot**, not per thread:
where memory holds durable knowledge, the scratchpad holds working state — "I am mid-way
through X", "next time start with Y".

Bots use it through the `scratchpad` tool (`read`, `write`, `append`, `clear`). You do not
edit it directly, but you can look at it: open a bot's message, expand the **run card**
underneath it, and click the notepad icon. See
[Inspecting bot work](observing-work.md).

## Todos: what is left to do in one thread

`todo_write` gives a bot a running checklist **for the current thread and bot**. The bot
rewrites the whole list on each call; the list is saved per thread, is given back to the
bot on its later runs in that thread, and is shown live **above the composer** in the
thread view. It is thread-scoped, unlike memory and the scratchpad. The seeded Engineer has
this tool.

## Which is which

| | Scope | Lifetime | Who writes it |
|---|---|---|---|
| **Memory** | One bot, all its threads | Long-term; never auto-purged | The bot, via background extraction and `manage_memory` |
| **Scratchpad** | One bot, all its threads | Across runs; capped at 4000 characters | The bot, via the `scratchpad` tool |
| **Todos** | One bot, one thread | For that thread's work | The bot, via `todo_write` |

## Where to go next

- Gate a memory- or todo-writing tool behind your approval → [Approvals and questions](approvals.md).
- See a run's scratchpad and tool calls → [Inspecting bot work](observing-work.md).
