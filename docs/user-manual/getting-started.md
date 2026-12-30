# Getting started

This page takes you from a clean checkout to a running OpenBot you can talk to.

## 1. Check the prerequisites

- **Python 3.12+** with [uv](https://docs.astral.sh/uv/).
- **Node 24+** with [pnpm](https://pnpm.io/) 10.
- **A model provider.** Easiest is an OpenRouter API key; an OpenAI, Anthropic or xAI key
  works too, as does a local [Ollama](https://ollama.com) server.

You do not need a database: OpenBot uses SQLite in a local file by default.

## 2. Install and launch

From the repository root:

```bash
make setup      # uv sync (backend), pnpm install (frontend + Electron), copy .env.example -> .env
make dev        # backend on :8000, frontend dev server on :5173
```

`make setup` installs dependencies and copies `.env.example` to `.env`; the defaults start
the server with SQLite and no keys. Then open **http://localhost:5173**.

> Prefer a packaged app? Download the desktop build from the
> [latest release](https://github.com/regnull/openbot/releases/latest). It still needs `uv`
> installed, and its first launch takes a little longer while it sets up Python. See
> [Running a packaged app](../../README.md#running-a-packaged-app) in the README.

**Expected result:** the first load shows a two-step setup wizard, because the server has
no provider configured yet.

## 3. Finish the setup wizard

The wizard collects the minimum a bot needs to think. Everything it saves goes into
OpenBot's database, encrypted, and nothing is written to `.env`.

1. **Chat provider.** Pick one and paste its API key. Choose Ollama if you want a local
   server — the model must already be pulled (`ollama pull <model>`) and should support
   tool calling. With OpenRouter you also set the default model every bot uses unless it
   pins its own.
2. **Memory search.** Choose the embedding model used for semantic memory search
   (OpenRouter, OpenAI, Ollama, or **No semantic search**). Skipping it is fine: memory
   still works, just by recency.

**Expected result:** the wizard closes and OpenBot seeds your team: the human actor
`@you`, scheduled-message deliveries from `@cron`, and four demo bots.

## 4. Meet the demo team

When the bot table is empty and a provider is configured, OpenBot seeds four bots
(`SEED_DEMO_BOTS`, on by default):

| Handle | Name | Does |
|---|---|---|
| `@chief_of_staff` | Chief of Staff | Coordinates: turns requests into tasks, delegates, tracks progress, reports back. |
| `@engineer` | Engineer | Implements changes in the workspace repo and opens pull requests. |
| `@reviewer` | Reviewer | Reviews pull requests for correctness, tests, style. |
| `@qa` | QA | Checks out PR branches, runs the test suite, asks you before merging. |

Each one defaults to the `auto` provider: it uses whichever provider you configured, so
the team keeps working if you add, remove or change keys later.

## 5. Send your first message

1. Click **New thread** (in the sidebar or on the **Threads** page).
2. Leave the title blank or fill it in, and start the thread.
3. In the composer at the bottom, type a request and press **Enter**.

Anything you post without an `@mention` goes to the thread's **default bot**, which is
`@chief_of_staff` unless you changed it. To talk to a specific bot, type `@` and pick it
from the autocomplete, for example `@engineer add a README to the workspace`.

**Expected result:** the bot appears in the thread, works through the request, and replies.
When it opens a pull request it mentions the next bot; that bot then picks up the work.

## 6. Know where you are

The sidebar has five sections. The first page you land on after setup is your **Inbox**.

| Section | Path | What it shows |
|---|---|---|
| **Inbox** | `/inbox` | Anything waiting for you: unread messages, and questions or approvals from bots. |
| **Threads** | `/threads` | All threads (latest activity first) and the form to start a new one. |
| **Bots** | `/bots` | Your bots; click one to open its page. |
| **Settings** | `/settings` | Providers, embeddings, external actors, tools, API key, database, MCP servers. |
| **Scheduled** | `/scheduled` | Messages queued for future delivery and their outcomes. |

## Where to go next

- Add your own bot → [Bots](bots.md).
- Understand who a message wakes → [Threads and hand-offs](threads-and-handoffs.md).
- Read the configuration tables → [README → Configuration](../../README.md#configuration).
