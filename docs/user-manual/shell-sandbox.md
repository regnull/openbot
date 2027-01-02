# The shell sandbox

This page explains the **opt-in container mode** for `run_shell` and `patch_file`: how it confines
them, and what that confinement does and does not cover. The mode is **off by default** and turned
on only through the environment (`OPENBOT_SHELL_DOCKER=1`, see
[Running shell commands in a container](../../README.md#running-shell-commands-in-a-container));
with it off, both tools run on the host as the server user. The startup log line says which of the
two is in force — `shell_docker=off`, or
`shell_docker=<image>` when the mode is on — so an operator can tell from the log rather than by
running a command and reading where it landed.

If a bot has `run_shell` or `patch_file` and you have not read this page, read it now: the sandbox
is real but partial, and [What is not confined](#what-is-not-confined) is the part that matters most.

## What it is, and what it protects you from

`run_shell` runs whatever command a bot asks for, and `patch_file` applies a diff a bot hands it.
Left bare, both are executed on your machine by the server: a command could read your database,
`secret.key`, your provider API keys and everything else the server can reach, and `patch_file`
writes through the server's own filesystem access. The sandbox runs them in a **container**, so
neither gets those things by default:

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

1. **Created lazily** on the first `run_shell` command or `patch_file` call in a thread. A thread that
   never runs a command or a patch never gets a container. If two runs for the thread start at
   once, only one container is created.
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

## Which tools use it

Two tools run in the container: **`run_shell`** (the command) and **`patch_file`** (the diff, applied
by the container's own `patch(1)`). Both use the thread's one container, so a patch and the command
that reads its result see the same files; the diff travels to the container on stdin, never as an
argument, so it is not visible in the host's process list or in the container's records. When the mode
is **off**, both run on the host as before. If the container cannot be reached, `patch_file` returns
`error: ...` and does **not** fall back to the host — the same contract `run_shell` keeps. Everything
else a bot can call for files (`read_file`, `write_file`, `edit_file`, `search_code`) is in-process and
confined to the workspace by path resolution instead; see
[What is not confined](#what-is-not-confined).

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
- **Where the daemon resolves that mount from.** A bind mount's source is resolved by the Docker
  daemon against **its own** filesystem. When the backend runs on the host the two are the same
  machine and there is nothing to say. When the backend itself runs in a container holding the host
  socket (see [The host Docker socket](#the-host-docker-socket)), they are not, and the source must be
  translated — otherwise the daemon mounts the *host's* `/workspace` rather than the directory
  OpenBot serves. `OPENBOT_SHELL_DOCKER_HOST_PATHS` is how the operator states the correspondence
  (below). With it set, a workspace path no pair covers is **refused**; with the socket mounted and no
  mapping configured at all, the server **refuses to start**.

### Mapping container paths to host paths

`OPENBOT_SHELL_DOCKER_HOST_PATHS` is a comma-separated list of `seen=on-host` pairs, both sides
absolute: the path as *this backend* sees it, and the path the **Docker daemon** sees the same
directory at. The longest matching prefix wins, so a pair can refine a directory inside a broader one,
and a path that matches none is refused rather than passed through unchanged:

```sh
OPENBOT_SHELL_DOCKER_HOST_PATHS=/workspace=/srv/openbot/workspace
```

With no pairs set — the default, and the case for a backend on the host — the daemon is assumed to see
the same paths, and a mount source is used exactly as the backend sees it. This is needed only when
the backend is containerised with the host socket; `compose.shell-optin.yaml` sets it for you from
`OPENBOT_HOST_WORKSPACE`.

## The image

The container runs the image named by `OPENBOT_SHELL_DOCKER_IMAGE`. It must have `bash` and
`setsid`; that is checked once at creation, so a wrong image fails at the first command with a
message saying so.

The shipped default is **`ghcr.io/regnull/openbot-shell:latest`**, built from
[`docker/shell-sandbox.Dockerfile`](../../docker/shell-sandbox.Dockerfile) — the image issue #452
asked for. It adds what the seeded bots reach for on top of a `python:3.14-slim-bookworm` base:
`bash`, `git`, `gh`, `curl`, Python, `patch`, `rg` (plus `ca-certificates`, `less`, `procps` and
`util-linux` for `setsid` and `ps`). **Measured size: 284 MB on arm64, 259 MB on x64** — the two
variants of the same Dockerfile, and far below the ~1.9 GB backend image the server itself runs.
`gh` comes from GitHub's own apt repository, which publishes both `amd64` and `arm64` packages, so
one Dockerfile covers both architectures. Build it for your host with `make shell-image`, or rebuild
and publish both architectures at once with `make shell-image-push`.

Note that the published ref is only there **after a push to `main`** — `.github/workflows/shell-image.yml`
publishes it when the Dockerfile changes on `main` — and a new GHCR container package is **private** by
default, which refuses a pull with the same `denied` as an absent one. A default install that meets
`Head "https://ghcr.io/v2/regnull/openbot-shell/manifests/latest": denied` therefore needs either
`make shell-image` (the same image, built locally under the same tag) or `OPENBOT_SHELL_DOCKER_IMAGE`
pointed at an image you already have; the error the sandbox returns names both.

Deliberately **not** in the image: a git config or credential (there is no identity and no token
inside it — see below), an SSH client or `~/.ssh` (nothing is mounted from the host), the backend's
own toolchain (Rust/Node build chains, `uv`, the project's dependencies) and the repository itself.
A thread that needs to clone, install or build does that itself, in the sandbox, from the mount.

Point `OPENBOT_SHELL_DOCKER_IMAGE` at your own image to replace it. An empty value means the shipped
default, so the default path is unchanged when the setting is unset. An image without `gh` cannot
open a pull request and one without `git` cannot commit, so the demo walkthrough in the README needs
those two.

## Environment and secrets

The command sees **only** a minimal image environment: `PATH`, `HOME`, `USER`, `LOGNAME` and
`LANG`. It never inherits the backend's environment, so it gets:

- no provider API keys,
- no `OPENBOT_API_KEY`,
- no `SECRET_KEY`.

This is stronger than running the command merely as a separate user, because the container's
own process namespace means the command cannot read the backend's environment out of
`/proc` either. A variable a command legitimately needs is passed in explicitly.

### Giving a sandbox a GitHub credential

The one secret the mode *can* deliver is an opt-in GitHub token, and it is **off by default**:

```sh
OPENBOT_SHELL_DOCKER_GITHUB_TOKEN=github_pat_…      # fine-grained, scoped to chosen repositories
OPENBOT_SHELL_DOCKER_GIT_IDENTITY='My Bot <bot@example.com>'   # optional commit author
```

Make it a **fine-grained personal access token limited to the repositories this sandbox may touch**
(`contents: write` and `pull requests: write` are enough for the README's demo). That limit — not
anything OpenBot enforces — is what keeps a compromised command's reach small. The host's `~/.ssh`
and `~/.config/gh` are **never** mounted, and no git config file is written inside the container.

Delivery is deliberately not through either of the two obvious channels:

- `docker run -e GH_TOKEN=…` would put the token in the container's `Config.Env`, which
  `docker inspect` prints for anyone who can talk to the daemon.
- `docker exec -e GH_TOKEN=…` would put it in the argv of the host's `docker` client process, where
  `ps` prints it for any user on the host.

Instead, before the command runs, the server writes the values **over stdin** into a **tmpfs** at
`/run/openbot-shell-env` inside the container: the directory is mode `700` and the file mode `600`,
both owned by the sandbox user, so **root inside the container cannot read it** (verified against a
real daemon) and nothing lands on the host's disk. The command's shell sources that file before
`exec`ing, which is how `gh` sees `GH_TOKEN` and how `git` reaches `gh`'s credential helper (via
git's `GIT_CONFIG_*` environment, with `GIT_CONFIG_GLOBAL` pointed at `/dev/null`). Commits get their
author the same way, through `GIT_AUTHOR_*`/`GIT_COMMITTER_*` from `OPENBOT_SHELL_DOCKER_GIT_IDENTITY`
(default `OpenBot Shell <openbot-shell@users.noreply.github.com>`); the sandbox has no git config, so
without an identity a `git commit` fails with "Author identity unknown", and the default exists so
that it does not.

The token is a `SecretStr` in the settings, so a stray `repr`, log record or `model_dump` prints
`**********` rather than the value. The record a container carries of its own plan notes only
*whether* a credential was delivered (`git_credential=0|1`), never the token or a digest of it —
which is also why turning the setting **on** or **off** replaces an existing container (the boolean
is part of the plan it is compared against) while **rotating** the token reuses the container:
delivery happens per command. A container whose identity was emptied as well has *no tmpfs at all*,
so it could not be handed a token without being remade either. Both settings are environment-only, so
a bot cannot hand itself the operator's access through the settings API.

Only the **token** is off until you set it. The commit identity has a default, so a default sandbox
already gets the environment file, its tmpfs and the sourcing wrapper — the file simply carries no
`GH_TOKEN` line.

The trade-off, stated plainly: once the token is set, **every** command and patch in **every**
container of that server can read the whole token — the file is per container, not per command or
per thread-task — and can push to every repository the token covers. It is never written to logs,
run events or the workspace, but it is readable by the commands it exists for. Leave it unset unless
a thread genuinely needs to push, and scope the token narrowly when you set it.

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

The sandbox confines **`run_shell` commands and `patch_file` patches**. It is not a confinement of
the backend, and several things stay outside it:

- **Threads on the same egress network are not isolated from each other.** In `egress` mode every
  thread's container joins the one internal network, so one thread's command can reach another's
  container address directly — no proxy, no blocked-host note — and read whatever that container
  exposes. The network is what confines the *outside* (the host, your LAN, OpenBot's API); a network per
  thread is a named follow-up, not built here.
- **The kernel is shared.** A container is namespaces and cgroups, not a virtual machine. A
  kernel bug is an escape route. Hardening that would take gVisor or Firecracker, which
  OpenBot does not use.
- **The file tools, MCP servers and CLI bots still run as the backend.** `read_file`, `write_file`,
  `search_code` and friends are in-process; MCP servers and CLI-backed bots are separate processes
  that belong to the backend, with the backend's rights. `patch_file` is containerised (#456) along
  with `run_shell`: when the mode is on it is applied by the **container's** `patch(1)` in the same
  per-thread container, and when the mode is off by the host's, exactly as before. So the two tools a
  bot uses to run arbitrary commands are covered; the file tools are not. See
  [Tools and plugins](../../README.md#tools-and-plugins) and
  [MCP servers](../../README.md#mcp-servers).
- **The workspace mount is shared.** A command can write anything you can in the thread's
  working directory (that is the point), and it can leave a symlink that a file tool later
  follows.
- **A configured GitHub credential, within that token's own scope.** With
  `OPENBOT_SHELL_DOCKER_GITHUB_TOKEN` unset — the default — the sandbox holds no credential and can
  reach no repository. Once it is set, every command and patch in every container of the server can
  read the full token (the file is per container, not per command) and push to every repository that
  token covers. That repository scope, set on GitHub when you mint the token, *is* the confinement;
  OpenBot does not narrow it further. See
  [Giving a sandbox a GitHub credential](#giving-a-sandbox-a-github-credential).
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

For that reason the host socket is **not a default**: it is not in `compose.yaml` and a plain
`docker compose up` never mounts it. The recommended setup is to **run the backend on the host** and
put only the command containers in Docker, so no socket lives inside a container and the sandbox is
real. The other ways to have both, in rough order of how much they confine:

- a rootless Docker or a dedicated remote daemon on a separate host reached over a scoped endpoint;
- **the host socket explicitly opted in**, for people who accept that the sandbox then confines
  nothing against the backend itself. OpenBot treats this as *"this backend can own your host"* and
  ships it as a separate, opt-in file — `compose.shell-optin.yaml` — that you name yourself:

  ```bash
  OPENBOT_HOST_WORKSPACE="$PWD/workspace" \
    docker compose -f compose.yaml -f compose.shell-optin.yaml up --build
  ```

  It mounts the socket and, through `OPENBOT_SHELL_DOCKER_HOST_PATHS`, tells OpenBot where its
  `/workspace` lives on the host (see [Mapping container paths to host
  paths](#mapping-container-paths-to-host-paths)). `OPENBOT_HOST_WORKSPACE` is required rather than
  defaulted, so the host path is stated rather than guessed.

> **Why the mapping matters, and a refusal you may meet.** The daemon resolves a bind mount's source
> on the *host*, so a containerised backend holding the socket must be told how its paths line up. A
> plain `docker compose up` does not get the sandbox at all — with the mode on but no reachable
> daemon (or no mapping to say where paths live) every `run_shell` and `patch_file` returns an
> `error:` rather than falling back to running on the host. And if the mode is on, the backend is in a
> container, a daemon *is* reachable, and no mapping is configured, the server **refuses to start**
> rather than start its containers against a path you did not choose: set
> `OPENBOT_SHELL_DOCKER_HOST_PATHS`, or use `compose.shell-optin.yaml`, which does it for you.


## Where to go next

- Decide which bots may run commands or apply patches → [Bots](bots.md) and
  [Approvals and questions](approvals.md).
- The full trust model and security notes → [README → Trust model / security](../../README.md#trust-model--security).
- Configuration tables (`.env` and Settings) → [README → Configuration](../../README.md#configuration).
- Contributor-level design → [docs/architecture.md](../architecture.md).
