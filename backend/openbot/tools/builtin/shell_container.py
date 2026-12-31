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
* ``--network none`` — no route out of the container;
* no part of the server's environment. The container's environment is the image's own plus the
  allowlist in `_env_args`; the client's environment is never forwarded, and the backend's
  ``/proc/<pid>/environ`` is in another pid namespace;
* the uid/gid from `ShellDockerConfig` (the operator's by default), so files it writes into the
  shared workspace keep the operator's ownership on Linux.

What it must not reach (design section 3): the database, `secret.key` and the server's home. The
home is simply absent — only the workspace is mounted — and the files that *can* sit inside the
workspace (with `OPENBOT_ROOT_DIRECTORY` the state directory is `<root>/.openbot`, and
`WORKSPACE_ROOT` may be the repository itself) are masked: the state directory by a tmpfs, and the
database, `secret.key` and the MCP token key by mounting `/dev/null` over them. See `plan_container`
and `hidden_files`.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from openbot.config import ShellDockerConfig

log = logging.getLogger(__name__)

CONTAINER_LABEL = "openbot.shell"     # every container this module creates carries these two labels
THREAD_LABEL = "openbot.thread"       # ...so a restart can tell its own containers from a stranger's
IMAGE_LABEL = "openbot.image"
NAME_PREFIX = "openbot-shell-"
WORKSPACE = "/workspace"
# The state directory (database, secret.key, tool output) as seen from inside the container. Mounted
# as a tmpfs so the real one — the same path in a workspace that is also a root directory — is not
# reachable. Tools are not allowed to touch it anyway (workspace.STATE_DIR).
STATE_DIR_IN_CONTAINER = f"{WORKSPACE}/.openbot"
HOME_IN_CONTAINER = "/tmp"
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


def container_name(thread_id: str) -> str:
    return f"{NAME_PREFIX}{thread_id}"


def hidden_files(config: ShellDockerConfig, workspace_root: Path) -> list[Path]:
    """The files to mask that are actually inside the mount: a path outside the workspace is not
    reachable from the container in the first place, so there is nothing to do for it."""
    root = Path(workspace_root).resolve()
    hidden: list[Path] = []
    for raw in config.hidden_files:
        try:
            path = Path(raw).resolve()
        except OSError:
            continue
        if path.is_file() and (path == root or root in path.parents):
            hidden.append(path)
    return hidden


@dataclass(frozen=True)
class ContainerPlan:
    name: str
    argv: list[str]          # `docker` arguments that create the container
    hidden: list[Path]       # host files the plan masks


def plan_container(config: ShellDockerConfig, thread_id: str, workspace_root: Path) -> ContainerPlan:
    """The `docker run` for one thread's container. Pure, so the unit tests can check the mounts and
    the environment without a daemon (which is the point of keeping it out of the class below)."""
    root = Path(workspace_root).resolve()
    hidden = hidden_files(config, root)
    name = container_name(thread_id)
    argv = ["run", "-d", "--name", name,
            "--init",                       # a PID 1 that reaps what killed commands leave behind
            "--network", "none",
            "--label", f"{CONTAINER_LABEL}=1", "--label", f"{THREAD_LABEL}={thread_id}",
            "--label", f"{IMAGE_LABEL}={config.image}",
            "-v", f"{root}:{WORKSPACE}", "-w", WORKSPACE,
            "--tmpfs", STATE_DIR_IN_CONTAINER,
            *_env_args()]
    for path in hidden:
        # A bind mount over the file: reading it returns EOF, writing is a no-op, and the real file
        # on the host is untouched.
        argv += ["-v", f"/dev/null:{WORKSPACE}/{path.relative_to(root).as_posix()}"]
    argv += ["--entrypoint", "sh", config.image, "-c", READINESS]
    return ContainerPlan(name=name, argv=argv, hidden=hidden)


def _why(done: _Done) -> str:
    """Docker's own message, so "Mounts denied", "No such image" and friends reach the model."""
    text = (done.err or done.out or "").strip()
    return text.splitlines()[-1] if text else f"docker exited {done.rc}"


class ShellContainerManager:
    """One container per thread, created lazily on a thread's first command and reused after that.

    Lives on `Services` for the process's lifetime. Holds no state a restart needs: a container
    that outlives the process is either adopted at startup (`reclaim`) or removed as an orphan.
    """

    def __init__(self, config: ShellDockerConfig) -> None:
        self.config = config
        self._ids: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, thread_id: str) -> asyncio.Lock:
        # A plain dict is safe here: asyncio runs one task at a time between awaits.
        lock = self._locks.get(thread_id)
        if lock is None:
            lock = self._locks[thread_id] = asyncio.Lock()
        return lock

    def adopt(self, thread_id: str, container_id: str) -> None:
        self._ids[thread_id] = container_id

    async def remove(self, thread_id: str) -> None:
        """Drop the thread's container: `rm -f` because stopping the client does not stop the work
        inside. The next command for the thread starts a fresh one."""
        self._ids.pop(thread_id, None)
        done = await _docker("rm", "-f", container_name(thread_id))
        if done.rc != 0 and "No such container" not in done.err:
            log.warning("could not remove shell container for thread %s: %s", thread_id, _why(done))

    async def _is_running(self, container_id: str) -> bool:
        done = await _docker("inspect", "-f", "{{.State.Running}}", container_id)
        return done.rc == 0 and done.out.strip() == "true"

    async def _ensure(self, thread_id: str, workspace_root: Path) -> str:
        cached = self._ids.get(thread_id)
        if cached and await self._is_running(cached):
            return cached
        async with self._lock(thread_id):
            # Re-check under the lock: another run of the same thread may have created it meanwhile.
            cached = self._ids.get(thread_id)
            if cached and await self._is_running(cached):
                return cached
            container_id = await self._create(thread_id, workspace_root)
            self._ids[thread_id] = container_id
            return container_id

    async def _create(self, thread_id: str, workspace_root: Path) -> str:
        plan = plan_container(self.config, thread_id, workspace_root)
        done = await _docker(*plan.argv, timeout=CREATE_TIMEOUT)
        if done.rc != 0:
            # The name may be taken by a container an earlier process (or a crash) left behind.
            adopted, removed = await self._adopt_named(plan.name, thread_id)
            if adopted:
                log.info("adopted existing shell container %s for thread %s", plan.name, thread_id)
                return adopted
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
        return container_id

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
        return ShellResult(exit_code=proc.returncode or 0, stdout=out, stderr=err)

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
    the actors start, so no command is in flight."""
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
            manager.adopt(thread_id, container_id)
        else:
            await _docker("rm", "-f", container_id)


async def remove_thread(services, thread_id: str) -> None:
    """Drop a deleted thread's container (design section 2). A no-op unless the mode is on."""
    manager = getattr(services, "shell_containers", None)
    if manager is None:
        return
    try:
        await manager.remove(thread_id)
    except ShellContainerError as e:
        log.warning("could not remove the shell container for thread %s: %s", thread_id, e)
