<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="frontend/public/logo-lockup-dark.svg">
    <img src="frontend/public/logo-lockup-light.svg" alt="OpenBot" width="320">
  </picture>
</h1>

<p align="center">
  <b>An open-source, self-hosted platform for running a team of persistent AI bots.</b>
</p>

<p align="center">
  <a href="https://github.com/regnull/openbot/actions/workflows/ci.yml"><img src="https://github.com/regnull/openbot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB.svg?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/node-24%2B-5FA04E.svg?logo=nodedotjs&logoColor=white" alt="Node 24+">
</p>

<p align="center">
  <a href="docs/user-manual/README.md">User manual</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#demo-walkthrough">Demo</a> ·
  <a href="#concepts">Concepts</a> ·
  <a href="#trust-model--security">Security</a> ·
  <a href="#api">API</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#troubleshooting">Troubleshooting</a>
</p>

OpenBot is an open-source, self-hosted platform for running a team of persistent AI bots. Each
bot has a name, a description, and instructions that govern its behavior. Bots talk to humans and
to each other in shared threads, use pluggable tools, keep long-term memory, and can be reached by
external systems over HTTP. Chains of bots form workflows: for example, a Chief of Staff bot
delegates to an Engineer bot, the Engineer opens a pull request, a Reviewer bot reviews it, and a
QA bot tests it, asks a human for approval, and merges.

Everything in OpenBot — bots, humans, and external systems — is an **actor** with a persistent
inbox. Actors post messages into each other's inboxes through shared threads; a bot actor wakes up
when mail arrives, runs an LLM-driven agent loop with tools and memory, and replies, which in turn
delivers new mail and can wake the next bot. This uniform model is what lets a human, a bot, and a
webhook-driven external system all participate in the same conversation the same way.

<p align="center">
  <img src="docs/images/openbot-demo.gif" alt="OpenBot demo of the engineer bot writing a file" width="900">
</p>

<p align="center">
  The engineer bot writes a file in the workspace and replies in the thread.
</p>

> [!TIP]
> The easiest way to try OpenBot is to download the desktop app from the [latest release](https://github.com/regnull/openbot/releases/latest). There are builds for macOS (Apple Silicon and Intel, as `.dmg` or `.zip`) and Linux (x64 `.AppImage`). There is no Windows build yet, so on Windows follow the [Quick start](#quick-start) to run from source. The builds are unsigned, so check the release notes for how to open them the first time. The app needs [uv](https://docs.astral.sh/uv/) installed, and the first launch takes longer while it sets up Python. See [Running a packaged app](#running-a-packaged-app) for details.

## Features

- **Actor model runtime**: bots, humans, and external systems are all actors with inboxes; one
  run at a time per bot, with a global concurrency cap.
- **Multi-bot workflows**: user messages without an explicit bot mention go to the thread default
  bot (`@chief_of_staff` unless changed); bots hand off to each other with `@mention`, with a hop
  limit to prevent runaway bot-to-bot loops.
  - Only the first mention in a bot's reply wakes a bot, so a hand-off is always to one bot.
  - If the bot has newer messages waiting in the thread, the hand-off is held and delivered
    automatically once it catches up.
- **Tools**: built-in shell/file/HTTP tools rooted at a workspace directory, a plugin
  directory of your own Python tools, and tools from any [MCP server](#mcp-servers) (remote
  or stdio, with OAuth), all selectable per bot. `run_shell` can run its command in a
  per-thread container — opt-in, off by default — see
  [Trust model / security](#trust-model--security) and
  [Running shell commands in a container](#running-shell-commands-in-a-container).
- **Memory**: per-bot long-term memory (LangMem) that bots can search and update, with automatic
  background reflection after each run.
- **Approvals and questions**: bots can ask a human before taking a sensitive action
  (`ask_human`, or per-tool approval flags); the run pauses until a human answers.
- **External actors**: register an external system as an actor; it exchanges mail with the rest
  of OpenBot over a signed webhook or by polling the REST API.
- **Live UI**: React frontend with an Inbox, Threads, Bots, and Settings, updated over SSE.
- **Any SQL database**: SQLite by default, Postgres by changing one URL.
- **LangSmith tracing** out of the box.

## Quick start

Prerequisites: Python 3.12+ with [uv](https://docs.astral.sh/uv/) and Node 24+ with
[pnpm](https://pnpm.io/) 10. You will also want an LLM provider: an OpenRouter API key
(recommended), an OpenAI, Anthropic or xAI key, or a local [Ollama](https://ollama.com) server.

```bash
make setup            # uv sync (backend), pnpm install (frontend + Electron), copy .env.example -> .env
make dev               # backend on :8000, frontend dev server on :5173
```

Open http://localhost:5173. The first load shows a short setup wizard: pick a chat provider (paste a
key, or point at Ollama) and choose how memory search should work (embeddings through OpenRouter,
OpenAI or Ollama, or none). Both are stored encrypted in OpenBot's database and can be changed later under
Settings; nothing goes into `.env`. When the wizard completes, OpenBot seeds the human actor `@you`
and four demo bots: `chief_of_staff`, `engineer`, `reviewer`, `qa`.

For a task-by-task walkthrough of the app — creating bots, threads and hand-offs, memory,
scheduling, approvals, and inspecting bot work — read the **[user manual](docs/user-manual/README.md)**.

### Desktop app (Electron)

The Electron desktop app is an optional shell around the same frontend and HTTP/SSE API; the browser
app remains unchanged. The renderer has no Node integration and talks to the backend over the same
API as the browser; the preload bridge is intentionally minimal.

#### Developing the desktop app

```bash
make app            # starts the backend, Vite, and Electron together (alias: make electron)
make app -- --include-llm-call-details  # opt in to detailed model-call token data
make electron ROOT_DIRECTORY=~/src/myproject  # workspace ~/src/myproject, DB in ~/src/myproject/.openbot/
```

The development launcher (`scripts/electron-dev.sh`) runs its own backend on the first free port
from **8001** and its Vite server on the first free port from **5173** (override with
`ELECTRON_BACKEND_PORT` / `FRONTEND_PORT`; an explicit port that is taken is an error), so it can
run alongside `make run` on port **8000**, and points Electron at them. Because the ports are picked
per launch, several instances can run at once, as long as each has its own database:
`./openbot --root ~/src/a --db-root ~/src/a/.openbot` in one terminal and the same for `~/src/b` in
another. Without `--db-root`, `./openbot` uses `<root>/.openbot/openbot.db` if that file already exists
and `~/.openbot/openbot.db` otherwise. It runs without backend reload or Vite file watching, so
restart the app to pick up changes. The repository-root `openbot` launcher accepts the same
`--include-llm-call-details` flag. Electron and `./openbot` omit detailed per-LLM-call token data
by default; `make run` and the browser workflows keep it. The backend CLI itself takes
`--include-llm-call-details` / `--exclude-llm-call-details`. To run the processes by hand instead,
use `make backend`, `make frontend`, then `cd frontend && pnpm electron` (port 8000).

The packaged or development Electron app also accepts a `--backend_url` command-line flag to
point at a remote or alternative backend instead of the bundled one:

```bash
./OpenBot.app/Contents/MacOS/OpenBot --backend_url http://remote-host:8000
OpenBot.exe --backend_url http://remote-host:8000        # Windows
./OpenBot.AppImage --backend_url http://remote-host:8000  # Linux
```

When `--backend_url` is given the bundled backend is not started, and all API calls go to the
specified URL.  Any trailing slashes are stripped.  If the flag is omitted the app falls back to
its default behaviour (bundled backend or `OPENBOT_API_URL`/`OPENBOT_URL` environment variables).

#### Building a desktop app locally

```bash
make electron-release   # host-platform build under frontend/release/ (alias: make electron-package)
```

This needs Node 24+ and pnpm 10+. It builds the renderer, then runs electron-builder with the
repository's `electron-builder.yml`, producing the host platform's artifacts under
`frontend/release/`: `.dmg`/`.zip` on macOS, an AppImage on Linux, an NSIS installer
(`OpenBot Setup <version>.exe`) on Windows. Local builds are versioned
`<next version>-dev` (see [Versions](#versions)) so they can't be mistaken for a published release.
They are unsigned and not notarized unless signing credentials are configured.

electron-builder can also target another platform from macOS; extra arguments are passed through:

```bash
cd frontend
pnpm electron:package --linux          # Linux x64 AppImage
pnpm electron:package --mac --x64      # Intel Mac build on Apple Silicon
pnpm electron:package --mac --universal
pnpm electron:package --win --x64      # Windows x64 NSIS installer
```

On Windows, `make` is not needed: `cd frontend && pnpm electron:package` builds the installer
natively.

A local `make electron-release` bundles `backend/` from your working copy, untracked files included,
so don't hand those builds to other people; use `make github-release`, which builds from a clean
checkout.

#### Running a packaged app

The packaged app bundles the backend source and runs it with [`uv`](https://docs.astral.sh/uv/),
which must be installed on the machine. Besides `PATH`, the launcher
(`frontend/electron/backend-launcher.cjs`) checks `~/.local/bin`, `~/.cargo/bin` and Homebrew locations,
since apps started from Finder don't inherit your shell `PATH`; on Windows it checks
`%USERPROFILE%\.local\bin\uv.exe` (uv's own installer), `~\.cargo\bin`, WinGet and Scoop. The first
launch builds a Python environment and takes noticeably longer; a status page shows while the
backend starts or if it becomes unreachable.

By default everything lives in the app's own data directory, not in `~/.openbot` or the repository,
so a fresh install runs the setup wizard:

| | macOS | Linux |
|---|---|---|
| Data directory | `~/Library/Application Support/OpenBot/` | `~/.config/OpenBot/` |
| Database | `<data>/openbot.db` (+ `openbot.langgraph.db`) | same |
| Secret key | `<data>/secret.key`, created once a secret (provider key, MCP token) is stored | same |
| Workspace | `<data>/workspace/` | same |
| Logs | `<data>/logs/openbot.log`, `<data>/logs/backend-launcher.log` | same |
| Python venv | `<data>/venv/` | same |

To use a different location, set environment variables when launching. Apps opened from Finder or
the Dock get none of your shell's variables, so launch with `open --env` (quit the app first:
`open` only focuses an app that is already running):

```bash
# Workspace = ~/src/myproject, database = ~/src/myproject/.openbot/openbot.db
open --env OPENBOT_ROOT_DIRECTORY="$HOME/src/myproject" -a OpenBot

# Or place the database and workspace independently (four slashes: absolute path)
open --env DATABASE_URL="sqlite+aiosqlite:////path/to/openbot.db" \
     --env WORKSPACE_ROOT=/path/to/workspace -a OpenBot

# Or run the binary directly to keep its output in your terminal
OPENBOT_ROOT_DIRECTORY=~/src/myproject /Applications/OpenBot.app/Contents/MacOS/OpenBot
```

`OPENBOT_ROOT_DIRECTORY=$HOME` reuses `~/.openbot/openbot.db`, the database `./openbot` uses by
default. Logs and the venv stay in the data directory either way. The packaged
backend listens on port 8000 (override with `OPENBOT_BACKEND_PORT`); set `OPENBOT_URL` to an
HTTPS OpenBot deployment to use a remote instance instead of the bundled backend.

Neither development nor the packaged app needs CORS. In development the renderer reaches the
backend through Vite's `/api` proxy. The packaged app serves the built UI from its own
`app://openbot` origin and forwards `/api` to the bundled backend from the Electron main process
(`frontend/electron/scheme.cjs`), so the renderer is same-origin with its API there too and the
backend stays reachable only from the app.

#### Versions

Versions are `major.minor.build`:

- `major.minor` lives in the repository-root `VERSION` file (e.g. `0.1`) and is edited by hand;
  commit the change before releasing.
- `build` is automatic: one past the highest `vX.Y.N` release tag, and it never resets. Bumping
  `VERSION` from `0.1` to `0.2` after `v0.1.7` makes the next release `0.2.8`.
- `node frontend/scripts/version.cjs` prints the next version. It refuses a `VERSION` that would
  sort below the latest release.

The version is injected at build time; nothing in `package.json` is rewritten. It shows up in the
artifact file names, the macOS About box, and `app.getVersion()`.

#### Releasing to GitHub

Prerequisites: [`gh`](https://cli.github.com/) logged in (`gh auth login`) with push access, Node
24+, pnpm 10+.

```bash
git checkout main && git pull        # releases are cut from a clean, pushed main
make github-release DRY_RUN=1        # optional: build everything, publish nothing
make github-release                  # build and publish vX.Y.N
```

`make github-release` (`scripts/github-release.sh`):

1. Checks that tracked files are clean, you are on `main`, `HEAD` matches `origin/main`, `HEAD`
   isn't already a released `vX.Y.N` tag, and the release doesn't already exist. With `DRY_RUN=1`
   the branch, sync and already-released checks only warn, so you can try a release off a feature
   branch or rebuild a released commit.
2. Computes the next version from `VERSION` and the latest tags.
3. Builds from a temporary `git worktree` of `HEAD`, so untracked files such as
   `backend/secret.key` never end up in a public download.
4. Builds macOS arm64 and x64 (`OpenBot-X.Y.N-mac-<arch>.dmg`/`.zip`), Linux x64
   (`OpenBot-X.Y.N.AppImage`) and Windows x64 (`OpenBot Setup X.Y.N.exe`), kept under
   `frontend/release/vX.Y.N/`.
5. Creates the GitHub release with generated notes and uploads the builds. GitHub creates the
   `vX.Y.N` tag at the built commit as part of the release, so a failed build leaves no stray tag.

Release builds are unsigned; the release notes tell testers how to open them (on macOS, right-click
the app and choose **Open** the first time, or run
`xattr -dr com.apple.quarantine /Applications/OpenBot.app`; on Linux, `chmod +x` the AppImage; on
Windows, SmartScreen warns about the unsigned installer: choose **More info**, then **Run anyway**).

### Production-style run

For a single-process, production-style run that serves the built frontend from the backend on
port 8000:

```bash
make run               # builds frontend/dist, then serves it from the FastAPI app on :8000
```

### Backend in Docker

The backend runs in a container and the UI stays on the host. Shell commands run as a separate
`shell` user without the server's environment, so they can't read provider keys, `secret.key` or
the database (see `docs/superpowers/specs/2026-09-29-shell-sandbox-design.md`).

```bash
echo "OPENBOT_API_KEY=$(openssl rand -hex 24)" >> .env   # required, see the design note
docker compose up --build                                # backend on 127.0.0.1:8000
```

Then start the desktop app with `--backend_url http://127.0.0.1:8000`, or run `make frontend`.
Bots work in `./workspace`, and state is in a Docker volume (`openbot-data`). Set `OPENBOT_PORT`
if 8000 is taken. Shell commands still have network access. On Linux, create `./workspace`
yourself before the first start, or Docker creates it owned by root.

> A backend in Docker needs the host Docker socket to start the command containers, and that socket is
> **not** part of this file. Shell commands in the plain `docker compose up` above therefore do
> **not** get the [shell sandbox](docs/user-manual/shell-sandbox.md) — they cannot reach a daemon to
> start their container in.
>
> To have the sandbox *and* the backend in Docker, opt in to the socket explicitly, by naming the
> second file — and read what it means first:
>
> ```bash
> OPENBOT_HOST_WORKSPACE="$PWD/workspace" \
>   docker compose -f compose.yaml -f compose.shell-optin.yaml up --build
> ```
>
> `compose.shell-optin.yaml` mounts `/var/run/docker.sock` into the backend and tells OpenBot how its
> `/workspace` lines up with the host's (`OPENBOT_SHELL_DOCKER_HOST_PATHS`, with
> `OPENBOT_HOST_WORKSPACE` required so the host path is stated rather than guessed). **This backend can
> own your host:** anything that can talk to `dockerd` can start a privileged container and mount `/`,
> so the shell sandbox confines nothing against the server that holds the socket. That is exactly why it
> is a separate file named with `-f` and not part of `compose.yaml`. Without a mapping — a containerised
> backend holding the socket and nothing saying where its paths live on the host — OpenBot refuses to
> start rather than mount the host's `/workspace`. See [The host Docker
> socket](docs/user-manual/shell-sandbox.md#the-host-docker-socket).

## Demo walkthrough

The seeded bots are set up to run a small software workflow end to end against a real git
repository, using the [`gh`](https://cli.github.com/) CLI.

<p align="center">
  <img src="docs/images/openbot-screenshot.png" alt="OpenBot Screenshot" width="900">
</p>

1. Clone a repository you can push to into `workspace/` (the default `WORKSPACE_ROOT`), and make
   sure `gh auth status` succeeds from that directory — the bots shell out to `git` and `gh`.
2. Start OpenBot (`make dev` or `make run`) and open the UI.
3. Start a new thread (its default bot is `@chief_of_staff` unless you change it), then send:

   > Add a `--version` flag to the CLI and open a PR.

   ```mermaid
   flowchart LR
     you(["@you"]) -->|request| cos["@chief_of_staff"]
     cos -->|delegates| eng["@engineer"]
     eng -->|opens PR| rev["@reviewer"]
     rev -.->|feedback| eng
     rev -->|hands off| qa["@qa"]
     qa -->|asks for approval| you
     you -.->|approve| qa
     qa -->|merges PR| done(["merged"])
   ```

4. Watch the hand-off: Chief of Staff delegates to `@engineer`, who implements the change, opens
   a PR, and mentions `@reviewer`; the reviewer reviews the diff with `gh pr diff` and mentions
   `@qa` (or sends feedback back to `@engineer`); QA checks out the branch, runs the tests, and
   asks you for approval before merging.
5. When QA's question shows up in the **Inbox**, open it and approve. QA merges the PR and
   reports back.

## Concepts

| Term | Meaning |
|---|---|
| **Actor** | Any participant with a persistent inbox: a bot, the human (`@you`), or an external system. |
| **Inbox** | An actor's queue of items (`message`, `question`, `resume`) waiting to be processed or acknowledged. |
| **Thread** | A conversation with a set of actor participants, a default bot, and a working directory for thread tools. Messages are posted into a thread and routed to inbox items for explicit bot mentions, or to the default bot when a user message has no explicit bot mention. |
| **Run** | One execution of a bot's agent loop, triggered by a batch of queued messages or by resuming after a question/approval. |
| **Hop** | A counter on bot-to-bot messages; bot replies increment it, human/external messages reset it to 0. Once `MAX_BOT_HOPS` is reached, further bot-to-bot delegation is blocked in that thread until a human message resets it. |
| **Approval** | A pause requested by a tool (`ask_human`, or a tool flagged for approval) that turns into a `question` inbox item for the human and any external participants; the bot resumes once it is answered. |
| **Memory** | Per-bot long-term memory in the LangGraph store, searchable and updatable by the bot, refreshed by a background reflection step after each run. Nothing is ever purged. |

For how these pieces fit together inside the backend, see [docs/architecture.md](docs/architecture.md).

## Trust model / security

> [!WARNING]
> OpenBot is built for a **single trusted operator running it on their own machine**. There is no
> login, no user accounts, and no privilege separation. Anyone who can reach the HTTP port and anyone
> who can get a bot to run a tool has, in practice, the privileges of the server process. Read this
> before exposing OpenBot to a network or pointing a bot at untrusted input.

- **`run_shell` can run in a per-thread container — opt-in, off by default.** With
  `OPENBOT_SHELL_DOCKER=1` (environment only), the command `docker exec`s into a container scoped to
  the thread: its own filesystem, process tree and a network that is off unless you opt into the
  `egress` mode (which reaches an allowlist of hosts through a proxy, never the host or your LAN),
  and only a minimal environment — not the server's, not your provider keys. It is **not** a full
  confinement: the container shares the kernel, the thread's working directory is a shared bind
  mount, and the file tools, MCP servers and CLI bots still run as the server (as do
  `http_request`/`fetch_url`). A backend running on the host gets the sandbox against the host's own
  daemon; one in Docker gets it only by mounting the host socket via
  [`compose.shell-optin.yaml`](#backend-in-docker), which is **not** part of `compose.yaml` and means
  the backend can own your host (see [The host Docker
  socket](docs/user-manual/shell-sandbox.md#the-host-docker-socket)). Without either,
  `run_shell` runs on the host as before — as the server user, or as `SHELL_USER` with a minimal
  environment. See [Running shell commands in a container](#running-shell-commands-in-a-container)
  and the [shell sandbox](docs/user-manual/shell-sandbox.md).
- **A CLI bot is governed by its CLI, not by OpenBot.** A bot on the `claude-code` provider (see
  [Bots backed by a coding agent CLI](#bots-backed-by-a-coding-agent-cli)) uses the CLI's own tools,
  and OpenBot's per-tool approvals don't apply to them. What it may do is set by the bot's
  permission level, which OpenBot enforces through the CLI's restricted mode: reading the thread
  working directory by default, or also changing files there. Neither level can run commands. The
  confinement is the CLI's, not OpenBot's.
- **Only the file tools are path-confined.** `read_file`, `write_file` and `list_files` resolve
  every path against the thread working directory (the selected subdirectory of `WORKSPACE_ROOT`,
  or `WORKSPACE_ROOT` itself by default) and reject anything that escapes it (`../`, absolute paths,
  symlinks out). That confinement is real, and `run_shell` no longer bypasses it the way it once
  did: the [shell sandbox](docs/user-manual/shell-sandbox.md) mounts only this directory into the
  command's container, so a command cannot read the rest of the host's files.
- **`http_request` and `fetch_url` are unrestricted.** Any URL, any method — including private
  network ranges and `localhost`. A bot can therefore call OpenBot's own API on the loopback
  interface, which is **unauthenticated unless `OPENBOT_API_KEY` is set**: it could create or edit
  bots, post messages as other actors, or answer its own approval questions. Setting
  `OPENBOT_API_KEY` closes that loop only as long as the key is not in the environment the shell
  tool inherits — and the [shell sandbox](docs/user-manual/shell-sandbox.md) keeps it out of a
  command's environment. Nor does the [Network policy](#network-policy) below apply to them: they
  run in the backend, so restricting the sandbox's egress does not restrict these two tools.
- **The `?api_key=` query-string fallback leaks.** Browsers cannot set headers on an SSE
  (`EventSource`) connection, so `/api/v1/events` accepts the key as a query parameter and the
  frontend uses it. Query strings routinely end up in reverse-proxy access logs, browser history
  and `Referer` headers — treat `OPENBOT_API_KEY` as a low-assurance secret, not a real
  credential, and rotate it if such logs are shared.
- **Prompt injection is a live path to all of the above.** A bot that reads a web page, a PR diff,
  or a message from an external actor can be instructed by that content. With `run_shell` enabled
  this is remote code execution inside the thread's container (see the
  [shell sandbox](docs/user-manual/shell-sandbox.md)), still able to touch the thread's workspace.
  Give each bot the smallest tool set that does its job, use the
  per-tool approval flags for anything destructive, and do not run OpenBot against repositories or
  URLs you do not trust.

> [!TIP]
> Practical guidance: bind to `127.0.0.1`, keep it off shared networks, set `OPENBOT_API_KEY` even
> locally, and run it as a dedicated low-privilege user (or in a VM/container) if bots have
> `run_shell`. [Backend in Docker](#backend-in-docker) does the container part and keeps shell
> commands away from the server's keys; [Running shell commands in a
> container](#running-shell-commands-in-a-container) puts each thread's commands in their own
> container. The file tools are still unconfined by either.

## Running shell commands in a container

`run_shell` can run each thread's commands inside a Docker container instead of on the host, and
`patch_file` applies its diff in that same container. It is
**off by default** and turned on only through the environment — deliberately not through the settings
API, so a bot cannot switch its own sandbox off:

```sh
OPENBOT_SHELL_DOCKER=1            # turn it on (off unless this is set)
OPENBOT_SHELL_DOCKER_IMAGE=ghcr.io/regnull/openbot-shell:latest  # any image with bash and setsid (see below)
OPENBOT_SHELL_DOCKER_UID=1000     # uid the command runs as; defaults to the server's
OPENBOT_SHELL_DOCKER_GID=1000     # gid the command runs as; defaults to the server's
OPENBOT_SHELL_DOCKER_HIDDEN_FILES=secret.key,.env # extra workspace files to mask; comma-separated
OPENBOT_SHELL_DOCKER_HOST_PATHS= # only for a containerised backend with the host socket; `see=on-host` pairs
OPENBOT_SHELL_DOCKER_NETWORK=none  # "none" (default) or "egress" — see the network section below
OPENBOT_SHELL_DOCKER_EGRESS_NETWORK=openbot-egress # the internal network "egress" uses
OPENBOT_SHELL_DOCKER_ALLOW_HOSTS=github.com,pypi.org # hosts the egress proxy may reach; default: common ones
OPENBOT_SHELL_DOCKER_CPUS=2       # CPU bound for the container's commands (default 2)
OPENBOT_SHELL_DOCKER_MEMORY=2g    # memory ceiling, Docker's format (default 2g)
OPENBOT_SHELL_DOCKER_PIDS_LIMIT=512 # processes/threads allowed in the container (default 512)
OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT=900 # seconds before an unused container is swept away (default 900)
OPENBOT_SHELL_DOCKER_GITHUB_TOKEN= # fine-grained GitHub token scoped to the repos a sandbox may touch (off unless set)
OPENBOT_SHELL_DOCKER_GIT_IDENTITY= # author for commits made in the sandbox; default: OpenBot Shell <openbot-shell@users.noreply.github.com>
```

The tool's arguments, result format and output cap are the same as on the host, so nothing on the
model side changes. One long-lived container is created per **thread** on its first command and
reused — a clone or an installed dependency from one command is still there for the next. The one
exception is a mask: masks are fixed when a container is created, so if a file the plan hides appears
in the workspace afterwards (the server writing `secret.key`, or a bot writing a `.env`), the next
command runs in a replacement and anything the old container held in `/tmp` is gone with it. Idle
threads never start one, the container for a deleted thread is removed, a container unused for
`OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT` seconds (default 900) is swept away, and containers left behind by
a restart are adopted if their thread still exists and removed otherwise. The restart sweep only
touches containers **this server** created: each container records a server identity label derived
from the state directory and database, so two OpenBot servers sharing one Docker daemon never reap
each other's sandboxes, and a container whose label is missing or unreadable is left alone rather
than removed.

### What is confined

- **The filesystem.** Only the thread's working directory is mounted, at `/workspace`, which is also
  the command's working directory. There is no chroot, but nothing else from the host is there: not
  the server's home, not the database, and the server's `secret.key` is masked where it resolves inside
  the mount (see below). The backend's own `/proc` is in another pid
  namespace, so its environment is not readable either.
- **The environment.** The command gets the image's own environment plus a small allowlist (`PATH`,
  `HOME`, `USER`, `LOGNAME`, `LANG`). The server's environment — provider keys, `SECRET_KEY`,
  `OPENBOT_API_KEY` — is never forwarded. A value a command legitimately needs is passed in
  explicitly; the one secret the mode can deliver, the opt-in GitHub token, never touches an
  environment variable on the way in (see [Git credentials in the sandbox](#git-credentials-in-the-sandbox),
  which also lists what a credential *does* reach). Use an image that does not bake secrets into
  `ENV`.
- **The database and the server's own key files, wherever they land in the mount.** A thread's
  working directory may be any absolute or `~/` path, so the server's state directory is *not*
  assumed to be `<workspace>/.openbot`:
  the state directory's resolved position is masked wherever it lands inside the mount, and the
  conventional `<workspace>/.openbot` (another instance rooted here) is masked too. Both are replaced
  by an empty tmpfs — the real directory and the real files on the host are untouched, and a state
  directory that does not exist yet is created empty by the mask (Docker's own behaviour for a tmpfs
  target) so that a database or `secret.key` written later cannot appear inside the running container.
  The server's own key files are masked the same way: `SECRET_KEY_FILE` (default `./secret.key`) and
  the legacy `MCP_TOKEN_KEY_FILE` are resolved and masked wherever they land inside the mount, because
  they sit *beside* the state directory rather than inside it. A mask is fixed when a container is
  created, and the server writes its key file lazily — on the first secret it stores — so the masks are
  re-computed before every command and a container that predates a key file is **replaced** rather than
  reused: the command never runs in a container that hides less than the current plan asks for. That is
  judged from the mask record each container carries: a container that records none at all — from
  before the record existed — is replaced at startup, and one that records others is replaced on its
  next command, before that command runs. The same judgement is made when the name is found taken
  while a container is being created. A key file is masked only once it exists — masking an absent path makes
  Docker create a mode-000 file on the host, which would break the server's own key generation — and a
  mask is never created for a path that does not exist. What is masked is each *configured* path and
  each configured hidden name, not every file that happens to share a name somewhere under the mount:
  a copy of `secret.key` an operator left in some other subdirectory (say `<mount>/secrets/secret.key`)
  is **not** masked.
  `OPENBOT_SHELL_DOCKER_HIDDEN_FILES` masks named files inside the workspace as well, by mounting
  `/dev/null` over them; an absolute path, or a name relative to the thread's workspace (the
  documented default), to `WORKSPACE_ROOT`, or to the server's own working directory where the server
  reads `.env` from — a relative name is masked under *every* one of those bases that exists, not just
  the first. Paths outside the mount are unreachable and need no mask. A mount that *is* the server's
  state directory, or that the thread's own working directory resolves to, is **refused** rather than
  started, and so is a configured hidden name that resolves to no path at all (it would hide nothing
  while appearing to). A configured *key file* that resolves to the mount root itself is skipped
  rather than refused, because the file is not something this mode can hide: the mount is what the
  command runs in.
- **The server's home.** A mount that is the home directory, or contains it (`working_directory="~"`
  is a supported value), is **refused**: the whole home — dotfiles, `~/.ssh` — would otherwise be in
  the command's reach, and no mask can cover it.
- **The network.** With the default mode, `--network none`: no route out of the container at all. The
  opt-in `egress` mode allows a command to reach named hosts through a filtering proxy; see
  [Network policy](#network-policy) below. In **both** modes the command has no route to the host, to
  the operator's LAN, or to OpenBot's own API — the backend's HTTP API is *not* reachable from inside
  the sandbox.
- **A timeout or a cancel stops everything.** The command runs in its own process group inside the
  container, so a timeout or a cancelled run kills the whole tree — the command *and* whatever it
  started. Killing the `docker` client alone would not, so if the tree cannot be reached the
  container itself is removed and the next command starts a fresh one.
- **Failures fail closed.** Docker missing or unreachable, a missing or unusable image, a workspace
  path Docker does not share, a refused mount (the server's home, the state directory itself, or a
  hidden name that resolves to no path), or a kill that cannot reach the command tree all come back
  as `error: ...`. The command is **never** run on the host instead.
- **A runaway command is bounded.** The container is created with `--cpus`, `--memory` and
  `--pids-limit` (defaults 2 CPUs, 2 GiB, 512 processes — the values measured to run this
  repository's own test suite inside the container), and a command killed by one of them is reported
  to the model as a resource-limit error naming the limit, not as a bare exit code. An ordinary
  `kill -9` is not reported that way. Disk is **not** bounded: the workspace is a bind mount that
  grows with the host filesystem.
- **The container is unprivileged.** It is created as a non-root user (`--user
  OPENBOT_SHELL_DOCKER_UID:GID`) with `--cap-drop ALL` plus only the capabilities a shell needs, and
  `--security-opt no-new-privileges`, so a setuid or setcap binary inside it gains nothing.

The command runs as `OPENBOT_SHELL_DOCKER_UID:GID` (the server's uid/gid by default) so files it
writes into the shared workspace keep the operator's ownership. The image must have `bash` and
`setsid` — checked once when the container is created, so a wrong image fails at the first command
with a message that says so.

The shipped default is `ghcr.io/regnull/openbot-shell:latest`
([`docker/shell-sandbox.Dockerfile`](docker/shell-sandbox.Dockerfile)), which carries the tools the
seeded bots reach for — `bash`, `git`, `gh`, `curl`, Python, `patch` and `rg` — so the demo
walkthrough above works from start to finish in a sandbox. It is **284 MB on arm64 and 259 MB on
x64** (both variants of the same Dockerfile; one build covers both, because `gh` comes from GitHub's
own apt repository, which publishes `amd64` and `arm64` packages). Build it with `make shell-image`
for the host, or `make shell-image-push` to rebuild and publish both architectures.

> **The published ref only exists after a push to `main`.** `.github/workflows/shell-image.yml`
> publishes the image when the Dockerfile (or that workflow) changes on `main`, so between this
> release and that first run the package is absent and a default install's first command reports
> `Head "https://ghcr.io/v2/regnull/openbot-shell/manifests/latest": denied`. GHCR also makes a new
> container package **private**, which refuses a pull the same way, so the package needs its
> visibility changed once. Until it is reachable, either `make shell-image` (builds the same image
> locally under the same tag) or set `OPENBOT_SHELL_DOCKER_IMAGE` to an image you already have. The
> sandbox's own error names these remedies, so the first command says what to do rather than just
> `denied`.

Point `OPENBOT_SHELL_DOCKER_IMAGE` at your own image to replace it; an empty value means the shipped
default, so the default path is unchanged when the setting is unset. Any image with `bash` and
`setsid` works — `python:3.14-bookworm` and `debian:bookworm-slim` (with `util-linux` for `setsid`) do;
`busybox` and `alpine` do not (no `bash`) — but an image without `gh` cannot open a pull request and
one without `git` cannot commit, so the rest of this section assumes the shipped default.

### Git credentials in the sandbox

A sandbox that can commit can also push, which needs a credential. One is **opt-in** and **off by
default**, because a credential in a sandbox is a credential any command in that sandbox can use:

```sh
OPENBOT_SHELL_DOCKER_GITHUB_TOKEN=github_pat_…   # fine-grained, scoped to the repos a sandbox may touch
OPENBOT_SHELL_DOCKER_GIT_IDENTITY='My Bot <bot@example.com>'   # optional; see below
```

Create it as a **fine-grained personal access token limited to the repositories you choose** — that
limit, not this setting, is what keeps the sandbox's reach small. (`contents: write` and
`pull requests: write` are enough for the walkthrough above.) The token is the *only* credential the
sandbox gets: the host's `~/.ssh` and `~/.config/gh` are never mounted, and no git config file is
written inside the container either.

How the token is delivered matters more than that it is:

- **Not through the environment of `docker run`.** A `-e GH_TOKEN=…` would sit in the container's
  `Config.Env`, where `docker inspect` prints it.
- **Not through the argv of `docker exec`.** A `docker exec -e GH_TOKEN=…` would sit in the host
  `docker` client's process arguments, where `ps` prints it for any user on the host.
- Instead, the value is written **over stdin** into a **tmpfs** inside the sandbox
  (`/run/openbot-shell-env`), as the sandbox user, directory mode 700 and file mode 600 — so **root
  inside the container cannot read it** either. The command's own shell sources that file before
  `exec`ing, so `gh` sees `GH_TOKEN` and `git` reaches `gh`'s credential helper through git's
  environment interface (`GIT_CONFIG_*` pointing at `gh auth git-credential`, with
  `GIT_CONFIG_GLOBAL` at `/dev/null`).

The token is a `SecretStr` in the server's settings, so a stray `repr`, traceback or `model_dump`
prints `**********`. The plan a container records — on a label and in the startup log line — notes
only *that* a credential exists (`git_credential=1`), never the token or a hash of it. Whether there
is anything to deliver is part of the plan a container is compared against, so turning the token on
replaces an existing container (its recorded plan said `git_credential=0`), while rotating the token
reuses it, because delivery happens per command.

The identity is **not** opt-in the way the token is: it has a default
(`openbot-shell@users.noreply.github.com`), so the environment file and its tmpfs are delivered to a
default sandbox too, and the sourcing wrapper is the default wrapper. Only the token is absent until
you set it.

Commits also need an author, and the sandbox has no git config, so `OPENBOT_SHELL_DOCKER_GIT_IDENTITY`
(default `OpenBot Shell <openbot-shell@users.noreply.github.com>`) is delivered the same way and used
for `GIT_AUTHOR_*`/`GIT_COMMITTER_*`. It is not a secret, so it is plain text. Both settings are
env-only, like the rest of the `OPENBOT_SHELL_DOCKER_*` group: they are not exposed by the settings
API, so a bot cannot hand itself the operator's access.

What a credential does **not** do: it does not add a network route (the default `none` mode still
applies — see [Network policy](#network-policy)), and it does not appear in logs, in run events or in
the workspace. Only commands and patches run in the sandbox can use it.

### What is not confined

This is a prototype (issue #449); the design note is
[`docs/superpowers/specs/2026-12-31-shell-container-design.md`](docs/superpowers/specs/2026-12-31-shell-container-design.md).
Still shared or unaddressed:

- **The kernel and the host Docker daemon.** The container shares the host kernel, and anything that
  can reach `dockerd` can start a privileged container. On the shipped setup the backend runs on the
  host, so the socket is not inside a container at all. Mounting the host socket into a containerised
  backend — what [`compose.shell-optin.yaml`](#backend-in-docker) does — gives every bot host control,
  which is why that file is opt-in, separate and **not** part of `compose.yaml`, and why the sandbox
  confines nothing once it is in play: the socket *is* the host.
- **The workspace path the daemon resolves, when the backend is in a container.** A bind mount's source
  is resolved on the *host*, so a containerised backend given the host socket must be told how its
  `/workspace` lines up with the host's (`OPENBOT_SHELL_DOCKER_HOST_PATHS`). With a mapping set, a
  workspace path no pair covers is **refused**; with the socket mounted and no mapping configured at
  all, OpenBot refuses to *start* rather than run commands against a path the operator did not choose.
- **Resources, except disk.** CPU, memory and process count are bounded as of #451 (see the limits
  above), and a container unused past `OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT` is swept away. **Disk is
  not** — the workspace is a bind mount that grows with the host filesystem.
- **The file tools and MCP servers.** They still run in the backend process with the
  backend's access. `run_shell` and `patch_file` are the two tools that move into the container;
  `http_request`/`fetch_url` and the MCP servers do not.
- **`http_request` and `fetch_url`.** These run in the **backend process**, not in the container, and
  are **not** covered by the shell network policy: they still use the backend's own network access and
  can reach anything the backend can. In `egress` mode this is the sharp edge to know about — a
  command cannot reach `evil.example.com`, but a bot with `http_request` can. Confining them is a
  separate change, not part of this issue.
- **The workspace itself.** Host and container share the mount, so a command can change files the
  file tools (and other threads on the same workspace) see.
- **A configured GitHub credential, within its own token's scope.** This is the one deliberate
  exception to "the server's secrets never reach the sandbox", and it is worth being blunt about: once
  `OPENBOT_SHELL_DOCKER_GITHUB_TOKEN` is set, **every** `run_shell` command in **every** container of
  that server can read the full token (the file is per-container, not per-thread-task) and can push to
  any repository that token covers. The confinement is the token's fine-grained repository scope, so
  pick it narrowly; unset means no credential exists in the sandbox at all. It is never in logs, run
  events, `docker inspect`, `ps` or the workspace — but it is readable by the commands it is meant for.

### Network policy

`OPENBOT_SHELL_DOCKER_NETWORK` picks one of two modes (issue #450):

- **`none`** (the default). The container is started with `--network none`: no route out at all — not
  the internet, not the host, not the operator's LAN, not OpenBot's own API.
- **`egress`**. The container joins a Docker network that **must be `--internal`**, so the kernel still
  gives it no route to the host, the LAN or OpenBot's API. The way out is an allowlisting proxy that
  OpenBot runs as a small sidecar container on that network; the command reaches the internet *through*
  it, and the proxy resolves a name itself and refuses any address that is not globally routable, so a
  name that resolves to a private address is refused rather than dialled. The proxy is the only way
  *out* — but it is not the only other member: every egress-mode thread's container is on that network
  too, so a command can reach a sibling thread's container address directly, without the proxy and with
  no blocked-host note. The internal network confines the outside (host, LAN, OpenBot's API); it does
  not isolate threads from one another.

Create the network first, once:

```sh
docker network create --internal openbot-egress
```

Then:

```sh
OPENBOT_SHELL_DOCKER_NETWORK=egress
OPENBOT_SHELL_DOCKER_EGRESS_NETWORK=openbot-egress        # the network above
OPENBOT_SHELL_DOCKER_ALLOW_HOSTS=github.com,api.github.com,pypi.org,files.pythonhosted.org
```

`ALLOW_HOSTS` is a comma-separated list of host names. An entry matches that host and its subdomains
(`github.com` also allows `api.github.com`); matching is case-insensitive and ignores a trailing dot.
Empty means a built-in list of the hosts a checkout or a package install needs (GitHub, PyPI, the npm
registry and the Debian mirrors). Only ports 22, 443 and 9418 are allowed. The proxy is per network,
reused across threads and commands, and replaced when the allowlist changes.

Why a proxy rather than just switching the network on: a plain bridge network does not confine
anything. Measured on a plain bridge, a command reached `host.docker.internal` and the operator's LAN
address — so "turn the network on" would have made OpenBot's own API reachable from every sandboxed
command. An internal network plus an allowlisting proxy is the smallest thing that grants the
destinations a build needs without granting those. Because the kernel enforces the internal part, a
misconfigured network cannot silently widen the policy: a network that is missing, or is not
`--internal`, is **refused** and the command comes back as `error: ...` rather than running somewhere
the operator did not ask for.

The internal network confines the outside, not the threads inside it: every egress-mode thread's
container is on it, so a command can reach a sibling thread's container address directly. See "What is
not confined" in the [user manual](docs/user-manual/shell-sandbox.md) — a network per thread is a
follow-up.

When the proxy refuses a host, the result carries a note naming what was blocked and what may be
reached, so the model can act on it instead of retrying:

```
error: ...
the sandbox refused outbound traffic:
the shell sandbox's egress proxy blocked:
  host 'evil.example.com' is not in the shell sandbox egress allowlist
(only api.github.com, github.com, pypi.org may be reached; see OPENBOT_SHELL_DOCKER_ALLOW_HOSTS)
```

This policy covers `run_shell` commands only. `http_request` and `fetch_url` run in the backend
process and are **not** confined by it (see "What is not confined").

### Testing it

The default suite does not need Docker: `backend/tests/test_shell_container.py` fakes the daemon and
covers the arguments, the environment allowlist, the masks, the network policy (modes, the plan
signature, the fail-closed checks, the block note) and every fail-closed path.
`backend/tests/test_shell_egress_proxy.py` covers the allowlist and address rules of the proxy itself
with no daemon at all. The checks that need a real daemon are in
`backend/tests/test_shell_container_live.py` under the opt-in `docker` marker, which the default
`addopts` *deselects* — CI does not run them. They create the internal and plain networks they need
and remove them afterwards:

```sh
cd backend && uv run pytest -m docker     # starts real containers; needs a Docker daemon and network
```

To run against a different image, set `OPENBOT_TEST_IMAGE`.

## Tools and plugins

Bots select from a registry of built-in tools (`run_shell`, `patch_file`, `read_file`, `write_file`,
`list_files`, `search_code`, `http_request`, `fetch_url`, `todo_write`) plus a handful of
core tools every bot always has (`list_bots`, `ask_human`, `read_history`,
`recall_messages`, and LangMem's `manage_memory`/`search_memory`).

`todo_write` gives a bot a todo list for the thread it is working in. The bot rewrites the whole
list on each call; the list is saved per thread and bot, shown live above the composer in the
thread view, and given back to the bot on its later runs in that thread. The seeded engineer has it.

`run_shell` runs `bash -lc`. On Windows, it and `patch_file` use the `bash.exe` and `patch.exe` of
[Git for Windows](https://git-scm.com/download/win), found next to `git` on `PATH` or in its standard
install locations. `System32\bash.exe`, the WSL launcher, is never used. Without Git for Windows both
tools return an error that says to install it.

To add your own tools, drop a Python file with one or more
[`@tool`](https://python.langchain.com/docs/concepts/tools/)-decorated functions into `TOOLS_DIR`
(default `./tools`) — every module-level `BaseTool` in that directory is loaded automatically.
See `tools/example_tools.py`:

```python
from langchain.tools import tool


@tool
def get_time() -> str:
    """Return the current UTC time in ISO-8601 format."""
    ...
```

`GET /api/v1/tools` lists every loaded tool and any load errors.

### Bots backed by a coding agent CLI

A bot can run its turns through a coding agent CLI installed on the machine instead of an
OpenBot-managed model, so it uses the login you already set up for that CLI. The bot still lives in
threads, streams into the run card, hands off with `@mentions` and can be stopped like any other.
Claude Code, Hermes and OpenCode are supported; other CLIs can be added as adapters
(`backend/openbot/runtime/cli_agents`). Install the CLI and log in once in a terminal. The bot editor
then offers each of them as a provider, with the model and access level below, and shows where it
found the CLI, its version and whether it is logged in. The same through the API:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/bots -H 'Content-Type: application/json' -d '{
  "handle": "coder", "name": "Coder", "provider": "claude-code",
  "model": "sonnet", "model_settings": {"permission": "read-only"}}'
```

- `model` is passed to the CLI; empty means the CLI's own default.
- `model_settings.permission` has two levels. `read-only` (default): the CLI gets its `Read`,
  `Grep` and `Glob` tools and nothing else. `edit`: also `Edit`, `Write` and `NotebookEdit`.
  Both run in the CLI's restricted mode (Claude Code 2.1.248 or later): the file tools stay inside
  the working directory, there is no tool that runs commands or fetches from the web, and your own
  Claude settings, allow rules, hooks and MCP servers are not loaded, nor the directory's. There is
  no level that turns the CLI's permission checks off. A bot that has to run tests needs another
  bot with `run_shell` to do that for it.
  Hermes and OpenCode get the same two levels mapped onto their own permission names: both allow
  reading inside the working directory, `edit` adds writing there, and neither ever allows a command,
  a sub-agent, a web fetch or a path outside the working directory — not even at `edit`.
- `model_settings.timeout_seconds` overrides `CLI_AGENT_TIMEOUT` for this bot.
- The CLI runs in the thread's working directory. Follow-up turns in a thread resume its session.
- Claude Code takes the system prompt through `--append-system-prompt-file`. OpenCode has no such
  flag, so for OpenCode (and Hermes) OpenBot prefixes the system prompt onto the prompt it writes to
  the CLI's stdin: the model still sees one conversation, with the bot's instructions first.
- OpenBot starts the installed executable and never reads its credential files or keychain. The
  CLI uses its own login. OpenBot removes its own settings and keys from the CLI's environment,
  including an `ANTHROPIC_API_KEY` configured for OpenBot's Anthropic provider: passed on, it would
  make the CLI bill that key instead of your subscription.
- OpenBot's own tools (`ask_human`, memory, scheduling, MCP servers configured here) are not
  available inside the CLI. Thread titles and memory extraction for such a bot use the default
  provider, when one is configured.

### MCP servers

Bots can also use tools from [Model Context Protocol](https://modelcontextprotocol.io) servers
(Linear, Slack, GitHub, filesystem, anything that speaks MCP). Servers are configured in
Settings → MCP servers → Add server and stored in the database:

- **Remote (HTTPS)**: the URL where the server accepts MCP requests, plus optional headers such as
  `Authorization=Bearer ${LINEAR_KEY}`. Without an Authorization header the server is asked to
  authorize with OAuth: "Connect & authorize" opens its authorization page and the browser returns
  to `PUBLIC_URL/api/v1/mcp/oauth/callback`. Tokens are stored Fernet-encrypted with the secret key
  (`SECRET_KEY`, or one generated once into `SECRET_KEY_FILE`), refreshed automatically, and forgettable from the card.
- **Local (command)**: a command run over stdio (`npx -y @modelcontextprotocol/server-github`), with
  optional environment variables and working directory.
- `${VAR}` in any value is read from the server environment (`.env`) when connecting, so a secret
  never has to be stored. Stored headers and environment values are encrypted at rest and shown
  masked in the UI.
- Each server can be edited, disabled, reconnected or removed from the card.

Tools appear in the registry as `server__tool` (`Linear__create_issue`) with source `mcp:Linear`.
In the bot editor, MCP tools are grouped by server: grant a whole server with one checkbox, or expand
it and pick individual tools. `approval_tools` and `TOOL_OUTPUT_CAP` apply to them like any other tool.

MCP tools load on demand (`defer_mcp_tools`, on by default). A server can bring dozens of tools with
long schemas (Linear's 76 come to ~30k tokens), and every model call re-sends every tool definition it
is offered. So a bot's system prompt lists its MCP tools by name only, and the bot calls `load_tools`
(by exact name, or by keyword `query`) to add the ones a task needs; they stay loaded for the rest of the
run. A call to a tool that was never loaded does not run, but loads it so the retry has its schema.

Whatever you authorize is shared by every bot given that tool: a bot calling Linear acts as you.
Use `approval_tools` for anything that writes.

Migrating from a file: if `MCP_CONFIG` (default `./mcp.json`, Claude Code's `mcpServers` shape, see
`mcp.example.json`) exists at startup, each server it names is imported into the database once and
the file is then ignored; later edits or deletions in Settings win.

Only `read_file`, `write_file`, `list_files` and `search_code` are path-confined to the thread working directory,
which defaults to `WORKSPACE_ROOT` and can be set to an existing relative subdirectory when the
thread is created. `run_shell` can run its command in the thread's
[shell sandbox](docs/user-manual/shell-sandbox.md) container instead — opt-in and off by default
(see [Running shell commands in a container](#running-shell-commands-in-a-container)) — which
confines the command but not fully (see that page); `patch_file` runs in the same container when the
mode is on, and on the host when it is off.
`http_request`/`fetch_url` can reach any URL. Read
[Trust model / security](#trust-model--security) before giving a bot these tools.

## External actors and webhooks

External systems participate as actors. Create one, then exchange mail with it over the REST
API:

```bash
# Register an external actor with a webhook
curl -s -X POST localhost:8000/api/v1/actors \
  -H 'Content-Type: application/json' \
  -d '{"handle": "ci", "name": "CI Bot", "webhook_url": "https://example.com/hook", "webhook_secret": "s3cret"}'

# Send it a message (creates or reuses a 1:1 thread, addressed to the target bot)
curl -s -X POST localhost:8000/api/v1/actors/engineer/messages \
  -H 'Content-Type: application/json' \
  -d '{"content": "The nightly build failed on main.", "from": "ci"}'
```

When mail is queued for an external actor with a `webhook_url`, OpenBot POSTs it there (retrying
after `WEBHOOK_RETRY_DELAYS`, default `5s, 30s, 120s`, then marking the item `failed`). Without a
webhook URL, items just sit `queued` until the external system polls
`GET /api/v1/actors/{handle}/inbox` and acknowledges them.

Webhook request:

- Headers: `X-OpenBot-Kind` (`message` or `question`), `X-OpenBot-Item` (the inbox item id),
  `X-OpenBot-Signature: sha256=<hmac>` (HMAC-SHA256 of the raw body, hex-encoded, using
  `webhook_secret`).
- Body: `{"item_id", "kind", "thread_id", "message", "question", "created_at"}`.

Verify the signature in Python:

```python
import hashlib
import hmac


def verify(secret: str, body: bytes, signature_header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)
```

## API

Base URL `/api/v1`, JSON throughout, OpenAPI docs at `/docs`. If `OPENBOT_API_KEY` is set, every
route except `/health` requires an `X-API-Key` header.

<details>
<summary>Endpoint reference</summary>

| Method | Path | Notes |
|---|---|---|
| GET | `/actors` | all actors (kind, handle, name, enabled) |
| POST | `/actors` | create an **external** actor `{handle, name, description?, webhook_url?, webhook_secret?}` |
| GET/PATCH/DELETE | `/actors/{id}` | external actors only for PATCH/DELETE; bots go through `/bots` |
| GET | `/actors/{handle}/inbox?status=queued` | that actor's inbox items |
| POST | `/actors/{handle}/messages` | `{content, from?: handle (default "you"), thread_id?, external_ref?}` — reuses a thread by `external_ref` or `thread_id`, or creates a 1:1 thread; returns `{thread, message, addressed}` |
| GET/POST | `/bots` | list bots; create a bot actor + profile |
| GET/PATCH/DELETE | `/bots/{id}` | delete refuses while runs are open |
| POST | `/bots/{id}/purge` | cancel the bot's open runs (live, queued or waiting on a question) and mark everything queued in its inbox `cancelled` → `{cancelled_runs, purged_items}`. The "Cancel & purge" button on the bot page. |
| GET/POST | `/threads` | list (latest activity first); create `{title?, handles[], default_bot_handle?, working_directory?}`. `working_directory` must be an existing relative directory under `WORKSPACE_ROOT`; omit it to use `WORKSPACE_ROOT`. |
| GET | `/threads/{id}?before=&limit=` | thread, participants, a page of messages, open runs |
| DELETE | `/threads/{id}` | |
| POST | `/threads/{id}/messages` | `{content, to?: handles[], from?: handle}` → `{message, addressed, unaddressed}` |
| POST | `/threads/{id}/ack` | mark `@you`'s queued message items in the thread done |
| GET | `/inbox?status=queued` | `@you`'s inbox |
| POST | `/inbox/{item_id}/ack` | mark an item done (any actor) |
| GET | `/runs?thread_id=`, `/runs/{id}` | |
| POST | `/runs/{id}/resume` | `{answer}` for a question, or `{decisions: ["approve"\|"reject", ...]}` for an approval. Add `interrupt_id` (the run's `interrupt.id`) to have the answer refused with a 409 if the run has moved on to another question |
| POST | `/runs/{id}/cancel` | cancels a queued/running/waiting run |
| GET | `/activity?thread_id=&actor_id=&run_id=&event=&level=&after_id=&before_id=&limit=` | the activity log, oldest first: every delivery, queueing, pickup, run-status and settlement step. See [Troubleshooting](#troubleshooting). |
| GET | `/tools`, `/providers`, `/health` | registry status, configured providers, liveness |
| GET | `/events?thread_id=` | SSE stream: `message.created`, `run.updated`, `run.event`, `inbox.updated` |

</details>

## Configuration

Configuration lives in two places, by design:

- **`.env`** holds only what the process needs before it can read its own database: where the
  database is, the secret key that protects stored secrets, the API-key gate, paths, how the server
  is reached, logging, and boot-time behaviour. `make setup` copies `.env.example` into place and the
  defaults start the server with SQLite and no keys.
- **Settings (the database)** holds everything an operator configures: provider API keys, Ollama,
  embeddings, the default model, and the run/context/memory/routing tunables. Edit them on the
  Settings page; changes apply to the next run (embeddings apply at once) with no restart. Secrets are
  Fernet-encrypted with the secret key and never returned by the API. Precedence is database override,
  then environment, then built-in default, so a value still set in `.env` works as the default under
  whatever Settings says.

Every bot's model defaults to `auto`: it uses whichever provider is configured (OpenRouter with the
default bot model if an OpenRouter key is set, else the first configured provider), so it keeps working
as keys are added, removed, or changed. Pick an explicit provider/model per bot in the bot editor to
opt out for that bot: it then runs on exactly that model, including a different OpenRouter model per
bot. The one exception keeps a bot working when its provider has no key: a cloud bot whose provider is
not configured runs on OpenRouter with the default bot model, if an OpenRouter key is set.

The model pickers in the bot editor and in Settings list a catalog fetched from
[models.dev](https://models.dev) for OpenAI, Anthropic, OpenRouter and Ollama (for Ollama: the models
installed on your server first, then the models Ollama supports). Only models the agent loop can use
are listed: tool calling, text in and out, not deprecated, at least a 32k context. Each row shows the
price per million tokens, the context window and whether it supports reasoning, effort levels and
images. The catalog is cached in the database and refreshed in the background once it is a day old;
before the first fetch (or offline) the picker falls back to a short builtin list. Providers without
a key (or Ollama without a base URL) list no models; their models served through OpenRouter still
appear under OpenRouter. Any model id can still be typed by hand, whether or not the catalog knows it.

For models that declare reasoning effort levels, the bot editor offers an **Effort** setting (stored
as `model_settings.reasoning_effort`). It applies to OpenAI, xAI, OpenRouter and Anthropic models.

### `.env`

<details>
<summary><code>.env</code> variables</summary>

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./.openbot/openbot.db` | Any SQLAlchemy async URL. `postgresql+asyncpg://...` is supported by the same schema and Alembic migrations, but is untested in v1. |
| `SECRET_KEY` | *(unset)* | Fernet key protecting every secret stored in the database (provider keys, MCP headers/env, OAuth tokens). Unset: generated once into `SECRET_KEY_FILE`. `MCP_TOKEN_KEY` is accepted as an older name. |
| `SECRET_KEY_FILE` | `./secret.key` | Where the generated key lives (owner-only permissions). With a root directory it defaults to `<root>/.openbot/secret.key`, and in the desktop app to `<data>/secret.key`, next to the database. An existing `mcp_token.key` is picked up. |
| `OPENBOT_API_KEY` | *(unset)* | When set, every API route except `/health` and the MCP OAuth callback requires header `X-API-Key: <value>`. |
| `PUBLIC_URL` | `http://127.0.0.1:8000` | Where browsers reach this server; builds the OAuth redirect URI for remote MCP servers. While it is this local default, it follows the port the backend CLI was started on (e.g. `:8001` under `make app`); set it explicitly for any other address. |
| `CORS_ORIGINS` | `http://localhost:5173` | Comma-separated list of allowed origins. |
| `WORKSPACE_ROOT` | `./workspace` | Default thread working directory and the confinement root for file tools. With the container mode on it is mounted into the thread's container at `/workspace`, so `run_shell` and `patch_file` see this directory and nothing else of the host; with the mode off they merely *start* there. |
| `SHELL_USER` | *(unset)* | Run `run_shell` commands as this user with a minimal environment, so they don't see the server's keys. Needs `OPENBOT_API_KEY` and a server running as root; `compose.yaml` sets it. This is the fallback used when the container mode below is off. `patch_file` is unaffected by it. |
| `OPENBOT_SHELL_DOCKER` | `false` | Run `run_shell` commands and `patch_file` patches in a per-thread Docker container instead of on the host. Environment only — the settings API cannot change it. See [Running shell commands in a container](#running-shell-commands-in-a-container). |
| `OPENBOT_SHELL_DOCKER_IMAGE` | `ghcr.io/regnull/openbot-shell:latest` | Image for those containers; needs `bash` and `setsid`. Empty means the shipped default. The default image ([`docker/shell-sandbox.Dockerfile`](docker/shell-sandbox.Dockerfile), 284 MB arm64 / 259 MB x64) adds `git`, `gh`, `curl`, `patch` and `rg` so the demo walkthrough works inside a sandbox. |
| `OPENBOT_SHELL_DOCKER_UID`, `OPENBOT_SHELL_DOCKER_GID` | the server's | User/group the container runs the command as, so files it writes into the shared workspace keep the operator's ownership. |
| `OPENBOT_SHELL_DOCKER_HIDDEN_FILES` | `secret.key,mcp_token.key,.env` | Comma-separated workspace files to mask inside the container (mounted from `/dev/null`; an existing path only). The server's state directory and its own key files (`SECRET_KEY_FILE`, `MCP_TOKEN_KEY_FILE`) are masked automatically when they land inside the mount. |
| `OPENBOT_SHELL_DOCKER_HOST_PATHS` | *(empty)* | How the paths *this* process sees line up with the paths the Docker daemon sees, as `seen=on-host` pairs. Only needed by a backend that is itself in a container holding the host socket ([`compose.shell-optin.yaml`](#backend-in-docker)): the daemon resolves a bind mount's source on the host, so without a mapping it would mount the host's `/workspace`. With a mapping set, a workspace path no pair covers is refused; with the socket mounted and no mapping at all, the server refuses to start. Empty means "the daemon sees the same paths I do". Environment only. |
| `OPENBOT_SHELL_DOCKER_NETWORK` | `none` | `none` (no route out) or `egress` (an *internal* network plus an allowlisting proxy). Anything else is refused at startup. Environment only. See [Network policy](#network-policy). |
| `OPENBOT_SHELL_DOCKER_EGRESS_NETWORK` | `openbot-egress` | The `--internal` Docker network `egress` uses. Create it with `docker network create --internal openbot-egress`; a missing or non-internal network is refused. |
| `OPENBOT_SHELL_DOCKER_ALLOW_HOSTS` | a built-in list | Comma-separated hosts the egress proxy may reach (an entry also allows its subdomains). Empty means the built-in list of what a checkout or install needs (GitHub, PyPI, npm, Debian mirrors). |
| `OPENBOT_SHELL_DOCKER_CPUS` | `2` | CPUs the container's commands may use between them (`--cpus`). Environment only. |
| `OPENBOT_SHELL_DOCKER_MEMORY` | `2g` | Memory ceiling in Docker's format (`--memory`). Environment only. |
| `OPENBOT_SHELL_DOCKER_PIDS_LIMIT` | `512` | Processes and threads allowed in the container, `sleep infinity` included (`--pids-limit`). Environment only. |
| `OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT` | `900` | Seconds a thread's container may sit unused before the sweeper removes it. `0` turns the sweeper off — a diagnostic, not a supported steady state. Thread deletion always removes the container whatever this is set to. |
| `OPENBOT_SHELL_DOCKER_GITHUB_TOKEN` | *(unset)* | A fine-grained GitHub token the sandbox's `git` and `gh` may use, **scoped by GitHub to the repositories you choose**. Unset means the sandbox has no credential at all. Delivered over stdin into a mode-600 tmpfs file the sandbox user owns — never in `docker run -e` (visible to `docker inspect`) or `docker exec -e` (visible in `ps`), and never written to a git config. Environment only. See [Git credentials in the sandbox](#git-credentials-in-the-sandbox). |
| `OPENBOT_SHELL_DOCKER_GIT_IDENTITY` | `OpenBot Shell <openbot-shell@users.noreply.github.com>` | Author/committer for commits made in the sandbox, as `Name <email>`; the sandbox has no git config, so without it a commit fails. Delivered with the credential and used through `GIT_AUTHOR_*`/`GIT_COMMITTER_*`. Not a secret. Environment only. |
| `TOOLS_DIR` | `./tools` | Directory of plugin tool modules, loaded at startup. |
| `CLAUDE_CODE_PATH` | *(unset)* | The `claude` executable for bots on the `claude-code` provider. Unset: looked up on `PATH` and in its usual install locations. |
| `HERMES_PATH` | *(unset)* | The `hermes` executable for bots on the `hermes` provider. Unset: looked up on `PATH` and in its usual install locations. |
| `OPENCODE_PATH` | *(unset)* | The `opencode` executable for bots on the `opencode` provider. Unset: looked up on `PATH` and in its usual install locations. |
| `CLI_AGENT_TIMEOUT` | `1800` | Seconds after which a CLI bot's run is stopped. |
| `FRONTEND_DIST` | `frontend/dist` | Built frontend served at `/` when it exists. Empty means this default. |
| `MCP_CONFIG` | `./mcp.json` | Optional `mcpServers` file imported into the database once at startup, then ignored. See [MCP servers](#mcp-servers). |
| `MAX_CONCURRENT_RUNS` | `4` | Global cap on simultaneous bot runs (the semaphore is created at startup). |
| `SEED_DEMO_BOTS` | `true` | Seed the demo team when the bot table is empty and a provider is configured (at startup, or when the setup wizard completes). |
| `WEBHOOK_RETRY_DELAYS` | `5,30,120` | Seconds between webhook delivery retries before an item is marked `failed`. |
| `LOG_LEVEL` | `INFO` | Console verbosity. The log file always records `DEBUG` detail. |
| `LOG_FILE` | `logs/openbot.log` beside the SQLite database (e.g. `.openbot/logs/openbot.log`) | Rotating diagnostic log (10 MB x 5), one per database so separate instances keep separate logs. `./openbot` sets it to `<db-root>/logs/openbot.log` even when `.env` pins it. See [Troubleshooting](#troubleshooting). |
| `ACTIVITY_LOG_RETENTION_DAYS` | `14` | Days of activity-log rows (`activity_log` table) kept; pruned at startup. `0` keeps everything. |
| `LANGSMITH_TRACING`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `LANGSMITH_ENDPOINT` | `false`, unset, `openbot`, unset | LangSmith tracing; the SDK reads these from the environment. |

</details>

### Settings

Edited on the Settings page (`GET/PATCH /api/v1/settings`). The environment variable of the same
name, if set, is the default the page shows and the value a reset returns to.

<details>
<summary>Settings reference</summary>

| Group | Setting | Notes |
|---|---|---|
| Providers | `openrouter_api_key`, `openai_api_key`, `anthropic_api_key`, `xai_api_key` | Enable the respective provider. Secret: encrypted at rest, masked in the API. |
| Providers | `ollama_base_url`, `ollama_model` | A local Ollama server (e.g. `http://localhost:11434`) enables the `ollama` provider; the bot editor lists the models installed there. Bots on `ollama` keep their model even when an OpenRouter key is set. |
| Embeddings | `embedding_model`, `embedding_dims` | `provider:model` for semantic memory search (`openrouter:openai/text-embedding-3-small`/1536 using the OpenRouter key, `openai:text-embedding-3-small`/1536, `ollama:nomic-embed-text`/768). Empty turns semantic search off. Applies immediately: the memory store is reopened. |
| Run limits | `max_model_calls_per_run` (60), `max_repeated_tool_failures` (3), `max_bot_hops` (20) | Model turns per run before the agent stops with a notice (a bot can lower it in `model_settings.max_model_calls`; the seeded Chief of Staff uses 6); how many times one tool call may fail with the same arguments and error before the run stops with that error as the reply (0 = off); bot-to-bot mention chain limit per thread. `model_settings` also accepts `reasoning_effort` (set from the Effort select for models that declare levels), `temperature`, `max_tokens`. |
| Context | `tool_output_cap` (8000), `shell_output_cap` (4000) | Longest single tool result the model sees; shorter cap for `run_shell` so dumping files through the shell loses to `read_file` ranges. |
| Context | `defer_mcp_tools` (true) | Leave MCP tool definitions out of model calls until the bot loads them with `load_tools`; the system prompt lists their names. |
| Context | `context_trigger_tokens` (40000), `context_clear_at_least` (10000) | Once a run's messages pass the trigger, tool results from turns before the last two, and their call arguments, become a placeholder, oldest first; each clearing reclaims at least the second value so clearings are rare and the prompt cache stays warm. What the last two model turns fetched is never cleared. |
| Context | `summary_trigger_tokens` (60000), `summary_keep_messages` (24) | Older history folds into one structured summary by the bot's own model once the run's messages pass the trigger. Measured on the messages alone: the system prompt and tool schemas are not counted. |
| Context | `history_token_budget` (24000), `history_max_messages` (80) | Thread history included in a run's prompt. |
| Memory | `memory_reflection_delay` (30) | Seconds to debounce background memory reflection after a run. |
| Model routing | `bot_model` | OpenRouter model for bots on `auto`, `openrouter` bots with no model, and cloud bots whose provider has no key (default `openai/gpt-4o-mini`). |
| Model routing | `openrouter_provider_order` | Preferred OpenRouter upstream slugs (e.g. `z-ai`); each upstream has its own prompt cache. Empty (the default): each bot is pinned to the upstream that served its last call, with fallbacks on, so its cache stays warm and the pin follows when that upstream fails. An upstream that keeps answering warm calls with less than a quarter of the prompt cached (three in a row) is skipped for that model for 6 hours, so bots settle on one that caches. |
| Model routing | `prompt_caching` (true), `direct_anthropic` (true) | Anthropic cache breakpoints on every call; send OpenRouter `anthropic/...` models straight to Anthropic when a key exists so caching covers tool results. |
| Model retries | `model_retry_max_attempts` (3), `model_retry_base_delay` (2.0), `model_retry_backoff_cap` (60.0) | Retries a model call that failed with a transient upstream provider error (rate limit, 5xx, timeout, "model stopped before completing"); 0 or 1 attempts disables retries. Delays double from the base with jitter up to the cap. Auth/permission/invalid-request errors fail immediately. |
| Model retries | `model_call_timeout` (120) | Seconds one model call may take, including gaps between streamed chunks, before it fails as a transient error and is retried. The provider SDKs' own silent retries are off, so a dead upstream costs at most `model_retry_max_attempts` × this. 0 means no limit. |
| Telegram | `telegram_bot_token`, `telegram_webhook_url`, `telegram_webhook_secret` | Telegram Bot API token (secret: encrypted at rest, masked in API), public webhook URL for receiving updates, and shared secret for `X-Telegram-Bot-Api-Secret-Token` header validation. Token overrides the `TELEGRAM_BOT_TOKEN` env var when set via the UI. |
| Discord | `discord_bot_token` | Discord bot token (secret: encrypted at rest, masked in API). The bot connects over the Discord Gateway websocket (no public URL needed) with the `DIRECT_MESSAGES` intent; no privileged `MESSAGE_CONTENT` intent is needed for DMs, and invite it with the `bot` scope. DMs map to threads like Telegram's; `/new`, `/start`, `/help` work. Overrides the `DISCORD_BOT_TOKEN` env var when set via the UI. |
| Slack | `slack_bot_token`, `slack_app_token`, `slack_signing_secret`, `slack_transport` | Slack bot token (`xoxb-…`, secret) posts and reads DMs; the app-level token (`xapp-…` with `connections:write`) opens Socket Mode, the default transport (no public URL needed). `slack_transport` is `socket_mode` or `webhook`: **the Events endpoint `/api/v1/channels/slack/events` exists only in webhook mode** — a POST while in Socket Mode is rejected (404) and creates nothing. In webhook mode the endpoint requires `slack_signing_secret`: with no secret it fails closed and refuses every request (503), so set it before switching transport. Create a Slack app with Socket Mode on, bot scopes `chat:write`, `im:history`, `im:read`, and the `message.im` event. DMs map to threads like Telegram's; `/new`, `/start`, `/help` work. |

</details>

## Database

SQLite (`DATABASE_URL=sqlite+aiosqlite:///./.openbot/openbot.db`) is the default and what the test suite
and demo walkthrough use. All application code goes through SQLAlchemy 2 async and Alembic, with
no SQLite-only SQL, so a `postgresql+asyncpg://...` URL should work as a drop-in replacement —
this path is untested in v1 but is the intended upgrade route. Alembic migrations run
automatically at startup against any non-`:memory:` database; nothing to run by hand.

## Troubleshooting

Every process writes a timestamped diagnostic log to `LOG_FILE` (`logs/openbot.log` in the database's
directory by default, e.g. `.openbot/logs/openbot.log`,
rotating at 10 MB, five backups kept). It always contains `DEBUG` detail regardless of `LOG_LEVEL`,
so it is the place to look when a bot misbehaves:

- `startup: cwd=... workspace_root=... (WORKSPACE_ROOT=...) tools_dir=... database_url=...` -- the
  paths the process actually resolved. Relative settings such as `WORKSPACE_ROOT=./workspace`
  depend on the directory the server was started from; `make dev` and `make run` both start it from
  the repo root, so bots see `<repo>/workspace`, not the repo itself. Clone the project you want
  them to work on into `workspace/` or point `WORKSPACE_ROOT` elsewhere. The line ends with
  `shell_docker=<image>` when the container mode is on and `shell_docker=off` when it is not, so the
  log always says whether `run_shell` commands run in a container.
- `thread <id> created: ... working_directory=... tool_root=...` -- where a new thread's file and
  shell tools are rooted.
- `run <id> started: bot=@... thread=... working_directory=... tool_root=... model=...` followed
  by one `tool_call` / `tool_result` line per tool invocation (arguments and a preview of the
  result), one `model call N: prompt=... (cache_read=...) completion=...` line per model turn, and a
  `completed` / `waiting_human` / `failed` line with the elapsed time and the run's token totals.
  The same totals are stored on the run (`prompt_tokens`, `completion_tokens`, `cache_read_tokens`,
  `total_tokens`, `model_calls`) and shown on the run card in the thread view. A run whose
  `cache_read` stays at 0 on an Anthropic model is not being cached (see `PROMPT_CACHING` /
  `DIRECT_ANTHROPIC`); a run with many model calls and a `prompt=` that climbs every turn is
  paying for its own transcript over and over (see `TOOL_OUTPUT_CAP`, `CONTEXT_TRIGGER_TOKENS`,
  `MAX_MODEL_CALLS_PER_RUN`).
- At `DEBUG`, the full system prompt each run was given.

A bot that reports `frontend does not exist` while listing only a handful of files is almost always
looking at the wrong `tool_root`; the `startup:` and `run ... started:` lines show which one.

### The activity log: "why is this thread not progressing?"

The file log narrates runs; the **activity log** (table `activity_log`, `GET /api/v1/activity`)
records the steps *around* them, the ones that decide whether a run happens at all, and it is
queryable per thread, per bot and per run:

```
GET /api/v1/activity?thread_id=<id>      # everything that happened to one thread, oldest first
GET /api/v1/activity?actor_id=<bot id>   # one bot's worker: what it was woken for, what it picked, what it skipped
GET /api/v1/activity?level=warning       # only the stalls and failures
GET /api/v1/activity?after_id=<last id>  # tail it
```

Every row has `event`, `summary`, `level`, the ids it concerns (`thread_id`, `actor_id`, `run_id`,
`item_id`, `message_id`) and a `detail` object. The events, in the order a message goes through
them: `message.posted` (sender, hop, who it was addressed to) → `inbox.enqueued` (one per recipient)
→ `worker.notified` (was the bot's worker started, woken, or already busy on another run?) →
`worker.slot.wait` / `worker.slot.acquired` (all `MAX_CONCURRENT_RUNS` slots were taken; how long it
waited) → `run.created` (which items were picked, what was left queued, which threads were parked)
→ `run.dispatched` → `run.started` (model, tools, working directory) → `run.model_call` /
`run.tool_call` / `run.tool_result` / `run.interrupt` → `run.status` (every status change, with the
error for `failed`) → `run.finished` → `inbox.settled`. The ones to look for when nothing moves:

- `worker.parked`: everything queued for the bot belongs to threads parked on a question it asked;
  `detail.parked_thread_ids` says which. Answer the question (or cancel the run) and it continues.
- `worker.slot.wait` with no `worker.slot.acquired` after it: the bot is waiting for a run slot;
  the other bots' `run.status` rows say who holds them.
- `worker.error`: the worker loop itself crashed; the bot is idle until the next message wakes it.
- `recovery.run_failed` / `recovery.items_requeued`: what a restart found in flight.
- `inbox.purged` / `run.cancel_requested`: an operator stepped in (the bot page's "Cancel & purge").
- `message.handoff_held` / `inbox.hold_released`: a bot mentioned another bot while it still had
  newer messages queued in the thread, so the mention did not wake anyone (a system notice says so).
  The platform delivers that original request itself, unmodified, once the sender's queue for the
  thread is empty -- the model does not have to remember to re-mention the bot. If the sender's next
  reply reaches the same target for real, the hold is superseded and nothing extra is delivered.

Rows older than `ACTIVITY_LOG_RETENTION_DAYS` are pruned at startup. Every row is also mirrored
into the file log at `DEBUG` as `openbot.runtime.activity`, so the two timelines line up.

## Development

```bash
# backend
cd backend && uv sync
uv run pytest -q
uv run ruff check .
uv run pytest -m smoke -v     # opt-in: live provider calls, costs real money

# frontend
cd frontend && pnpm install
pnpm test
pnpm typecheck
pnpm lint
pnpm build
```

Or, from the repo root: `make test`, `make lint`, `make build`. `make reset_db` deletes the local
SQLite databases (app and LangGraph state); the next start re-runs migrations and re-seeds the demo bots.
`make sync_bots` updates the existing demo bots' instructions, tools and limits from the seed definitions
without touching threads, runs or memories; use it after pulling a change to the seeded team.
The live provider smoke tests in `backend/tests/smoke/` are marked `smoke` and deselected by default (`addopts =
"-m 'not smoke'"`), so `make test` never bills a provider; run them deliberately with
`make smoke`. Each one skips unless the matching API key is configured.

## Roadmap / out of scope for v1

Accounts and login, multiple human actors, cron triggers, inbound event webhooks (as opposed to
outbound delivery to external actors), chat platform adapters
(Slack/Discord/etc.), and multi-node deployment. The actor system, the LangGraph store, and the
tool registry are designed as the seams for adding these later.

Telegram, Discord and Slack DM adapters ship today (see "Configuration"). When a bot asks a
question in one of these chats, the person's next message is the answer; approvals are announced in the
chat and given in the web or desktop app. Shell command confinement
([#145](https://github.com/regnull/openbot/issues/145)) now lets `run_shell` run in a
per-thread container and `patch_file` apply its diff in the same one — opt-in, off by default, see the
[shell sandbox](docs/user-manual/shell-sandbox.md) — with resource
limits and the remaining gaps ([#451](https://github.com/regnull/openbot/issues/451)) closed and the
file tools, MCP servers and CLI bots still on the host; group channels, threads-as-conversations, and
approval cards on chat platforms are the natural next
steps for the channel adapters.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, the `make test` / `make lint` checks and pull
request expectations. Issues labelled
[`good-first-issue`](https://github.com/regnull/openbot/labels/good-first-issue) and
[`help-wanted`](https://github.com/regnull/openbot/labels/help-wanted) are good starting points.
For questions or proposals, open an issue.

## License

[MIT](LICENSE)
