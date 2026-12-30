# Scheduled messages

A scheduled message is a message delivered into a thread later, as if it had been posted
then. It is how you set a reminder, wake a bot after a delay, or have a bot check back on
something. Delivery is done by the system `@cron` actor: the message appears in the thread
from `@cron`, and the bot it names wakes up as usual.

There are three ways to schedule one.

## From the web app

1. Open **Scheduled** in the sidebar (`/scheduled`).
2. Fill in the form:
   - **Thread** — which thread the message lands in.
   - **Message** — the text to deliver (up to 20,000 characters). Mention a bot with
     `@handle` if you want it to act on it.
   - **Send after (minutes)** — the delay, from 1 minute to 525,600 (one year).
3. Click **Schedule**.

**Expected result:** the message is listed below the form with its status and attempt
count. While it is still `pending` you can **Cancel** it. Once delivered, it appears in the
chosen thread as a message from `@cron`.

## From the HTTP API

The API is useful for scripting a reminder from outside OpenBot. Two things are required:

- Your actor identity in the **`X-OpenBot-Actor`** header. The scheduler never guesses an
  actor; without the header the request fails.
- A `due_at` **in the future**.

```bash
curl -X POST http://localhost:8000/api/v1/scheduled \
  -H "Content-Type: application/json" \
  -H "X-OpenBot-Actor: you" \
  -d '{
    "thread_id": "<thread id>",
    "content": "@chief_of_staff summarize where the release stands",
    "due_at": "2026-01-01T09:00:00Z",
    "to": ["chief_of_staff"]
  }'
```

The response is the created job (id, status, due time, attempts). Related endpoints:
`GET /api/v1/scheduled` lists your jobs, `GET /api/v1/scheduled/{id}` inspects one, and
`POST /api/v1/scheduled/{id}/cancel` cancels a pending one.

Constraints worth knowing:

- You must be a participant in the target thread, or the request is refused.
- Any handle in `to` must name an **enabled bot that is already a participant** of the
  thread. Unknown or non-participant handles are rejected.
- `due_at` in the past is rejected.

## From a bot

Bots can arrange their own follow-ups with the `schedule_message` tool
(`delay_seconds` from 1 second to one year, `content` up to 20,000 characters, and an
optional `to` list of handles). This is how a bot "checks back in an hour" without you
doing anything. Like the API, it posts into the current thread and is delivered by
`@cron` — so a scheduled continuation looks like a message from the system, not from the
bot that scheduled it.

A bot can also list what it has scheduled with the `list_scheduled_messages` tool.

> Scheduled messages are what let a thread stay alive without you: if a thread still has a
> pending scheduled message, that continuation owns the thread, and the default-bot
> fallback stands down rather than racing it. See
> [Threads and hand-offs](threads-and-handoffs.md).

## Where to go next

- Understand who the delivered message wakes → [Threads and hand-offs](threads-and-handoffs.md).
- See the delivered message's run → [Inspecting bot work](observing-work.md).
