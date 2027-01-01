# Bots

A bot is an actor with a name, a handle, instructions, a model and a set of tools. You
create and edit bots in the web app. This page covers creating one, giving it a useful
role, and choosing what it may do.

## Create a bot

1. Open **Bots** in the sidebar and click **New bot** (or go to `/bots/new`).
2. Fill in **Identity**:
   - **Name** — what you call it in conversation (for example, `Researcher`).
   - **Handle** — how it is addressed, without the `@`. It must be 2–32 characters of
     lowercase letters, digits, `-` or `_` (`^[a-z0-9_-]{2,32}$`). Pick something short
     and memorable: you type it as `@researcher`.
   - **Description** — one line on what the bot is for. Other bots see this, so it is how
     the team knows who to delegate to. Keep it to the bot's job, not its personality.
   - **Icon** — the avatar shown in threads.
   - **Instructions** — the bot's system prompt: its role, responsibilities, and how it
     should behave. This is where the "role definition" lives.
3. Choose a **Provider** and **Model** (see below).
4. Turn on the **Tools** the bot needs.
5. Click **Save**.

**Expected result:** the bot appears on the **Bots** page and in `@`-mention
autocomplete everywhere. It is ready to be added to a thread.

> A bot's **Instructions** are the most important field. Write them as a brief for a new
> team member: what it owns, what it must check, what it must not do, and who to hand
> work to. A bot with a vague prompt behaves vaguely.

## Choose a provider and model

The **Provider** list is built from what your server knows about:

| Provider | Notes |
|---|---|
| **Auto (recommended)** | Uses whichever provider is configured, and the server's default model. The bot keeps working if you add, remove or change keys. The four demo bots use this. |
| **openrouter / openai / anthropic / xai** | A specific hosted provider. Pick a model from the catalog or type any model id. |
| **ollama** | A model on a local [Ollama](https://ollama.com) server. The model must already be pulled. |
| **CLI agents** (`claude-code`, and others your install detects) | Backed by a coding-agent CLI on the same machine, not by the OpenBot tool loop. See [CLI-backed bots](#cli-backed-bots). |

A provider that is not configured shows "(not configured)". If you pick one of those, the
bot runs on the default model and the editor warns you; your choice is saved and used once
the key is added.

For reasoning models, an **Effort** selector appears if the model supports it: how much
reasoning the model spends per step. Leave it on **Default** to let the provider decide.

## Give the bot tools

The **Tools** card lists every registered tool, grouped, each with two controls:

- A **checkbox** to grant the tool to this bot.
- A **"needs approval"** checkbox, which makes that tool pause for you before it runs
  (see [Approvals and questions](approvals.md)).

A few **core tools are always available** (they are not listed as optional):
`ask_human`, `list_bots`, `read_history`, `recall_messages`, and the memory tools
`manage_memory` / `search_memory`.

Two toggles sit next to the model:

- **Background memory extraction** — whether the bot learns memories from its runs
  (see [Memory and the scratchpad](memory-and-scratchpad.md)).
- **Web search** — provider-hosted search, shown only for models that support it. It
  raises cost, and its fees are **not** included in the run cost OpenBot reports.

> [!WARNING]
> `run_shell` runs whatever command a bot asks for, and `patch_file` applies whatever diff a bot
> hands it. **By default both run on the host as the
> server user**, with the server's privileges: the whole filesystem, the server environment and
> your provider API keys — unless `SHELL_USER` is set, which runs `run_shell` as that user with a
> minimal environment (this is what `compose.yaml` does); `patch_file` is **not** affected by it.
> The alternative is an **opt-in container mode**
> (`OPENBOT_SHELL_DOCKER=1`, environment only): each command and patch then runs in a per-thread
> **container** with its own filesystem and process tree, only a minimal environment, and no
> network at all (`--network none` by default, or the opt-in `egress` mode, which reaches an
> allowlist of hosts through a proxy and never the host or your LAN — see
> [the shell sandbox](shell-sandbox.md#network)). Either way it is not a full confinement: the kernel
> is shared, the thread's working directory is a shared mount, and the file tools, MCP servers and
> CLI bots still run as the server — as do `http_request` and `fetch_url`, which are
> **not** covered by the shell network policy. Grant `run_shell` or `patch_file` only to bots you
> trust with the workspace, and read [The shell sandbox](shell-sandbox.md) and
> [Trust model / security](../../README.md#trust-model--security) before you do.

## CLI-backed bots

Some bots are backed by a coding-agent CLI (for example `claude-code`) rather than
OpenBot's own tool loop. The editor changes shape for them:

- **Model** is passed to the CLI; empty uses the CLI's own default.
- **Access** is either **Read only** or **Read and edit files**, both scoped to the
  thread's working directory. Neither level can run commands.
- OpenBot's tools, skills and MCP servers **do not apply inside it**; the CLI uses its own
  tools, and OpenBot's per-tool approvals do not gate them.

The editor shows whether the CLI was found, its version, and its login state.

## Edit, disable and delete

- Click a bot on the **Bots** page to open it. Its page has three tabs: **Inbox**,
  **Memory** and **Settings**. **Settings** is the editor described above.
- **Enabled** (in the editor) controls whether the bot takes part at all. A disabled bot is
  not woken by mentions.
- **Cancel & purge** (in the bot page header) cancels its current run and drops everything
  queued in its inbox — the way out when a bot is stuck. The bot, its memories and its
  scratchpad are kept; nothing is deleted, so it is safe to run.
- **Delete bot** (at the bottom of the **Settings** tab) permanently removes the bot. It is
  refused while the bot still has an open run, so use **Cancel & purge** first if one is in
  flight. Reach for this — not **Cancel & purge** — when you mean to remove the bot for good.

## Where to go next

- Put the bot to work and understand hand-offs → [Threads and hand-offs](threads-and-handoffs.md).
- Decide what it should remember → [Memory and the scratchpad](memory-and-scratchpad.md).
- Add your own tools, or an MCP server → [README → Tools and plugins](../../README.md#tools-and-plugins)
  and [README → MCP servers](../../README.md#mcp-servers).
