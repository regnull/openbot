# The shell sandbox

This page explains the **opt-in container mode** for `run_shell`: how it confines a command, and
what that confinement does and does not cover. The mode is **off by default** and turned on only
through the environment (`OPENBOT_SHELL_DOCKER=1`, see
[Running shell commands in a container](../../README.md#running-shell-commands-in-a-container));
with it off, `run_shell` runs on the host as the server user. `patch_file` still runs on the host
in either case. The startup log line says which of the two is in force — `shell_docker=off`, or
`shell_docker=<image>` when the mode is on — so an operator can tell from the log rather than by
running a command and reading where it landed.

If a bot has `run_shell` and you have not read this page, read it now: the sandbox is real
but partial, and [What is not confined](#what-is-not-confined) is the part that matters most.

## What it is, and what it protects you from

`run_shell` runs whatever command a bot asks for. Left bare, that is a shell on your
machine: the command could read your database, `secret.key`, your provider API keys and
everything else the server can reach. The sandbox runs each command in a **container**, so
the command does not get those things by default:

- **Its own filesystem and process tree.** The command cannot see the backend's files,
  `/proc` entries, MCP servers or the file tools' process — they are in different namespaces.
- **A minimal environment.** No provider key, no `OPENBOT_API_KEY`, no `SECRET_KEY`
  (see [Environment and secrets](#environment-and-secrets)).
- **Its own network, off by default.** A command that needs no network cannot reach your
  LAN, the cloud metadata service or the model providers
  (see [Network](#network)).

The unit of containment is the **thread**, not the command, so a bot keeps its work — the
clone it made, the dependency it installed, the artifact it built — across commands and runs
in that thread.

## How a container is scoped

One container per **thread**, created on demand and kept for the thread's life:

1. **Created lazily** on the first `run_shell` command in a thread. A thread that
   never runs a command never gets a container. If two runs for the thread start at once,
   only one container is created.
2. **Reused** for every later command in that thread, and for every run. Nothing is
   reloaded between commands, so files an earlier command left behind are still there — unless a
   file the plan hides appears in the workspace afterwards, which replaces the container (and
   loses whatever was in `/tmp`) rather than leaving that file readable.
3. **Removed** when the thread is deleted, or when a backend restart finds its thread gone
   from the database. There is no idle sweeper yet — a container lives until its thread is
   deleted or the backend restarts. Two threads never share a container, so one thread cannot
   see another's files or processes.
4. **Cancelling a run stops the command, not the thread's work.** OpenBot kills the running
   command — normally leaving the container in place, and in the fallback case removing and
   recreating it — so the thread keeps its files either way.
5. **A backend restart reclaims containers** rather than duplicating them: containers whose
   thread still exists are adopted, and any left over from a crash are removed.

## What is mounted

The container mounts **the thread's working directory at `/workspace`** — the same directory
the file tools use. A command's working directory is relative to that mount, unchanged.

- A thread may have its own working directory, which can be an absolute path or start with
  `~/`, and need not sit under `WORKSPACE_ROOT`. That directory becomes `/workspace` for the
  command, so the command's view matches the file tools'.
- **On Linux**, a bind mount keeps the host's file ownership. OpenBot runs the command as the
  same user the backend runs as, so files the command writes are owned by you, not by `root`,
  and the file tools can edit them afterwards. On macOS this does not come up: Docker Desktop
  runs in a VM that owns the files regardless.
- **Docker Desktop only shares certain host paths** (`/Users`, `/Volumes`, `/private`, `/tmp`
  and `/var/folders`). A thread whose working directory is outside them cannot be
  containerised. In that case the command **fails with an error** rather than quietly running
  unsandboxed.
- **Two mounts are refused outright**, because no mask can make them safe: mounting the
  server's **home directory** (or any directory containing it — `working_directory="~"` is a
  supported value), which would expose dotfiles and `~/.ssh`, and mounting the server's own
  **state directory**, which would expose the database and `secret.key`. A configured hidden
  name that resolves to no path at all is refused too, rather than starting a container that
  appears to hide it and does not. All of these come back as `error: ...`.

## Environment and secrets

The command sees **only** a minimal image environment: `PATH`, `HOME`, `USER`, `LOGNAME` and
`LANG`. It never inherits the backend's environment, so it gets:

- no provider API keys,
- no `OPENBOT_API_KEY`,
- no `SECRET_KEY`.

This is stronger than running the command merely as a separate user, because the container's
own process namespace means the command cannot read the backend's environment out of
`/proc` either. A variable a command legitimately needs is passed in explicitly; a secret it
needs (a git token, for example) is mounted as a file or passed per command, never baked into
the image.

## Network

Network access is **off by default**: a command gets loopback only and no route out. That is
the right default for the common case — running a test, editing files, searching — none of
which should reach your LAN or the providers.

The container is always started with `--network none`, and **nothing** in this version can
open it: there is no allowlist, no per-thread setting and no proxy. A thread that needs the
network (to `git push`, to run `gh`, or to install a package) cannot use the sandboxed shell
for it yet — network policy is a separate issue (#450), not yet shipped. Do not read a
"supported policy" table here: this is the whole of it today.

## What is not confined

The sandbox confines **`run_shell` commands**. It is not a confinement of the backend, and
several things stay outside it:

- **The kernel is shared.** A container is namespaces and cgroups, not a virtual machine. A
  kernel bug is an escape route. Hardening that would take gVisor or Firecracker, which
  OpenBot does not use.
- **The file tools, `patch_file`, MCP servers and CLI bots still run as the backend.** Only
  `run_shell` commands move into the container. `read_file`, `write_file`, `search_code`,
  `patch_file` and friends are in-process; MCP servers and CLI-backed bots are separate processes
  that belong to the backend, with the backend's rights. (Containerising `patch_file` is a named
  follow-up ([#456](https://github.com/regnull/openbot/issues/456)), not yet shipped.) See
  [Tools and plugins](../../README.md#tools-and-plugins) and
  [MCP servers](../../README.md#mcp-servers).
- **The workspace mount is shared.** A command can write anything you can in the thread's
  working directory (that is the point), and it can leave a symlink that a file tool later
  follows.
- **The database and the server's key files are hidden by masks, not by the mount.** The state
  directory is masked (tmpfs) wherever it resolves inside the mount; the server's own key files
  (`SECRET_KEY_FILE`, and the legacy `MCP_TOKEN_KEY_FILE`) are masked the same way wherever they land
  inside it, since they sit beside the state directory rather than inside it, and
  `OPENBOT_SHELL_DOCKER_HIDDEN_FILES` masks named files with `/dev/null` (an absolute path, or a name
  under the thread's workspace, `WORKSPACE_ROOT`, or the server's own working directory — a relative
  name is masked under each of those that exists, not just the first). A file is masked only once it
  exists (a mask at an absent path would make Docker create it on the host), and the server writes its
  key file lazily, so the masks are recomputed before every command and a container made before the
  key existed is replaced rather than reused — the command never runs where a key file that exists
  now is readable. This is judged by the mask record each container carries, so a container that
  records other masks, or none at all, is replaced too — at startup, and when the container's name is
  found taken while one is being created. Only those *configured* paths are hidden — a same-named copy elsewhere under the
  mount is not. A mount that would expose the whole home, or that *is* the
  state directory, is refused instead, as is a configured name that resolves to no path at all. So the
  confinement covers the paths the mode reaches — it
  is not a filesystem jail for the whole host.
- **Resource use is not bounded here.** A runaway command is not capped on CPU, memory, disk
  or process count. Resource limits are a separate, still-open piece of work (#451).
- **If the backend is given the host's Docker socket, nothing is confined.** See below.

### The host Docker socket

To start command containers, the backend needs a Docker client and an endpoint — normally the
host's Docker socket bind-mounted into the backend. **Stated plainly: mounting the host socket
gives the backend — and therefore any bot — control of the host.** Anything that can talk to
`dockerd` can start a privileged container, mount `/` and read every secret, and the sandbox
then confines nothing.

For that reason the host socket is **not a default and is not shipped in `compose.yaml`.**
The recommended setup is to **run the backend on the host** and put only the command
containers in Docker, so no socket lives inside a container and the sandbox is real. The
alternatives are a rootless Docker or a dedicated remote daemon on a separate host reached
over a scoped endpoint, or — for people who accept a weaker sandbox than the backend's own
isolation — the host socket explicitly opted in, which OpenBot treats as *"this backend can
own your host."*

> This creates a tension worth knowing about: a backend **in Docker** (the
> [Backend in Docker](../../README.md#backend-in-docker) setup) needs the host Docker socket to
> start the command containers, and that socket is not shipped in `compose.yaml`. So a stock
> containerised backend does **not** get the sandbox; opting in to the socket gives you the
> sandbox only in name, since the socket gives the backend the host. Run the backend on the host
> for a sandbox that means something.

## Where to go next

- Decide which bots may run commands → [Bots](bots.md) and [Approvals and questions](approvals.md).
- The full trust model and security notes → [README → Trust model / security](../../README.md#trust-model--security).
- Configuration tables (`.env` and Settings) → [README → Configuration](../../README.md#configuration).
- Contributor-level design → [docs/architecture.md](../architecture.md).
