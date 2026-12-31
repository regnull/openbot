# Approvals and questions

Bots do not act unchecked on anything dangerous. Two things make a bot stop and wait for a
person, and both show up in your **Inbox** under **Waiting for you**:

- **A question** — the bot called the `ask_human` tool and needs an answer before it can
  continue.
- **An approval** — the bot wants to run a tool you flagged as "needs approval", and it
  needs you to allow or reject that specific call.

While a bot is paused this way, its run is `waiting_human`. The bot is **parked** in that
thread: new messages for it stay queued until you answer. It may still be busy in other
threads.

## Answer a question

1. Open **Inbox** (or the thread that raised it). The card says *"&lt;Bot&gt; is waiting for you"*.
2. Type your answer in the **Your answer** box.
3. Click **Answer**.

The bot resumes with your answer and continues where it left off. The card shows
**Answer sent** once it is on its way.

## Approve or reject a tool call

1. Open **Inbox** (or the thread). The card lists each tool call the bot wants to make.
2. For each action, choose **approve** or **reject**.
3. Click **Submit decisions**.

An approved action runs; a rejected one is refused and the bot carries on knowing it was
refused. If a bot later makes another gated call, it raises a fresh approval.

**Expected result:** the bot's run leaves `waiting_human`, the paused thread unblocks, and
the bot continues with your decision.

## Set what needs approval

Approval is per tool, per bot:

1. Open **Bots**, click the bot, go to **Settings**.
2. In the **Tools** card, tick **"needs approval"** next to each tool you want gated.
3. Save.

A good rule: flag anything destructive or outward-facing (writing files, shell commands,
opening pull requests, sending messages). The seeded QA bot asks before merging for exactly
this reason.

> Shell commands are gated by approval, and `run_shell` additionally has an opt-in container
> mode (off by default; with it off the command runs on the host as the server user, and
> `patch_file` always runs on the host) — see [The shell sandbox](shell-sandbox.md). The
> confinement is separate from approval: approval is the only gate on *whether* a bot may run
> the tool, and the container mode is what confines the command once it does.

> The approval flag only applies to OpenBot's own tools. A **CLI-backed bot** uses its
> CLI's tools, and OpenBot's per-tool approvals do not gate them; what it may do is set by
> its **Access** level instead. See [Bots → CLI-backed bots](bots.md#cli-backed-bots).

## Resuming from the API

The web app is the normal way to answer, but the same thing is a single call:

```bash
# Answer a question
curl -X POST http://localhost:8000/api/v1/runs/<run id>/resume \
  -H "Content-Type: application/json" -H "X-API-Key: $OPENBOT_API_KEY" \
  -d '{"answer": "yes, go ahead"}'

# Approve or reject a batch of gated calls, in order
curl -X POST http://localhost:8000/api/v1/runs/<run id>/resume \
  -H "Content-Type: application/json" -H "X-API-Key: $OPENBOT_API_KEY" \
  -d '{"decisions": ["approve", "reject"]}'
```

You may include the `interrupt_id` you are answering. If the run has moved on to a
different question, a stale `interrupt_id` is refused with `409` rather than silently
answering the wrong one.

## A bot with nobody to ask

`ask_human` needs a human or external participant in the thread. If a bot calls it in a
thread where there is none — for example, a bot-to-bot delegation nobody added `@you` to —
the run fails with a clear error instead of waiting forever. If you see this, add yourself
to the thread and try again.

## Where to go next

- See what the run did before and after the pause → [Inspecting bot work](observing-work.md).
- Understand why a parked thread's other messages are queued →
  [Threads and hand-offs](threads-and-handoffs.md).
