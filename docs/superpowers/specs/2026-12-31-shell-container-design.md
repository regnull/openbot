# Run shell commands in a container per thread: design

Status: design, 2026-12-31. For #448 (spike #145). Builds on
[`2026-09-29-shell-sandbox-design.md`](2026-09-29-shell-sandbox-design.md) (#198), which put the backend
in Docker and ran `run_shell` as a separate user — read that first, this note does not repeat it. The
prototype is #449, network policy #450, reuse/limits #451, image and git credentials #452.

## Problem

After #198 a shell command runs as `shell` with a minimal environment, so it cannot read the database,
`secret.key` or the provider keys. It is still an ordinary process on the shared kernel, in the backend's
container: it shares the root filesystem and sees the file tools, `patch_file` and MCP servers as
same-namespace siblings, and the note's last section calls out the shared kernel and the fact that the
shell can reach whatever the backend reaches. A container per thread gives the command its own filesystem,
its own process tree and (from #450) its own network, without changing the actor or tool API.

## 1. Per thread, not per command

One long-lived container per **thread** (`RunContext.thread_id`), reused across every command and every
run in that thread.

Per command is simpler — `docker run --rm` around each call, nothing to keep — but it throws away
everything that makes a command useful in a thread: the clone a bot just made, the installed dependency,
the built artifact, the shell history. A thread is already the unit the workspace (`workspace_root`,
`working_directory`) is scoped to, and the unit the user is paying for; paying a `docker run` per call and
losing state each time is worse than the unsandboxed process. The cost of per thread is lifecycle and
reaping (sections 2 and 6). The container dies with the thread, not with the run.

Two threads never share a container: `thread_id` is the key, so one thread cannot see another's files or
processes.

## 2. Lifecycle

Created **lazily on the first command of a thread**, not at thread creation: most threads never run a
shell command, and eagerly starting a container per thread wastes memory on every idle thread.

- **Create.** On the first `run_shell`/`patch_file` for a thread with no live container: `docker run -d`
  (name `openbot-shell-<thread_id>`, labelled), then `docker exec` the command into it. A per-thread lock
  in the backend makes the create idempotent when two runs for the thread race.
- **Reuse.** Later commands `docker exec` into the same container. Nothing is reloaded between commands, so
  files a previous command left are still there.
- **Removed.** When the thread is deleted, and by a sweeper for threads idle past a timeout (#451 covers
  the limits). Always `docker rm -f`: the note above records that killing the `docker exec` client does not
  stop the work inside, so stopping is `rm -f` (or a `timeout` inside the container).
- **Cancelled run.** The run's cancel path, not the container's, kills the command: signal the exec's
  process group inside the container, or `rm -f` the container and let it be recreated next command,
  exactly as `_kill_group` does today (`shell.py`). The container itself survives a cancel, so the thread
  keeps its files.
- **Backend restart.** Containers carry labels (`openbot.shell=1`, `openbot.thread=<id>`). On startup the
  backend **reclaims** rather than blindly reusing: it adopts containers whose thread still exists and
  `rm -f`s the rest (orphans from a crash). That guarantees a restart cannot leave two containers for one
  thread. If reclaim is skipped, the sweeper's idle timeout still cleans up.

## 3. Workspace mount

The container mounts the thread's workspace root — the same directory the file tools use
(`RunContext.workspace_root`, i.e. `WORKSPACE_ROOT` or the thread's `working_directory`) — with
`-v <workspace_root>:/workspace`. `cwd` stays relative to the workspace, unchanged.

- **Threads with their own working directory.** `working_directory` may be absolute or `~/…`
  (`validate_workspace_directory`) and need not sit under `WORKSPACE_ROOT`. Mount that path at
  `/workspace`, so the command's view matches the file tools'. A path that exists on the host but not in
  Docker's shared set is the failure below.
- **File ownership on Linux.** A bind mount keeps host ownership, so files written by the backend
  (`patch_file`, the file tools) and by the command are owned by different uids unless we align them. Run
  the command as the **uid/gid the backend runs as on the host** (`--user $(id -u):$(id -g)`, or a fixed
  `SHELL_UID`/`SHELL_GID` the entrypoint chowns to), so new files land owned by the operator. The earlier
  note used a shared `workspace` group with setgid; passing the host ids is cleaner here. Docker Desktop
  on macOS hides this (the VM owns everything) — Linux is where it bites.
- **Paths Docker Desktop does not share.** Docker Desktop shares only `/Users`, `/Volumes`, `/private`,
  `/tmp` and `/var/folders`; anything else fails with "Mounts denied". A thread whose `working_directory`
  is outside them (e.g. `/srv/...`) cannot be containerised as-is — the earlier note records the same gap
  for the backend. Fail the command with a clear message rather than silently running it unsandboxed.

## 4. Environment and secrets

The command sees **only** what the image and `docker run -e` give it: PATH, HOME, USER, LOGNAME and LANG.
No provider key, no `OPENBOT_API_KEY`, no `SECRET_KEY`. That is the #198 rule (minimal env) carried into
the container, and it is stronger, because the backend's `/proc/<pid>/environ` is in a different pid
namespace.

The backend does not forward its own environment. A thread that needs a variable gets it from an explicit
allowlist (the `-e` set), never from `os.environ`. A secret a command legitimately needs (a git token,
#452) is **not** passed either way: it would sit in the container's `Config.Env` (readable via `docker
inspect`) as a `docker run -e`, and in the host `docker` client's argv (readable via `ps`) as a `docker
exec -e`. It is instead written **over stdin** into a mode-600 file in a mode-700 tmpfs directory
(`/run/openbot-shell-env`) owned by the sandbox user, so it is readable by the sandbox user's own
commands — never by root inside the container, and never on the host's disk. The command's shell sources
that file before `exec`, which is how `gh` sees `GH_TOKEN` and how `git` reaches `gh`'s credential helper
(through git's `GIT_CONFIG_*` environment, not a config file). The same channel carries the sandbox's git
identity (`OPENBOT_SHELL_DOCKER_GIT_IDENTITY`, plain text). The token itself is a `SecretStr`, so it does
not print from `repr`/`model_dump`, and the container's plan record carries only whether a credential was
delivered — never the token or a digest of it.

## 5. Network

Default **off**: `--network none`. A command that does not need the network (run a test, edit files, grep)
should not reach the LAN, the cloud metadata service or the providers by default.

Opened up per thread by a setting (the policy itself is #450):

- `--network none` — loopback only, no route out.
- `--network openbot-egress` — a user-defined network for threads that need `git push`, `gh` or package
  installs, behind an egress proxy that allowlists hosts.
- `--network host` — **not supported**; it would put the command back beside the backend.

The switch is a Settings value the tool reads, not something the command can set for itself.

**As shipped (#450)**, one point is stronger than the sketch above: the egress network **must be
`--internal`**, and the allowlisting proxy is **not optional**. A plain bridge cannot satisfy the
reachability policy — measured on one, a command reached the Docker host and the operator's LAN
address, so the backend's own API was reachable too — and `--internal` is what the kernel enforces
against that. The proxy is therefore the *only* way out of an egress container: it is started as a
sidecar on the internal network, joined also to the default bridge for real egress, and it resolves a
name itself and refuses any address that is not globally routable. A network that is missing or not
internal is refused rather than used, so a misconfigured network cannot quietly widen the policy. The
mode and the allowlist are environment-only (`OPENBOT_SHELL_DOCKER_NETWORK`,
`OPENBOT_SHELL_DOCKER_EGRESS_NETWORK`, `OPENBOT_SHELL_DOCKER_ALLOW_HOSTS`), like the rest of the
sandbox, so a bot cannot widen its own confinement. `http_request` and `fetch_url` are not covered by
this policy: they run in the backend process and keep its network access.

## 6. The backend in Docker (`compose.yaml`)

The backend runs in a container (#198). To start sibling containers it needs a Docker client and an
endpoint — normally the host socket (`/var/run/docker.sock`) bind-mounted into the backend.

**Stated plainly: mounting the host socket gives the backend — and therefore any bot — control of the
host.** Anything that can talk to `dockerd` can start a privileged container, mount `/` and read every
secret; the sandbox then confines nothing. So this is **not supported as a default and is not shipped in
`compose.yaml`.** Options, best first:

1. **Don't run the backend in compose for this.** Run the backend on the host (as today) and only the
   command containers in Docker. No socket inside a container; the sandbox is real. This is what the
   prototype (#449) targets.
2. **Rootless Docker or a dedicated remote daemon** for sandboxes, on a separate host/VM, reached over a
   scoped endpoint. The backend never holds the host socket.
3. **The host socket, explicitly opted in** (`OPENBOT_SHELL_DOCKER=1`), for people who understand the trade
   and accept a weaker sandbox than the backend's own isolation — documented as "this backend can own your
   host".

**Shipped (this note's follow-up PR).** Options 1 and 2 are not code in this repository (they are choices
about where you deploy), so what is implemented here is option 3, made explicit rather than implicit:

- `compose.yaml` is **unchanged** and mounts no socket; a plain `docker compose up` therefore never gets the
  sandbox. `backend/tests/test_compose_shell_optin.py` pins both directions of that — that the base file
  reaches no socket, and that the override still mounts the one the mode needs — because either alone is
  satisfiable by an accident.
- `compose.shell-optin.yaml` is the opt-in, applied only by naming it (`docker compose -f compose.yaml -f
  compose.shell-optin.yaml up`). It sets `OPENBOT_SHELL_DOCKER=1` and bind-mounts `/var/run/docker.sock`,
  and its header states the consequence in those words: *this backend can own your host*.
- **The host-path mapping.** Giving the daemon the socket exposes a real bug rather than just a risk: a bind
  mount's source is resolved by the daemon against **its own** filesystem, and a containerised backend sees
  `WORKSPACE_ROOT=/workspace`, so `docker run -v <source>` would mount the *host's* `/workspace` instead of
  the directory OpenBot serves. `OPENBOT_SHELL_DOCKER_HOST_PATHS` (environment-only, `seen=on-host` pairs,
  longest prefix wins) is the operator's statement of how the two line up, applied in `to_host()` to the one
  path that escapes to the daemon — the `-v` source in `_plan` (`shell_container.py`). Mask targets are
  *container* paths, so they need no translation. The map is part of the plan digest, so changing it remakes
  the container rather than leaving it running against the old host path.
- **Two fail-closed refusals.** With a map configured, a workspace path no pair covers is **refused** (`to_host`
  raises — it never guesses); and if the mode is on, the process is in a container, a daemon is reachable, and
  no map is configured at all, the server **refuses to start** (`config.py`'s
  `_shell_docker_in_a_container_needs_a_host_path_map`), naming the setting. Both are about running a command
  somewhere the operator did not choose; the second would be silent otherwise, since the daemon would happily
  mount the host's own `/workspace`.

Still not done here: a rootless/remote daemon (option 2) is a deployment choice no code can ship.

## 7. Which tools are covered

`run_shell` is the main one, and `patch_file` the second — it `exec`s the host `patch(1)`
(`tools/builtin/files.py:373`). Both become `docker exec` into the thread's container. Everything else that
starts a process is out of scope for this note and stays as it is:

- **File tools** (`read_file`, `write_file`, `edit_file`, `search_code`, …): in-process, confined by
  `resolve_in_workspace`, not a child process.
- **MCP servers**: started once per server as a long-lived child of the backend (`mcp/manager.py`), outside
  any thread. Confining them means one process per (server, thread) — a separate change.
- **CLI bots** (`runtime/cli_agents/base.py`): the agent CLI runs as its own process tree, outside
  `run_shell`. Same story — a later change.
- `git`, `snapshot`, `search`: backend-internal children, not bot-visible commands.

So this note confines the two tools a bot uses to run arbitrary commands; it is not a confinement of the
backend itself.

Both halves are shipped: `run_shell` in #449/#450/#451/#452 and `patch_file` in #456. `patch_file`
builds the container's command from the same `prepare`/`finish` pair `run_shell` uses, so the patch
lands in the thread's one container, and pipes the diff on the exec's **stdin** rather than as an
argument — a diff is file contents, and the rule the sandbox's credential follows applies to it too. A
container it cannot reach is an error result, never a host fallback.

## 8. What is still not confined

- **The kernel is shared.** A container is namespaces and cgroups, not a VM; a kernel bug is an escape.
  gVisor or Firecracker would close that and are out of scope.
- **The file tools, MCP servers and CLI bots still run as the backend**, in the backend's container, with
  the backend's rights — the earlier note's gap, unchanged. `patch_file` is no longer one of them (#456):
  with the mode on it runs in the thread's container.
- **The workspace bind mount is shared** with the host and the backend, so a command can write anything the
  operator can in that directory (that is the point), including a symlink the file tools could later
  follow.
- **A command given the network** (#450) is on an *internal* network, so the kernel — not policy — is
  what keeps the host, the LAN and OpenBot's own API unreachable; what it can reach beyond that is the
  egress proxy's allowlist. The network's members are that proxy **and every other egress-mode thread's
  container**, so thread-to-thread reachability is not confined: what is confined is the outside.
  `http_request`/`fetch_url` are outside all of this (they run in the backend), so a bot can still
  reach anything the backend can through them.
- **Resource use is bounded as of #451, not by this note.** `docker run` sets `--cpus`, `--memory`
  and `--pids-limit` (defaults 2 CPUs / 2 GiB / 512 processes, all `OPENBOT_SHELL_DOCKER_*`
  environment-only), so a command is capped and a command killed by the cap is reported as a
  resource-limit error rather than a bare exit code. What is still unbounded is **disk**: the
  workspace is a bind mount and takes whatever the host filesystem allows, and `/tmp` inside the
  container is only as small as the tmpfs makes it.
- **The host Docker daemon**, if the backend is given the socket, is not confined at all (section 6).
- **The path a containerised backend mounts from is only as right as its mapping.** The daemon resolves a
  bind mount's source on the *host*, so with the socket mounted the operator must state the correspondence
  (`OPENBOT_SHELL_DOCKER_HOST_PATHS`); an uncovered workspace path is refused and a containerised backend
  with no mapping at all refuses to start (section 6). What that does not do is verify the mapping is
  *correct*: if it names a host directory that is not the one the backend serves, OpenBot mounts what it was
  told to.
- **A configured GitHub credential** (#452), once set: the file is per container, not per command, so every
  `run_shell` command in every container of that server can read the whole token. What confines it is the
  token's own fine-grained repository scope on GitHub's side, not anything OpenBot enforces; unset (the
  default) means no credential exists in the sandbox. It is absent from logs, run events, `docker inspect`,
  `ps` and the workspace.

## Follow-ups

- #449 — prototype: the tool layer, `docker exec`, one container per thread.
- #450 — network policy.
- #451 — reuse, cleanup and resource limits.
- #452 — default image and git credentials. **Shipped**: the image is
  [`docker/shell-sandbox.Dockerfile`](../../../docker/shell-sandbox.Dockerfile) →
  `ghcr.io/regnull/openbot-shell:latest` (284 MB arm64 / 259 MB x64, one multi-arch build), and the
  credential/identity travel over stdin into a tmpfs as described in section 4. Set with
  `OPENBOT_SHELL_DOCKER_IMAGE` / `_GITHUB_TOKEN` / `_GIT_IDENTITY`, all environment-only.
- A **network per thread** (named in section 8): the egress network currently carries every thread's
  container, so threads are not isolated from one another. Owned by no issue yet.
