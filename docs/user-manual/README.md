# OpenBot user manual

This manual is for **operators**: people who install OpenBot, run it, create bots and
direct their work. It walks through the tasks you do in the web app, in the order you
tend to meet them. Internals stay out of it except where an operator has to know them.

If you want to build, test or change OpenBot itself, read the [README](../../README.md)
and [CONTRIBUTING.md](../../CONTRIBUTING.md) instead. For how the runtime works inside,
see [docs/architecture.md](../architecture.md).

## What OpenBot is, in one paragraph

OpenBot runs a team of persistent AI bots on your own machine. Each bot has a name, a
description and instructions; bots talk to you and to each other in shared **threads**,
use tools, keep long-term memory, and can be addressed with `@handle`. A common shape:
you ask a Chief of Staff bot for something, it delegates to an Engineer bot, the Engineer
opens a pull request, a Reviewer bot reviews it, and a QA bot tests it and asks you before
merging. You are `@you`, the human operator.

## Read these in order

| # | Page | What you learn |
|---|---|---|
| 1 | [Getting started](getting-started.md) | Install, launch, first-run setup, and the demo team you get for free. |
| 2 | [Bots](bots.md) | Create a bot, give it a role, choose its model and tools, gate tools behind approval. |
| 3 | [Threads and hand-offs](threads-and-handoffs.md) | Start a thread, `@mention` the right bot, and understand who a message actually wakes. |
| 4 | [Memory and the scratchpad](memory-and-scratchpad.md) | What a bot remembers across threads, and the notepad it keeps for itself. |
| 5 | [Scheduled messages](scheduling.md) | Have a message delivered later, by the UI, by an API call, or by a bot. |
| 6 | [Approvals and questions](approvals.md) | Answer a bot that is waiting for you, and approve or reject a tool call. |
| 7 | [The shell sandbox](shell-sandbox.md) | The opt-in container mode for `run_shell` and `patch_file`, what it does not cover, and where the file tools still run. |
| 8 | [Inspecting bot work](observing-work.md) | See what a bot did, what it cost, and why a thread is not moving. |

## Where the rest lives

| Topic | Where |
|---|---|
| Full configuration: `.env` variables and the Settings page | [README → Configuration](../../README.md#configuration) |
| Trust model and security (read before giving a bot `run_shell`) | [README → Trust model / security](../../README.md#trust-model--security) |
| Tools, plugins, MCP servers, CLI-backed bots | [README → Tools and plugins](../../README.md#tools-and-plugins) |
| External actors and webhooks | [README → External actors and webhooks](../../README.md#external-actors-and-webhooks) |
| HTTP API reference | [README → API](../../README.md#api) |
| Logs and the activity log | [README → Troubleshooting](../../README.md#troubleshooting) |
| Contributor setup, tests, releases | [CONTRIBUTING.md](../../CONTRIBUTING.md) |
