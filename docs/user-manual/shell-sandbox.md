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
3. **Removed** when the thread is deleted, when the sweeper finds it unused for
   `OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT` seconds (default 900), or when a backend restart finds
   its thread gone from the database. Two threads never share a container, so one thread cannot
   see another's files or processes.
4. **Cancelling a run stops the command, not the thread's work.** OpenBot kills the running
   command — normally leaving the container in place, and in the fallback case removing and
   recreating it — so the thread keeps its files either way.
5. **A backend restart reclaims containers** rather than duplicating them: containers whose
   thread still exists are adopted, and any left over from a crash are removed.

## Resource limits and isolation

A thread's container is created with the following, all set at `docker run`:

- **`--cpus`, `--memory`, `--pids-limit`** bound CPU, memory and process count. The defaults are
  the ones measured to run *this repository's own test suite* inside the container — 2 CPUs,
  2 GiB, 512 processes — not round numbers chosen by eye. A command that exceeds a limit is
  killed by the kernel, and OpenBot recognises the two shapes that produces (the OOM killer's exit
  137 against the cgroup's memory counter, and `Resource temporarily unavailable` / a refused
  `fork` against the pids cap) and reports them to the model as a resource-limit error naming the
  limit that was hit. An ordinary `kill -9` is *not* reported that way: the classification is a
  positive identification, and when the cgroup evidence is unreadable OpenBot says it cannot tell
  rather than guessing.
- **Non-root, with capabilities dropped.** The container is created with `--user <uid>:<gid>`
  (the operator's uid/gid by default, or `OPENBOT_SHELL_DOCKER_UID`/`_GID`), so it is non-root from
  its first process; each `docker exec` passes the same uid/gid. `--cap-drop ALL` drops every
  capability and then exactly the ones a shell needs are added back; `--security-opt
  no-new-privileges` stops a setuid or setcap binary inside the container from gaining anything.
  Creating the container as the same uid the commands run as is deliberate — the workspace is a
  bind mount that keeps host ownership, so one uid is right for both.

These are environment-only, like the rest of the group, so a bot cannot widen the limits it runs
under through the settings API. A limit of zero (or a negative number) is refused at startup rather
than silently meaning "unlimited":

| Variable | Meaning |
| --- | --- |
| `OPENBOT_SHELL_DOCKER_CPUS` | CPUs the container's commands may use between them. Default `2`. |
| `OPENBOT_SHELL_DOCKER_MEMORY` | Memory ceiling in Docker's format (`2g`, `1536m`). Default `2g`. |
| `OPENBOT_SHELL_DOCKER_PIDS_LIMIT` | Processes and threads in the container, `sleep infinity` included. Default `512`. |
| `OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT` | Seconds a container may sit unused before the sweeper removes it. Default `900`. `0` turns the sweeper off (a diagnostic, not a supported steady state). Thread deletion always removes the container whatever this is set to. |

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

The container is started with `--network none` unless you turn the opt-in `egress` mode on, and
in **both** modes a command has no route to the host, to your LAN, or to OpenBot's own API.
That last part holds in `egress` mode too, and on purpose: the mode is not "switch the network
on" but "join an internal network where a filtering proxy OpenBot runs is the only way off it", so the
kernel keeps the host unreachable while the named destinations are reachable. The proxy is the only way
*off* the network, but it is not the only other member of it — every egress-mode thread's container is
there as well, so one thread's command can reach another's container address directly, without the
proxy and with no blocked-host note. That is a thread-isolation gap, described under "What is not
confined" below; it does not widen what a command can reach on the host or the network.

| Destination | `none` (default) | `egress` |
| --- | --- | --- |
| A host on the allowlist (below) | no | yes, through the proxy |
| A host not on the allowlist | no | no — refused, with a note saying so |
| The Docker host (including OpenBot's API) | no | no |
| Your LAN (other machines, routers) | no | no |
| Another egress-mode thread's container | no route | yes — directly, without the proxy |

### Turning egress on

Create the internal network once, then set the mode and the allowlist in the environment:

```sh
docker network create --internal openbot-egress
```

```sh
OPENBOT_SHELL_DOCKER_NETWORK=egress
OPENBOT_SHELL_DOCKER_EGRESS_NETWORK=openbot-egress
OPENBOT_SHELL_DOCKER_ALLOW_HOSTS=github.com,api.github.com,pypi.org,files.pythonhosted.org
```

Like the rest of the shell sandbox, this is environment-only — deliberately not settable through
the settings API, so a bot cannot widen or disable its own confinement:

| Variable | Meaning |
| --- | --- |
| `OPENBOT_SHELL_DOCKER_NETWORK` | `none` (default) or `egress`. Anything else is refused at startup. |
| `OPENBOT_SHELL_DOCKER_EGRESS_NETWORK` | The `--internal` Docker network `egress` uses. Default `openbot-egress`. |
| `OPENBOT_SHELL_DOCKER_ALLOW_HOSTS` | Comma-separated host names the proxy may reach. Empty means a built-in list of the hosts a checkout or a package install needs. |

An entry matches that host and its subdomains — `github.com` also allows `api.github.com` —
case-insensitively, ignoring a trailing dot. Only ports 22, 443 and 9418 are allowed. The proxy
resolves the name itself and refuses an address that is not globally routable, so a name that
resolves to a private address is refused rather than dialled.

`egress` **fails closed**: if the network is missing, or exists but is not `--internal`, the
command is refused and comes back as `error: ...` naming the `docker network create --internal`
line to run. It never silently falls back to no network, to the host, or to a plain bridge —
which matters, because a plain bridge is exactly what looks like it works: measured on one, a
command reached the Docker host and the LAN address.

When the proxy refuses something, the result says which host and what may be reached, so the
model can act on it rather than retrying:

```
the shell sandbox's egress proxy blocked:
  host 'evil.example.com' is not in the shell sandbox egress allowlist
(only api.github.com, github.com, pypi.org may be reached; see OPENBOT_SHELL_DOCKER_ALLOW_HOSTS)
```

**`http_request` and `fetch_url` are not covered by this policy.** They run in the backend
process, not in the container, and keep the backend's own network access — anything the backend
can reach, they can reach, allowlist or not. The policy confines `run_shell`. Confining the HTTP
tools is a separate change.

A thread that needs the network types the ordinary thing (a `git push`, a `pip install`); the
proxy is what decides whether it works, and the note above is what says why it did not.

## What is not confined

The sandbox confines **`run_shell` commands**. It is not a confinement of the backend, and
several things stay outside it:

- **Threads on the same egress network are not isolated from each other.** In `egress` mode every
  thread's container joins the one internal network, so one thread's command can reach another's
  container address directly — no proxy, no blocked-host note — and read whatever that container
  exposes. The network is what confines the *outside* (the host, your LAN, OpenBot's API); a network per
  thread is a named follow-up, not built here.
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
- **Resource use is bounded, except disk.** A command is capped at `--cpus` / `--memory` /
  `--pids-limit` (defaults 2 CPUs / 2 GiB / 512 processes, see the settings above), and a command
  killed by a cap comes back as a resource-limit error rather than a bare exit code. **Disk is not
  capped**: the workspace is a bind mount that grows with the host filesystem.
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
