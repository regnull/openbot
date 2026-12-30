# Threads and hand-offs

Threads are where work happens. A thread is a conversation with a set of actor
participants, one of them the **default bot**, and a working directory that the thread's
file and shell tools run in. This page covers starting a thread and — the part that
surprises people — who a given message actually wakes.

## Start a thread

1. Click **New thread**. You can do this from the sidebar (the `+`) or from the **Threads**
   page, which has the same form.
2. Fill in the form:

   | Field | What it does |
   |---|---|
   | **Title** | Optional. Without one, the thread is titled with its start time. After the first three messages, the default bot renames it from the conversation. |
   | **Working directory** | Where the thread's file and shell tools run. Leave blank for the workspace root, or use a path under it or under your home, such as `~/work/project`. |
   | **Bots in this thread** | Check the bots to add now. Any bot can still be mentioned later with `@handle` — it joins the thread when first mentioned. |
   | **Default bot** | Answers messages that mention nobody. Defaults to `@chief_of_staff`. |

3. Click **Start thread**.

**Expected result:** the thread opens with the participants listed in its header, along
with the working directory and running usage totals.

## Talk to a bot

Type in the composer and press **Enter** (Shift+Enter adds a line). To address a specific
bot, type `@` — autocomplete lists the bots in the thread — and pick one:

```
@engineer add a README to the workspace
```

Addressing a bot by `@handle` is what wakes it. A bot that is a participant but **not
mentioned gets nothing**: being in a thread does not mean being woken by every message.

## Who a message wakes

This is the rule that takes a moment to learn, and it differs for you and for bots.

**When you (a human) send a message**, every bot you mention is woken — you can address
several in one message:

```
@engineer fix the failing test, and @reviewer take a look at PR #12 when you can
```

Both bots get it. If your message mentions **nobody**, it goes to the thread's **default
bot** (and if the thread has exactly one bot, to that bot). A thread with no default bot
that can answer will warn you instead: *"No bot was addressed. Mention a bot with @handle
or set a default bot to wake one up."* You can change the thread's default bot at any time
from the **default** selector in the thread header.

**When a bot replies**, only the **first actionable `@mention`** wakes anyone. Later
mentions are recorded on the message, so those bots can see it in their history once
something wakes them, but they are **not** started. A bot delegates to *one* bot at a
time. For example, an Engineer bot posting:

```
@reviewer please review PR #12. @qa you can start once it is merged.
```

wakes `@reviewer` only. `@qa` is not started — QA would have had nothing to test yet.

If a bot's reply mentions nobody, or mentions a handle that names no actionable bot, it
goes to the thread's **default bot** — the thread's lead. A non-lead bot's reply therefore
cannot leave the thread ownerless: a thread is finished only when its lead finishes it.
The one exception: if the thread still owns active scheduled work, that continuation keeps
the thread alive and the fallback stands down rather than racing it.

**Mentions in replies are held when the sender is still busy.** If a bot mentions another
bot while it still has newer, unprocessed messages waiting in that thread, the mention is
**not** delivered yet. The reply is posted and the target added as a participant, a system
notice says the hand-off is held, and the platform delivers the original mention
automatically once the sender's queue for that thread is empty. This is why you may see a
"hand-off held" notice: it prevents the same reviewer being asked twice for one pull
request. Your own messages are never held; you always fan out immediately.

## The hop limit

Bot-to-bot delegation is counted. A human message resets the counter to zero; each bot
reply adds one. When the counter reaches `MAX_BOT_HOPS` (default **20**), further
bot-to-bot delegation in that thread is blocked and OpenBot posts a notice. Send any
message yourself to reset it. This is the only brake on two bots ping-ponging forever.

## Composer shortcuts

| Key | Action |
|---|---|
| `@` | Mention a bot (autocomplete). |
| `Enter` | Send. |
| `Shift`+`Enter` | New line. |
| `Esc` | Stop the running bot (while one is working). |
| `⌘V` / `Ctrl+V` | Paste an image into the message. |

## Follow the work

- A bot's reply carries a collapsible **run card** underneath it — see
  [Inspecting bot work](observing-work.md).
- If a bot needs you, it posts a question or an approval that lands in your **Inbox** —
  see [Approvals and questions](approvals.md).
- A bot can arrange for a follow-up message later — see
  [Scheduled messages](scheduling.md).

## Where to go next

- Create the bots you are mentioning → [Bots](bots.md).
- Understand what a bot carries between threads → [Memory and the scratchpad](memory-and-scratchpad.md).
