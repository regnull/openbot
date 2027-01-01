"""Run a thread's shell commands in a per-thread Docker container.

Design: `docs/superpowers/specs/2026-12-31-shell-container-design.md` (#448); this module is the
prototype for #449. It is off unless `OPENBOT_SHELL_DOCKER` is set in the environment, and when it
is on `run_shell` executes the command with `docker exec` inside one long-lived container per
thread instead of on the host. The tool's arguments, result format and output cap do not change.

The rule this module is built around: **never fall back to the host.** Every failure — no `docker`
binary, no daemon, a missing image, an image without `bash`/`setsid`, a workspace path Docker does
not share, a kill that cannot reach the command tree — comes back as an error result, so a
misconfiguration cannot silently turn a confined command into an unconfined one.

What the command gets (design sections 3-5):

* the thread's workspace (`RunContext.workspace_root`) mounted at ``/workspace``, which is also its
  working directory; `cwd` stays relative to the workspace, as before;
* ``--network none`` — no route out of the container; or, with `OPENBOT_SHELL_DOCKER_NETWORK=egress`,
  an *internal* network the allowlisting proxy in `shell_egress_proxy.py` is also on (issue #450 — see
  `_network_args`, `_ensure_network`). Neither mode has a route to the Docker host, the operator's LAN
  or OpenBot's own API. In `egress` mode the network's members are that proxy **and every other
  egress-mode thread's container**, so a command can reach a sibling thread's address directly —
  without the proxy and with no `BLOCKED` line. The network confines the *outside*; it does not
  isolate threads from each other (a per-thread network is a named follow-up);
* no part of the server's environment. The container's environment is the image's own plus the
  allowlist in `_env_args`; the client's environment is never forwarded, and the backend's
  ``/proc/<pid>/environ`` is in another pid namespace;
* the uid/gid from `ShellDockerConfig` (the operator's by default), so files it writes into the
  shared workspace keep the operator's ownership on Linux.

What it must not reach (design section 3): the database, `secret.key` and the server's home. The home
is absent unless the thread's own working directory *is* the home — only that directory is mounted.
Inside the mount two things are hidden from the command: the state directory, wherever the resolved
`OPENBOT_ROOT_DIRECTORY` puts it, and `ShellDockerConfig.hidden_files`, plus the server's own key
files. Every position is *computed*, not assumed: the state directory is not necessarily `.openbot`
at the top of the mount (the mount is the thread's directory, which may be any absolute or `~/`
path), and a relative hidden name is resolved against the mounted directory rather than the server's
working directory. A path outside the mount is unreachable and needs no mask; a mount that *is* the
state directory, or that sits inside something the operator asked to hide, is refused rather than
exposed. See `container_masks`.

A container's masks are executed once, by `docker run`, and cannot be added to afterwards — but the
server writes its key file *lazily*, on the first secret it stores. So the masks are re-computed
before **every** command and the container is remade when they have moved on (its own record of what
it hides is the `MASK_LABEL` label, read back at startup by `reclaim`); a command therefore never
runs in a container that hides less than the plan for that command asks for.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from openbot.config import ShellDockerConfig

log = logging.getLogger(__name__)

CONTAINER_LABEL = "openbot.shell"     # every container this module creates carries these labels
THREAD_LABEL = "openbot.thread"       # ...so a restart can tell its own containers from a stranger's
IMAGE_LABEL = "openbot.image"
# What a container hides is fixed by `docker run`, and the server writes its key file *lazily*, so a
# container made before the key existed hides less than the plan asks for. The digest of the masks a
# container was created with goes on it as a label, so any later command — and `reclaim`, after a
# restart — can tell whether its plan has moved on and the container has to be remade.
MASK_LABEL = "openbot.shell.masks"
NAME_PREFIX = "openbot-shell-"
# The egress proxy (#450), one per egress network, named from a digest of that network's name so two
# servers sharing a daemon and a network share the one proxy. It carries its own label — *not* the
# `openbot.shell` one `reclaim` sweeps — and is not per thread, so the thread sweep leaves it alone;
# it is reused across restarts and removed by hand (idle cleanup is #451).
PROXY_NAME_PREFIX = "openbot-shell-proxy-"
PROXY_LABEL = "openbot.shell.proxy"
EGRESS_PORT = 8888
WORKSPACE = "/workspace"
# The state directory's name (workspace.STATE_DIR) and its position in the container when no root
# directory is set: exactly where the app itself keeps `.openbot` under a workspace. Masked by a
# tmpfs when anything is mounted at that path. When OPENBOT_ROOT_DIRECTORY *is* set the state
# directory is `<root>/.openbot` and may sit deeper inside the mount — `container_masks` moves the
# mask to the resolved position rather than assuming this one.
STATE_DIR_NAME = ".openbot"
STATE_DIR_IN_CONTAINER = f"{WORKSPACE}/{STATE_DIR_NAME}"
HOME_IN_CONTAINER = "/tmp"
# The name the egress proxy answers to on the egress network. A fixed alias is enough because the proxy
# is per *network*, not per thread. Every egress-mode thread's container is on that network as well, so
# the alias is what distinguishes the proxy's address from a sibling thread's.
PROXY_ALIAS = "openbot-shell-proxy"
# PATH inside the container: the standard one, not the server's (which points at its venv).
CONTAINER_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# bash leads its own session, so the tree it starts (background jobs included) shares one process
# group whose id is the wrapper's pid. $1 is the file the id is written to, $2 the command.
EXEC_WRAPPER = 'echo $$ > "$1"; exec bash -lc "$2"'
EXEC_PGID_DIR = "/tmp"
# Checked once, when the container is created: an image without these cannot run a command the way
# this module does, so failing here is better than failing on the first command. `sleep infinity`
# then keeps the container alive and idle between commands.
READINESS = ('command -v bash >/dev/null 2>&1 && command -v setsid >/dev/null 2>&1 || '
             '{ echo "openbot: this image needs bash and setsid" >&2; exit 1; }; exec sleep infinity')
READY_TIMEOUT = 15.0        # seconds to wait for a new container to reach a running state
READY_POLL = 0.25           # ...polled at this interval, twice in a row before it counts as ready
CONTROL_TIMEOUT = 30.0      # ceiling for a control command (run/inspect/rm); not the command itself
CREATE_TIMEOUT = 180.0      # `docker run` may have to pull the image


class ShellContainerError(RuntimeError):
    """The command could not be run in a container. The caller turns this into an error result and
    must not run the command on the host instead."""


class _Done(NamedTuple):
    """What a control command returned. Small and plain so unit tests can fake it."""

    rc: int
    out: str
    err: str


@dataclass
class ShellResult:
    """One command's outcome, in the same shape the host path produces."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    # A note appended to the result when the sandbox's policy, rather than the command, is what failed
    # it (#450): what the egress proxy refused while the command ran. Kept separate from stderr so the
    # caller can report it as the sandbox's explanation without pretending the command printed it.
    blocked: bytes = b""


async def _docker(*args: str, timeout: float = CONTROL_TIMEOUT, input: bytes | None = None) -> _Done:
    """Run one `docker` control command. A missing binary is a ShellContainerError, not an OSError,
    so every caller fails closed the same way."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args,
            stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except (FileNotFoundError, OSError) as e:
        raise ShellContainerError(f"docker is not available ({e.__class__.__name__}: {e})") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(input), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ShellContainerError(f"docker {' '.join(args[:2])} did not finish within {timeout:g}s") from None
    return _Done(proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace"))


async def _spawn(*argv: str) -> asyncio.subprocess.Process:
    """The `docker exec` client for one command. Separate from `_docker` because the caller needs the
    live process (to stream and to time out), and a seam the unit tests can stand in for."""
    return await asyncio.create_subprocess_exec(
        "docker", *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


def _env_args() -> list[str]:
    """`docker run`/`docker exec -e` pairs: the only variables the command sees from us. The image's
    own environment is also there (nothing can remove it through `docker exec`), so the README says
    to use an image that does not bake secrets into ENV."""
    return ["-e", f"HOME={HOME_IN_CONTAINER}", "-e", "USER=openbot", "-e", "LOGNAME=openbot",
            "-e", "LANG=C.UTF-8", "-e", f"PATH={CONTAINER_PATH}"]


def _proxy_env(config: ShellDockerConfig) -> list[str]:
    """The variables that point the command's tools at the egress proxy (#450), in the cases each
    tool reads: `http_proxy`/`https_proxy` for curl, git and pip; the uppercase forms for the ones
    that only read those; `all_proxy` for the rest. `no_proxy` is *cleared* rather than inherited —
    an image that sets `NO_PROXY=*` would otherwise let a command try to talk straight out, and off this
    network there is no route and no name resolution, so the proxy is the only way to an allowed host.
    It is deliberately not a confinement of its own: the internal network is what confines, and these
    make its one route usable without a per-tool configuration."""
    url = f"http://{PROXY_ALIAS}:{EGRESS_PORT}"
    return ["-e", f"http_proxy={url}", "-e", f"https_proxy={url}", "-e", f"all_proxy={url}",
            "-e", f"HTTP_PROXY={url}", "-e", f"HTTPS_PROXY={url}", "-e", f"ALL_PROXY={url}",
            "-e", "no_proxy=", "-e", "NO_PROXY="]


def _network_args(config: ShellDockerConfig) -> list[str]:
    """The `docker run` arguments for the configured network mode (#450). "none" is the default: no
    route at all. "egress" joins the internal network the caller has already been checked to be
    internal, and points the command's tools at the proxy on it. That network carries the proxy and
    every other egress-mode thread's container; the kernel is what keeps the command off the host and
    the LAN, and `_proxy_env` is what directs it to the proxy rather than to a sibling."""
    if config.network == "egress":
        return ["--network", config.egress_network, *_proxy_env(config)]
    return ["--network", "none"]


def container_name(thread_id: str) -> str:
    return f"{NAME_PREFIX}{thread_id}"


def proxy_name(egress_network: str) -> str:
    """The proxy for one egress network: shared by every thread on it and across restarts, so its name
    is derived from the network's name rather than from a thread."""
    digest = hashlib.sha256(egress_network.encode()).hexdigest()[:8]
    return f"{PROXY_NAME_PREFIX}{digest}"


@dataclass(frozen=True)
class ContainerMasks:
    """What the container plan hides *inside* the mount, as container paths.

    `tmpfs` directories are replaced by an empty filesystem; `files` are replaced by `/dev/null`
    (readable, empty, writes discarded, the host file untouched). `unplaced` names configured entries
    that could not be turned into a path at all, and `plan_container` **refuses** to build a container
    for them rather than pretending they were masked."""

    tmpfs: tuple[str, ...]
    files: tuple[str, ...]
    unplaced: tuple[str, ...] = ()


def mask_signature(masks: ContainerMasks, network: str = "none",
                   egress_network: str = "openbot-egress",
                   allow_hosts: tuple[str, ...] = ()) -> str:
    """A short digest of a container's whole *plan* — what it hides **and** the network it is given —
    for the label a container carries and for the per-command check that it still matches. Sorted, so
    it depends on the *set* of masks and not on the order they happened to be computed in, and
    prefixed per kind so a directory mask and a file mask of the same path are not the same digest.

    The network is part of it (#450) and not a separate record: a container's network is fixed by
    `docker run` exactly as its mounts are, so switching the mode — or the egress network, or the
    allowlist the proxy serves — has to remake the container. Folding it into the same digest means the
    one existing mechanism (record the digest, compare, replace) covers the network too, and a
    container made in one mode can never be reused in the other. The defaults describe a config with
    the mode off, which is what a caller passing masks alone is asking about."""
    material = "\n".join([f"dir {p}" for p in sorted(masks.tmpfs)]
                         + [f"file {p}" for p in sorted(masks.files)]
                         + [f"net {network}",
                            f"egress {egress_network} {','.join(sorted(allow_hosts))}"])
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def plan_signature(config: ShellDockerConfig, masks: ContainerMasks) -> str:
    """The digest of one container's plan, from the config that made it. The one call the manager, the
    label and the tests all use, so the plan a container records and the plan compared against it are
    always built the same way."""
    return mask_signature(masks, config.network, config.egress_network, config.allow_hosts)


def proxy_signature(config: ShellDockerConfig) -> str:
    """The digest the egress proxy container records (#450): what the proxy *is* — the image it runs
    in, the network it serves and the hosts it allows. A changed allowlist therefore replaces the
    proxy rather than leaving running containers pointed at a proxy that would refuse the new host."""
    material = f"proxy {config.image} {config.egress_network} {','.join(sorted(config.allow_hosts))}"
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _proxy_conflict(name: str, recorded: str, wanted: str) -> ShellContainerError:
    """The error for a proxy name another server holds with a different plan. On a shared daemon two
    servers may be configured differently, and the name is derived from the network alone, so the loser
    of the race must fail its command rather than remove the winner's proxy and break *its* commands
    (#450 review, blocker A). Fail closed, and name both plans so the operator can see why."""
    return ShellContainerError(
        f"the shell sandbox's egress proxy {name} is held by another OpenBot server on this daemon with "
        f"a different plan ({recorded or 'nothing'}); this command needs {wanted}. Run the servers with "
        "the same shell-sandbox egress settings, or give each one its own network")


def proxy_source() -> str:
    """The egress proxy's program, read from the module beside this one so there is a single copy and
    it is the one the unit tests exercise. Sent to the daemon as `python -c <source>`, which keeps the
    proxy inside the configured image — no extra build, no second image to pull or keep fresh."""
    return (Path(__file__).with_name("shell_egress_proxy.py")).read_text()


def _placements(raw: str, root: Path, config_root: Path | None,
                server_dir: Path | None = None) -> list[Path]:
    """Every host path one configured mask could refer to. An absolute path is itself. A relative
    name is tried under the mount first — "mask this name wherever the command can see it" — then
    under `WORKSPACE_ROOT`, which the docs say such a name is relative to, and finally under the
    server's own working directory, which is where the server *itself* reads the same name from
    (`.env`, the default `secret.key`). (Resolving against the server's working directory *alone* is
    how a name used to point at a path the mount did not have and then vanish without a word; as one
    base among three it only ever hides more, since a path outside the mount is discarded anyway.)"""
    entry = Path(raw).expanduser()
    if entry.is_absolute():
        return [_resolve(entry)]
    bases = [root, config_root, server_dir]
    seen: list[Path] = []
    for base in bases:
        if base is None:
            continue
        candidate = _resolve(base / entry)
        if candidate is not None and candidate not in seen:
            seen.append(candidate)
    return seen


def _resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):     # ValueError: an embedded null byte, say
        return None


def container_masks(config: ShellDockerConfig, workspace_root: Path) -> ContainerMasks:
    """The masks for a mount of `workspace_root`, with every position *computed*.

    There is no fixed place to hide. The mount is the thread's own directory, which may be any
    absolute or `~/` path; the server's state directory is `<OPENBOT_ROOT_DIRECTORY>/.openbot` or the
    directory holding a local database, so it may sit anywhere — deep inside the mount, or nowhere
    near it. So the server's state directory (database, `secret.key`) is masked wherever it resolves
    *inside* the mount, and the conventional `<workspace>/.openbot` is masked too — another instance
    rooted at this workspace would keep its own database and `secret.key` there.

    Only paths that already exist are masked, except the server's own state directory: Docker creates
    a missing mask target *on the host*, so masking an absent name would leave a stray directory (or
    character device) in the operator's working directory. The server's state directory is the one
    exception because it is the server's own path (created at startup anyway) and because masking it
    unconditionally is what keeps a `secret.key` written *after* the container was created hidden —
    the mask is fixed when the container is made, so it cannot wait for the file to appear. (A key
    file cannot be masked the same way: Docker would create it on the host. Instead the *plan* is
    re-made before every command and the container replaced when a key file has appeared — see
    `ShellContainerManager._ensure`.)

    Fails closed, rather than exposing the mount, when hiding would have to cover the whole mount:
    the thread's directory *is* the server's state directory, or *is* a configured entry. It likewise
    refuses a mount that is the server's home directory or contains it — the whole home, dotfiles and
    `~/.ssh` included, would be in the command's reach and no mask can cover that (design section 3,
    criterion 3: the rest of the home must not be readable from inside)."""
    root = Path(workspace_root).resolve()
    home = _resolve(Path.home())

    if home is not None and (root == home or root in home.parents):
        raise ShellContainerError(
            f"refusing to mount {root} for a shell command: it is the server's home directory (or "
            "contains it), so the container would have the operator's whole home — dotfiles, "
            "~/.ssh, other projects — in reach, which this mode is meant to prevent")

    state = _resolve(Path(config.state_dir)) if config.state_dir is not None else None
    if state is not None and state == root:
        raise ShellContainerError(
            f"{root} is OpenBot's state directory: mounting it would hand the command the database "
            "and secret.key, and masking the whole mount would leave nothing to run the command in")

    def inside(path: Path | None) -> str | None:
        """The in-container path for a host path strictly inside the mount, else None."""
        if path is None or root not in path.parents:
            return None
        return f"{WORKSPACE}/{path.relative_to(root).as_posix()}"

    tmpfs: list[str] = []
    files: list[str] = []
    unplaced: list[str] = []
    hidden: set[str] = set()

    def add(host: Path, container_path: str, as_dir: bool | None = None) -> None:
        hidden.add(container_path)
        directory = host.is_dir() if as_dir is None else as_dir
        (tmpfs if directory else files).append(container_path)

    def covered(container_path: str) -> bool:
        return any(container_path == m or container_path.startswith(f"{m}/") for m in hidden)

    # This server's own state directory, wherever it lands inside the mount — masked whether or not it
    # exists yet, because the mask is fixed when the container is created and the database (or a
    # later-written secret.key) must not appear inside a container that is already running.
    state_in_container = inside(state)
    if state is not None and state_in_container is not None:
        add(state, state_in_container, as_dir=True if not state.exists() else None)

    # This server's own key files (`secret_key_file`, and the legacy `mcp_token_key_file`), wherever
    # they resolve inside the mount. They are **not** inside the state directory: they default to
    # `./secret.key` and `./mcp_token.key`, beside it. Only a path that already exists is masked —
    # a mask at an absent path makes Docker *create* it on the host (a mode-000 file, and any missing
    # parents), which would leave a stray file in the operator's directory and stop the server from
    # ever generating its key there. An existing key file is masked as a file (via `/dev/null`), never
    # as a directory mount, so the real key on the host is untouched and unreadable from inside.
    for raw in config.secret_files:
        secret = _resolve(Path(raw))
        container_path = inside(secret)
        if container_path is None or covered(container_path):
            continue                    # outside the mount: unreachable; covered: already hidden
        if not secret.exists():
            continue                    # nothing there to hide (and a mask would create it)
        add(secret, container_path)

    # The conventional state directory of a workspace that is also a root directory: masked only if
    # it is really there, so an unrelated workspace is not given a stray `.openbot` directory.
    conventional = root / STATE_DIR_NAME
    conventional_in_container = inside(conventional)
    if conventional_in_container is not None and not covered(conventional_in_container) \
            and conventional.exists():
        add(conventional, conventional_in_container)

    config_root = _resolve(Path(config.workspace_root)) if config.workspace_root else None
    # The server reads relative paths (`.env`, the default `secret.key`) from its own working
    # directory, so a relative hidden name means that path too when the mount contains it.
    server_dir = _resolve(Path.cwd())
    for raw in config.hidden_files:
        placements = _placements(raw, root, config_root, server_dir)
        if not any(place is not None for place in placements):
            unplaced.append(raw)
            continue
        for path in placements:
            if path is None:
                continue
            if path == root:
                raise ShellContainerError(
                    f"{raw!r} is the thread's own working directory: masking the whole mount would "
                    "leave nothing to run the command in")
            container_path = inside(path)
            if container_path is None:
                continue            # outside the mount: not reachable from the container anyway
            if covered(container_path):
                continue            # *this* placement is hidden by a tmpfs above it, not the name:
                                    # a relative name has several placements and the others still
                                    # need their own mask (a `.openbot` below a masked one, say)
            if not path.exists():
                continue            # nothing there to hide (a mask would create it in the workspace)
            add(path, container_path)
            # No `break`: a *relative* name is resolved against three bases on purpose, and more than
            # one of them can exist under the mount at once (a `.env` at the mount root and another in
            # the server's own directory, the layout the README's `cd backend` snippets produce). The
            # first match used to win, which left the second copy readable.

    return ContainerMasks(tuple(tmpfs), tuple(files), tuple(unplaced))


@dataclass(frozen=True)
class ContainerPlan:
    name: str
    argv: list[str]          # `docker` arguments that create the container
    masks: ContainerMasks    # what the plan hides inside the mount
    signature: str           # the digest of the whole plan, as recorded on the container
    network: str = "none"    # "none", or "egress" with the internal network to join
    egress_network: str = "openbot-egress"


def plan_masks(config: ShellDockerConfig, workspace_root: Path) -> ContainerMasks:
    """The masks for a mount of `workspace_root`, refusing a configured name that resolves to no host
    path at all. A separate call from `plan_container` because the manager re-plans on *every* command
    (what the filesystem holds changes as the server runs), and both places must make the same
    fail-closed decision about an unusable name."""
    masks = container_masks(config, Path(workspace_root).resolve())
    if masks.unplaced:
        # A configured name that resolves to no host path at all would hide nothing while the
        # operator believes it is masked, so the container is refused rather than started (the same
        # fail-closed rule as the other refusals). A name that does resolve, but lands outside the
        # mount, is not an error: nothing there is reachable from inside, so there is nothing to hide.
        raise ShellContainerError(
            "these configured hidden files could not be resolved to a path, so the container would "
            f"not hide them: {', '.join(masks.unplaced)}")
    return masks


def plan_container(config: ShellDockerConfig, thread_id: str, workspace_root: Path) -> ContainerPlan:
    """The `docker run` for one thread's container. Pure, so the unit tests can check the mounts and
    the environment without a daemon (which is the point of keeping it out of the class below)."""
    root = Path(workspace_root).resolve()
    return _plan(config, thread_id, root, plan_masks(config, root))


def _plan(config: ShellDockerConfig, thread_id: str, root: Path,
          masks: ContainerMasks) -> ContainerPlan:
    """Build the arguments from masks that are already resolved, so the label a container carries and
    the mounts it is given always describe the same plan."""
    name = container_name(thread_id)
    signature = plan_signature(config, masks)
    argv = ["run", "-d", "--name", name,
            "--init",                       # a PID 1 that reaps what killed commands leave behind
            *_network_args(config),
            "--label", f"{CONTAINER_LABEL}=1", "--label", f"{THREAD_LABEL}={thread_id}",
            "--label", f"{IMAGE_LABEL}={config.image}",
            "--label", f"{MASK_LABEL}={signature}",
            "-v", f"{root}:{WORKSPACE}", "-w", WORKSPACE,
            *_env_args()]
    for path in masks.tmpfs:
        # An empty filesystem over the state directory: anything the real one holds is gone from the
        # container, and the host's copy is untouched.
        argv += ["--tmpfs", path]
    for path in masks.files:
        # A bind mount over the file: reading it returns EOF, writing is a no-op, and the real file
        # on the host is untouched.
        argv += ["-v", f"/dev/null:{path}"]
    argv += ["--entrypoint", "sh", config.image, "-c", READINESS]
    return ContainerPlan(name=name, argv=argv, masks=masks, signature=signature,
                         network=config.network, egress_network=config.egress_network)


def _lost_the_name(done: _Done) -> bool:
    """Whether a failed `docker run` failed *because the name was taken* — a race lost to another
    server, and recoverable — rather than at the daemon's own hand (an image it cannot use, a mount it
    denies), which another `run` would only repeat. Docker's wording is
    `Conflict. The container name "/x" is already in use` (#450 review, blocker A')."""
    return "conflict" in (done.err or done.out or "").lower()


def _why(done: _Done) -> str:
    """Docker's own message, so "Mounts denied", "No such image" and friends reach the model.

    The *matching* line, not blindly the last one: when `docker run` fails on a name conflict it prints
    `Conflict. The container name "/x" is already in use` and *then* a usage hint
    (`Run 'docker run --help' for more information`), so taking the last line hands the model the hint
    and hides the cause (#450 review). The last line is still the answer when nothing identifies
    itself, because some daemon errors are a single line."""
    lines = [line.strip() for line in (done.err or done.out or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("Run '", "See '")):
            continue
        if line.startswith("docker:") or "error" in line.lower() or "denied" in line.lower() \
                or "conflict" in line.lower() or "no such" in line.lower():
            return line
    return lines[-1] if lines else f"docker exited {done.rc}"


class ShellContainerManager:
    """One container per thread, created lazily on a thread's first command and reused after that.

    Lives on `Services` for the process's lifetime. Holds no state a restart needs: a container
    that outlives the process is either adopted at startup (`reclaim`) or removed as an orphan.
    """

    def __init__(self, config: ShellDockerConfig) -> None:
        self.config = config
        self._ids: dict[str, str] = {}
        # The mask signature each live container was created with. Kept beside the id because the
        # container's own copy of it (the `MASK_LABEL` label) is only read back at startup, by
        # `reclaim`; within a process this is what the per-command check compares against.
        self._signatures: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # One lock per egress network, holding the proxy's start. Separate from the per-thread locks
        # because the proxy is shared by every thread and is ensured *before* a thread lock is taken.
        self._proxy_locks: dict[str, asyncio.Lock] = {}

    def _lock(self, thread_id: str) -> asyncio.Lock:
        # A plain dict is safe here: asyncio runs one task at a time between awaits.
        lock = self._locks.get(thread_id)
        if lock is None:
            lock = self._locks[thread_id] = asyncio.Lock()
        return lock

    def adopt(self, thread_id: str, container_id: str, signature: str | None = None) -> None:
        """Take over a container that already exists under our name. `signature` is the masks it was
        created with, as read back from its label; None means it could not be read (an older container,
        or one whose label is missing), and the next command then remakes it rather than trusting it."""
        self._ids[thread_id] = container_id
        if signature is None:
            self._signatures.pop(thread_id, None)
        else:
            self._signatures[thread_id] = signature

    async def remove(self, thread_id: str) -> None:
        """Drop the thread's container: `rm -f` because stopping the client does not stop the work
        inside. The next command for the thread starts a fresh one."""
        self._ids.pop(thread_id, None)
        self._signatures.pop(thread_id, None)
        done = await _docker("rm", "-f", container_name(thread_id))
        if done.rc != 0 and "No such container" not in done.err:
            log.warning("could not remove shell container for thread %s: %s", thread_id, _why(done))

    async def _is_running(self, container_id: str) -> bool:
        done = await _docker("inspect", "-f", "{{.State.Running}}", container_id)
        return done.rc == 0 and done.out.strip() == "true"

    async def _ensure(self, thread_id: str, workspace_root: Path) -> str:
        # Re-plan before *every* command. What has to be hidden depends on the filesystem — the server
        # writes its key file lazily, on the first secret it stores — while the masks of a container are
        # fixed when `docker run` executes them and cannot be added to afterwards. So a command only
        # runs in a container whose recorded masks match the plan made for this command: a container
        # that predates the key file is replaced rather than reused. `plan_masks` (not
        # `container_masks`) so a name that has become unusable refuses the command here too.
        masks = plan_masks(self.config, workspace_root)
        signature = plan_signature(self.config, masks)
        # The network is part of the plan (it is in the signature above), but it can be missing or not
        # be internal, and then the container must not be made at all: this is the fail-closed check
        # for the whole feature, done here so *every* path to `docker run` passes through it.
        await self._ensure_network()
        cached = self._ids.get(thread_id)
        if cached is not None and self._masks_still_fit(thread_id, signature) \
                and await self._is_running(cached):
            return cached
        async with self._lock(thread_id):
            # Re-check under the lock: another run of the same thread may have created it meanwhile.
            cached = self._ids.get(thread_id)
            if cached is not None:
                if self._masks_still_fit(thread_id, signature) and await self._is_running(cached):
                    return cached
                # Stale masks (a key file appeared), or the container is gone: drop it, then make the
                # one the plan asks for.
                await self.remove(thread_id)
            # An *adopted* container is the one case the in-process check above cannot catch: the name
            # was taken when `docker run` ran (a leftover from an earlier process, or one a crash left
            # between `docker run` and the startup `reclaim`), so the manager holds no record for the
            # thread and `_create` hands back what the container itself records. That record is compared
            # with this command's plan here: a container that hides less (a key file written since it
            # was made) — or one that cannot be shown to hide what the plan asks for at all, because it
            # records nothing readable — is dropped and made again rather than reused for this command.
            # The same rule `reclaim` applies at startup. Bounded, so a container that somehow cannot be
            # replaced fails the command closed instead of looping.
            for _ in range(2):
                container_id, actual = await self._create(thread_id, workspace_root, masks, signature)
                if actual == signature:
                    break
                log.info("remaking shell container for thread %s: it records %s, but this command's "
                         "plan asks for %s", thread_id, actual or "no masks at all", signature)
                await self.remove(thread_id)
            else:
                raise ShellContainerError(
                    f"could not start a shell container for thread {thread_id} that hides what this "
                    "command's plan asks for: the container under that name keeps recording others")
            self._ids[thread_id] = container_id
            # `actual == signature` on every path out of the loop, so what is recorded here is the plan
            # this container really was made from — never a stale or unreadable one.
            self._signatures[thread_id] = actual
            return container_id

    def _masks_still_fit(self, thread_id: str, signature: str) -> bool:
        return self._signatures.get(thread_id) == signature

    async def _ensure_network(self) -> None:
        """Fail closed unless the egress mode's network exists **and is internal**, then make sure the
        proxy is up on it. The check is not a formality: a container on a non-internal network reaches
        the host, the LAN and OpenBot's own API, which is exactly what this mode exists to prevent, so
        a network that is missing or merely "not internal" refuses the command (as an error result)
        instead of starting a container the operator believes is closed."""
        if self.config.network != "egress":
            return
        network = self.config.egress_network
        done = await _docker("network", "inspect", "--format", "{{.Internal}}", network)
        if done.rc != 0:
            raise ShellContainerError(
                f"the shell sandbox's egress network {network!r} does not exist; create it once with "
                f"`docker network create --internal {network}` (run_shell is refused until it does)")
        if done.out.strip().lower() != "true":
            # The whole policy rests on this. A network created without `--internal` is a route to
            # everything the host can reach — host.docker.internal included — so the proxy's allowlist
            # would be the only thing standing between a command and the LAN, and a command can talk
            # IP-to-IP without a proxy. Refused, and named so the operator can fix it.
            raise ShellContainerError(
                f"the shell sandbox's egress network {network!r} is not internal; the sandbox refuses "
                f"it because a container on it can reach the host and the local network. Remove it and "
                f"recreate it with `docker network create --internal {network}`")
        await self._ensure_proxy()

    def _proxy_lock(self, network: str) -> asyncio.Lock:
        # Per *network*, not per thread: the proxy is shared by every thread on it, so the first
        # command of several threads can arrive at `_ensure_proxy` at the same instant. Without a lock
        # they all `docker run` the same container name and all but one lose their first command to
        # `Conflict. The container name … is already in use`, with an orphan proxy left behind. The
        # per-thread locks cannot help: this runs before `_ensure` has one. A plain dict is safe here,
        # as in `_lock`: asyncio runs one task at a time between awaits.
        lock = self._proxy_locks.get(network)
        if lock is None:
            lock = self._proxy_locks[network] = asyncio.Lock()
        return lock

    async def _ensure_proxy(self) -> None:
        """Bring up the allowlisting proxy for this egress network if it is not already running. The
        start is serialised per network (`_proxy_lock`) so concurrent first commands cannot race on the
        container name. It is one per network, not per thread: every container on the network shares it,
        and so does a second server on the same daemon — whose own lock cannot serialise with ours, so
        what the name holds is judged by the *container's* record rather than by our bookkeeping. It is
        attached to the internal network under the fixed alias the commands' proxy variables point at,
        and to the default bridge — the only route it, and so an allowed command, has off the internal
        network. Its allowlist is the config's, so a changed allowlist is a changed container: the proxy
        is replaced rather than reused when the plan it records no longer matches (the same rule the
        per-thread containers follow), while a container another server is in the middle of starting is
        waited for rather than removed."""
        async with self._proxy_lock(self.config.egress_network):
            await self._start_proxy()

    async def _proxy_state(self, name: str) -> tuple[bool, str, str] | None:
        """What the container called `name` is, as `(running, status, recorded plan)`, or None when the
        name is free.

        The *status* is read as well as `.State.Running` because one running sample cannot tell another
        server's `create`→`start` window from a proxy that died: the daemon reports the first as
        `created`, and it holds the name and is about to serve this plan, while the second (`exited`,
        `dead`) has to be replaced. Judging on the sample alone is what used to `rm -f` the winner's
        container mid-start (#450 review, blockers A and B)."""
        done = await _docker("inspect", "-f",
                             f'{{{{.State.Running}}}}|{{{{.State.Status}}}}|'
                             f'{{{{index .Config.Labels "{PROXY_LABEL}"}}}}', name)
        if done.rc != 0:
            return None
        parts = done.out.strip().split("|")
        parts += [""] * (3 - len(parts))
        return parts[0].strip() == "true", parts[1].strip(), parts[2].strip()

    async def _wait_proxy_up(self, name: str, wanted: str) -> bool:
        """Wait for a proxy another server is bringing up to reach a running state. Bounded, and it
        gives up the moment the name changes plan or the container stops *starting* (a `created` or
        `restarting` container is on its way up; `exited` or `dead` is not, and the caller replaces it),
        so a start that never comes up does not hold the command for the whole timeout."""
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT
        while asyncio.get_running_loop().time() < deadline:
            state = await self._proxy_state(name)
            if state is None or state[2] != wanted:
                return False                    # gone, or a different plan took the name
            if state[0]:
                return True
            if state[1] not in ("created", "restarting"):
                return False
            await asyncio.sleep(READY_POLL)
        return False

    async def _adopt_after_conflict(self, name: str, wanted: str) -> bool:
        """Judge what took the proxy's name from our own just-failed `docker run`.

        The daemon can answer `inspect` with "no such object" for a name it has *just* given out — the
        loser's probe lands in the instant between the name being claimed and the winner's container
        becoming visible to `inspect` — so a single `None` right here is the one thing it must not be
        read as. The name *was* taken; that is why our `run` lost. Reading it as "nothing took the name"
        sent the loser on to report the daemon's `Conflict. The container name … is already in use` hint
        as its failure, refusing a command whose proxy another server was already bringing up — with an
        independent `inspect`, from the same process and the same instant, answering `running` (#450
        review, blocker A'). So wait, bounded, for it to show itself, and adopt it once it records this
        plan and is up. A container recording *another* plan is that server's to keep and is refused,
        both plans named; a name that never appears, or whose container is already down, is left to the
        caller's second pass."""
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT
        while asyncio.get_running_loop().time() < deadline:
            state = await self._proxy_state(name)
            if state is None:
                await asyncio.sleep(READY_POLL)
                continue
            running, status, recorded = state
            if recorded != wanted:
                raise _proxy_conflict(name, recorded, wanted)
            if running:
                log.info("adopted egress proxy %s after our own run lost the name to it", name)
                return True
            if status in ("created", "restarting") and await self._wait_proxy_up(name, wanted):
                log.info("adopted egress proxy %s while another server started it", name)
                return True
            return False                    # it is down now, so the next pass replaces it
        return False

    async def _adopt_ready_proxy(self, name: str, wanted: str, *, lost_race: bool) -> bool:
        """Deal with whatever already holds the proxy's name before the caller `docker run`s it.

        Returns True when the name holds the proxy this command needs — either one this plan already
        started, or one *another* server is bringing up right now, which is waited for rather than
        removed. Returns False when the caller should `docker run` the name: it is then free, or what
        held it has just been removed here.

        `lost_race` says this process's own `docker run` has already failed on the name, so what holds
        it belongs to another server that won the race. Its lock cannot serialise with ours, and two
        servers on one daemon can be configured differently, so a container of another plan is *not*
        ours to remove: this command fails closed and names both plans instead (the churn the review
        measured — each server removing the other's proxy — is how that used to end)."""
        state = await self._proxy_state(name)
        if state is None:
            return False
        running, status, recorded = state
        if recorded == wanted:
            if running:
                return True
            if status in ("created", "restarting"):
                # Another server's `docker run` holds the name with this plan and has not finished
                # bringing it up: wait for it. Removing it here is what used to kill the winner's
                # container mid-start, after which the winner reported its own death as a broken image
                # (`... needs python3`), while this command started a second proxy in its place.
                if await self._wait_proxy_up(name, wanted):
                    log.info("adopted egress proxy %s while another server started it", name)
                    return True
                # It never came up. Judge the name afresh: only a container of a *different* plan is
                # another server's to keep, and the `rm` below would break its owner.
                state = await self._proxy_state(name)
                if state is not None and state[2] != wanted:
                    raise _proxy_conflict(name, state[2], wanted)
        elif lost_race or status in ("created", "restarting"):
            # Another server's proxy, from either side of a race: our `run` just lost the name to it, or
            # it is still being created — in flight, so not ours to remove.
            raise _proxy_conflict(name, recorded, wanted)
        # Anything else that does not record this plan is a leftover of *our* own: a proxy the previous
        # allowlist, image or mode left behind, which is replaced so a changed setting takes effect (and
        # is what a restarted server does with the proxy it previously started). It cannot be told apart
        # from another server's running proxy by its record, and refusing would break that documented
        # replacement, so a *running* container of an unknown plan is replaced rather than refused.
        log.info("replacing egress proxy %s: it records %s, but the plan asks for %s", name,
                 recorded or "nothing", wanted)
        await _docker("rm", "-f", name)
        return False

    async def _start_proxy(self) -> None:
        name = proxy_name(self.config.egress_network)
        wanted = proxy_signature(self.config)
        # At most two passes. The second follows our `rm -f` of a dead or stale proxy, or a
        # `docker run` that lost the name to another server — so losing that race once is expected
        # rather than an error, and the second pass judges what took the name.
        for attempt in range(2):
            if await self._adopt_ready_proxy(name, wanted, lost_race=attempt > 0):
                return
            done = await _docker(
                "run", "-d", "--name", name,
                "--label", f"{PROXY_LABEL}={wanted}",
                "--network", self.config.egress_network, "--network-alias", PROXY_ALIAS,
                "--entrypoint", "python", self.config.image, "-c", proxy_source(), "--port",
                str(EGRESS_PORT), "--allow", ",".join(self.config.allow_hosts), timeout=CREATE_TIMEOUT)
            if done.rc == 0:
                break
            if not _lost_the_name(done):
                # The daemon's own refusal — an image it cannot use, a mount it denies: nothing took
                # the name, and a second `run` would fail the same way. Report this failure.
                break
            # The name was taken from us. Losing it is the expected outcome of a cross-server race,
            # and the winner is very likely bringing up *our* plan: judge the name now, adopt it if it
            # serves this plan, and refuse — both plans named — if it serves another. Judging it from
            # the name rather than from the daemon's `run` hint is what closes blocker A'.
            if await self._adopt_after_conflict(name, wanted):
                return
            # Nothing of ours is up under it: the name is free again (the winner's start died, or the
            # probe simply never saw it), or a container of *this* plan sits there already down. One
            # more pass judges it afresh — `_adopt_ready_proxy` replaces a proxy of our own that is not
            # running — and is bounded, so a name contested twice reports rather than loops.
            continue
        if done.rc != 0:
            # Two servers on one daemon can be configured differently, and the name is derived from the
            # network alone: if what holds it now serves another plan, that is the cause to report, not
            # the `docker run` hint the daemon printed underneath it.
            state = await self._proxy_state(name)
            if state is not None and state[2] != wanted:
                raise _proxy_conflict(name, state[2], wanted)
            raise ShellContainerError(
                f"could not start the shell sandbox's egress proxy ({self.config.image}): {_why(done)}")
        proxy_id = done.out.strip()
        # A route out for the proxy itself. Without it the proxy cannot reach even an allowed host, and
        # every command looks blocked for a reason that has nothing to do with the command.
        attached = await _docker("network", "connect", "bridge", proxy_id)
        if attached.rc != 0:
            await _docker("rm", "-f", proxy_id)
            raise ShellContainerError(
                f"could not give the shell sandbox's egress proxy a route out: {_why(attached)}")
        if not await self._wait_ready(proxy_id):
            logs = await _docker("logs", proxy_id)
            await _docker("rm", "-f", proxy_id)
            raise ShellContainerError(
                "the shell sandbox's egress proxy stopped right after it started "
                f"({self.config.image} needs python3): {_why(logs)}")
        log.info("started shell sandbox egress proxy %s on network %s with %d allowed hosts", name,
                 self.config.egress_network, len(self.config.allow_hosts))

    async def _egress_note(self, container_id: str, since: float) -> bytes:
        """What the proxy refused for *this* container while the command ran, as a note for the tool
        result (acceptance criterion 4). The proxy names the peer address on every refusal and the
        container's address on the egress network is known here, so the note is the blocks this thread
        hit rather than every block on the network — which matters when two threads share the network.
        Best effort by design: a command whose failure had nothing to do with the proxy is not made to
        look like one, and a daemon that cannot answer leaves the command's own error alone."""
        if self.config.network != "egress":
            return b""
        address = await _docker("inspect", "-f",
                                f'{{{{(index .NetworkSettings.Networks "{self.config.egress_network}").IPAddress}}}}',
                                container_id)
        if address.rc != 0 or not address.out.strip():
            return b""
        peer = address.out.strip()
        # Both halves of the filter are exact, not approximate (#450 review):
        # * `--since` keeps the fraction. Docker's `logs --since` accepts it, and a whole-second floor
        #   would read back up to a second of the *previous* command's refusals as this command's —
        #   including when Docker hands a freshly created container the address another one just had.
        # * the peer is matched against the proxy's `BLOCKED <addr>:<port>` field as a whole, not as a
        #   substring: `172.20.0.5` is a prefix of `172.20.0.55`, so `peer in line` shows one thread a
        #   sibling's refusals.
        done = await _docker("logs", "--since", f"{since:.6f}", proxy_name(self.config.egress_network))
        reasons = []
        for line in (done.out + done.err).splitlines():
            if not line.startswith(f"BLOCKED {peer}:"):
                continue
            # `BLOCKED <client addr:port> <reason>`: the reason starts after the peer field, so a line
            # for this container is shown without the address the manager already knows.
            reason = line.split(" ", 2)[2] if len(line.split(" ", 2)) > 2 else line
            # Deduped by *reason*: eight refused requests to one host are one line for the model, not
            # eight identical ones.
            if reason not in reasons:
                reasons.append(reason)
        if not reasons:
            return b""
        note = ("the shell sandbox's egress proxy blocked:\n"
                + "\n".join(f"  {reason}" for reason in reasons)
                + f"\n(only {', '.join(sorted(self.config.allow_hosts))} may be reached; see "
                  "OPENBOT_SHELL_DOCKER_ALLOW_HOSTS)")
        return note.encode()

    @staticmethod
    async def _masks_of(container_id: str) -> str | None:
        """The mask signature the container itself carries, or None when it cannot be read (an older
        container, one from before this label existed, or a name that is not a container)."""
        done = await _docker("inspect", "-f",
                             f'{{{{index .Config.Labels "{MASK_LABEL}"}}}}', container_id)
        if done.rc != 0:
            return None
        return done.out.strip() or None

    async def _create(self, thread_id: str, workspace_root: Path, masks: ContainerMasks,
                      signature: str) -> tuple[str, str | None]:
        # Built from the masks resolved by the caller, so the mounts and the signature label this
        # container carries always describe the same plan (a second `container_masks` call could see a
        # key file appear in between). Returns the container id and the signature it *actually* carries:
        # a container adopted by name was made by an earlier process and may be older than the plan.
        root = Path(workspace_root).resolve()
        plan = _plan(self.config, thread_id, root, masks)
        done = await _docker(*plan.argv, timeout=CREATE_TIMEOUT)
        if done.rc != 0:
            # The name may be taken by a container an earlier process (or a crash) left behind.
            adopted, removed = await self._adopt_named(plan.name, thread_id)
            if adopted:
                log.info("adopted existing shell container %s for thread %s", plan.name, thread_id)
                return adopted, await self._masks_of(adopted)
            if removed:
                # Not ours and now gone: one retry, which cannot loop because the name is free.
                done = await _docker(*plan.argv, timeout=CREATE_TIMEOUT)
            if done.rc != 0:
                raise ShellContainerError(
                    f"could not start a shell container for this thread: {_why(done)}")
        container_id = done.out.strip()
        if not await self._wait_ready(container_id):
            logs = await _docker("logs", container_id)
            await _docker("rm", "-f", container_id)
            raise ShellContainerError(
                f"the shell container stopped right after it started ({self.config.image}): {_why(logs)}")
        log.info("started shell container %s (%s) for thread %s", plan.name, self.config.image, thread_id)
        return container_id, signature

    async def _adopt_named(self, name: str, thread_id: str) -> tuple[str | None, bool]:
        """Handle a container already called `name`. Take it over only if it is ours (its thread
        label matches) and still running; a stranger is removed — the caller then retries once — and
        returns `(None, removed)` either way, so the caller can report the original failure."""
        done = await _docker("inspect", "-f", f'{{{{.State.Running}}}}|{{{{index .Config.Labels "{THREAD_LABEL}"}}}}', name)
        if done.rc == 0:
            running, _, label = done.out.strip().partition("|")
            if running == "true" and label == thread_id:
                return name, False
        if done.rc == 0:
            await _docker("rm", "-f", name)
            return None, True
        return None, False

    async def _wait_ready(self, container_id: str) -> bool:
        """`docker run -d` returns before the entrypoint has had a chance to fail. Requiring two
        running samples in a row catches an image whose readiness check exits at once."""
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT
        running = 0
        while asyncio.get_running_loop().time() < deadline:
            if await self._is_running(container_id):
                running += 1
                if running >= 2:
                    return True
            else:
                return False
            await asyncio.sleep(READY_POLL)
        return False

    async def run(self, *, thread_id: str, workspace_root: Path, command: str,
                  timeout: int, cwd: Path | None = None) -> ShellResult:
        """Run one command in the thread's container. Raises ShellContainerError when it cannot be
        run there at all; a command that itself fails, times out or is cancelled comes back as a
        ShellResult (a cancel re-raises, after the tree inside is stopped)."""
        container_id = await self._ensure(thread_id, workspace_root)
        workdir = WORKSPACE
        if cwd is not None:
            relative = cwd.resolve().relative_to(Path(workspace_root).resolve())
            if relative.parts:
                workdir = f"{WORKSPACE}/{relative.as_posix()}"
        pgid_file = f"{EXEC_PGID_DIR}/openbot-exec-{uuid.uuid4().hex}.pgid"
        # Stamped before the command runs, so the proxy's refusals read back afterwards are the ones
        # this command caused (the proxy is shared; the timestamp is what makes the note thread-local).
        started = time.time()
        argv = ["exec", "--user", f"{self.config.uid}:{self.config.gid}", *_env_args(),
                "--workdir", workdir, container_id,
                "setsid", "--wait", "bash", "-c", EXEC_WRAPPER, "openbot", pgid_file, command]
        try:
            proc = await _spawn(*argv)
        except (FileNotFoundError, OSError) as e:
            raise ShellContainerError(f"docker is not available ({e.__class__.__name__}: {e})") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            await self._kill(container_id, thread_id, pgid_file)
            return ShellResult(exit_code=-1, stdout=b"", stderr=b"", timed_out=True)
        except asyncio.CancelledError:
            # Killing the docker client is not enough: the command keeps running inside. Stop the
            # group, then let the cancellation propagate as the host path does.
            await self._kill(container_id, thread_id, pgid_file)
            raise
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
        return ShellResult(exit_code=proc.returncode or 0, stdout=out, stderr=err,
                           blocked=await self._egress_note(container_id, started))

    async def _kill(self, container_id: str, thread_id: str, pgid_file: str) -> None:
        """Stop the command tree inside the container. The wrapper's pid is its process group, so one
        kill reaps the command and everything it started. If the id cannot be read or the kill does
        not take, the container itself goes (`rm -f`), which the next command recreates."""
        pgid = (await _docker("exec", container_id, "cat", pgid_file)).out.strip()
        killed = False
        if pgid.isdigit() and int(pgid) > 1:      # never signal the container's PID 1 group
            done = await _docker("exec", container_id, "sh", "-c", f"kill -s KILL -- -{pgid}")
            killed = done.rc == 0
        if killed and await self._group_gone(container_id, pgid):
            return
        log.warning("shell command for thread %s could not be stopped in place; removing its container",
                    thread_id)
        await self.remove(thread_id)

    @staticmethod
    async def _group_gone(container_id: str, pgid: str) -> bool:
        done = await _docker("exec", container_id, "sh", "-c", f"kill -s 0 -- -{pgid}")
        return done.rc != 0


async def reclaim(services) -> None:
    """Startup hook: adopt this process's containers for threads that still exist and remove the
    rest, so a restart cannot leave two containers for one thread (design section 2). Runs before
    the actors start, so no command is in flight.

    Each adopted container is recorded together with the masks it was created with (the `MASK_LABEL`
    label it carries) and is removed if that label cannot be read: a server that restarted has no
    in-process record, and what the *filesystem* holds may have changed while it was down — a key file
    written since the container was made is exactly the case this guards. A container whose label is
    missing (from before the label existed) is likewise removed rather than adopted, since nothing
    can show it still hides what the current plan asks for."""
    manager = getattr(services, "shell_containers", None)
    if manager is None:
        return
    try:
        listing = await _docker("ps", "-a", "--filter", f"label={CONTAINER_LABEL}=1",
                                "--format", f'{{{{.ID}}}}|{{{{.Label "{THREAD_LABEL}"}}}}')
    except ShellContainerError as e:
        log.warning("shell containers are on but docker is not reachable: %s", e)
        return
    from sqlalchemy import select

    from openbot.db.models import Thread

    async with services.session_factory() as session:
        live = set((await session.execute(select(Thread.id).where(Thread.deleted_at.is_(None)))).scalars())
    for line in listing.out.splitlines():
        container_id, _, thread_id = line.strip().partition("|")
        if not container_id:
            continue
        if thread_id in live and await manager._is_running(container_id):
            signature = await manager._masks_of(container_id)
            if signature is None:
                log.info("replacing shell container %s for thread %s: it records no masks, so it "
                         "cannot be shown to hide what the plan asks for", container_id, thread_id)
                await _docker("rm", "-f", container_id)
                continue
            manager.adopt(thread_id, container_id, signature)
        else:
            await _docker("rm", "-f", container_id)
    # A proxy left by an earlier process is judged the same way as a container: reused only if what it
    # records matches the current plan, replaced otherwise (a changed allowlist, or a stale one). This
    # is what keeps a restarted server's proxy honest without an unconditional rebuild.
    try:
        await manager._ensure_network()
    except ShellContainerError as e:
        log.warning("shell sandbox egress is configured but unusable: %s", e)


async def remove_thread(services, thread_id: str) -> None:
    """Drop a deleted thread's container (design section 2). A no-op unless the mode is on."""
    manager = getattr(services, "shell_containers", None)
    if manager is None:
        return
    try:
        await manager.remove(thread_id)
    except ShellContainerError as e:
        log.warning("could not remove the shell container for thread %s: %s", thread_id, e)
