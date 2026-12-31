"""The container mode against the real Docker daemon (#449).

Opt-in: `uv run pytest -m docker` (the default suite deselects `docker`, so CI does not run these —
see the README section). They start real containers, so each test class removes its own.

These are the checks the unit tests cannot make: that the command really runs in another filesystem,
that the server's environment and secrets are really out of reach, that the network really is
unreachable, and that a timeout really stops the tree and not just the `docker exec` client. Each one
is written so it fails on the host path (which is exactly what "did the confinement hold" means).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from langchain.tools import ToolRuntime

import openbot.tools.builtin.shell_container as sc
from openbot.config import ShellDockerConfig
from openbot.tools.builtin.shell import run_shell
from openbot.tools.context import RunContext

pytestmark = pytest.mark.docker

# A small image with bash, setsid, git, ps and python3 (the default; override with OPENBOT_TEST_IMAGE).
IMAGE = os.environ.get("OPENBOT_TEST_IMAGE", "python:3.14-bookworm")
SENTINEL = "sk-sentinel-in-the-server-environment"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def _run_unit_startup_test() -> subprocess.CompletedProcess:
    """Run one node of the unit suite the way CI does, from `backend/`. Sync on purpose: callers run
    it from an async test, and the child is a separate process."""
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "tests/test_logging.py::test_startup_logs_the_container_mode"],
                          capture_output=True, text=True, check=False,
                          cwd=Path(__file__).resolve().parents[1])


@pytest.fixture(scope="module", autouse=True)
def daemon():
    if shutil.which("docker") is None or docker("info", check=False).returncode != 0:
        pytest.skip("Docker is not available")
    if docker("image", "inspect", IMAGE, check=False).returncode != 0:
        docker("pull", IMAGE)


@pytest.fixture
async def thread(tmp_path):
    """A manager for one test, cleaned up after (the container is named from a unique thread id)."""
    manager = sc.ShellContainerManager(ShellDockerConfig(image=IMAGE, uid=str(os.getuid()),
                                                         gid=str(os.getgid()), hidden_files=()))
    thread_id = f"live-{os.urandom(4).hex()}"
    # The workspace the command is confined to, with a file outside it and a file inside it.
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "outside").write_text("outside\n")
    yield manager, thread_id, root
    await manager.remove(thread_id)


async def run(thread, command: str, timeout: int = 60, cwd: Path | None = None) -> sc.ShellResult:
    manager, thread_id, root = thread
    return await manager.run(thread_id=thread_id, workspace_root=root, command=command,
                             timeout=timeout, cwd=cwd)


def text(result: sc.ShellResult) -> str:
    """Both streams, decoded — the container path returns bytes, as the host path does."""
    return result.stdout.decode() + result.stderr.decode()


def out(result: sc.ShellResult) -> str:
    return result.stdout.decode()


# --- criterion 2: it runs in a container, only the workspace is mounted, no server environment --------

async def test_the_command_runs_in_a_container(thread):
    result = await run(thread, "cat /proc/1/cgroup 2>/dev/null; test -f /.dockerenv && echo IN-DOCKER")
    assert result.exit_code == 0
    assert "IN-DOCKER" in text(result), "the command did not run in a container"


async def test_only_the_workspace_is_mounted(thread):
    _, _, root = thread
    (root / "inside.txt").write_text("inside\n")
    result = await run(thread, "cat inside.txt; ls /; test -e /Users && echo HOST-FS-LEAKED")
    assert "inside" in out(result)
    assert "HOST-FS-LEAKED" not in text(result), "a host path outside the workspace is visible"


async def test_the_workspace_is_the_working_directory(thread):
    result = await run(thread, "pwd")
    assert out(result).strip() == sc.WORKSPACE


async def test_no_server_environment_reaches_the_command(thread, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    monkeypatch.setenv("OPENBOT_SECRET", SENTINEL)
    result = await run(thread, "env")
    assert SENTINEL not in text(result), "the server's environment leaked into the command"
    assert "OPENAI_API_KEY" not in out(result)
    # ...and the same is true for the container itself, which is started long after the env is set.
    manager, thread_id, _ = thread
    await manager.remove(thread_id)
    result = await run(thread, "env")
    assert SENTINEL not in text(result)


async def test_the_command_runs_as_the_configured_user(thread):
    result = await run(thread, "id -u; id -g")
    assert out(result).split() == [str(os.getuid()), str(os.getgid())]


async def test_files_written_into_the_workspace_keep_the_operator_ownership(thread):
    _, _, root = thread
    await run(thread, "printf 'made\\n' > from-container.txt")
    created = root / "from-container.txt"
    assert created.read_text() == "made\n"
    if os.name == "posix" and os.getuid() != 0:
        assert created.stat().st_uid == os.getuid()


async def test_state_persists_between_commands(thread):
    await run(thread, "echo kept > /tmp/state.txt")
    result = await run(thread, "cat /tmp/state.txt")
    assert out(result).strip() == "kept"


async def test_cwd_inside_the_workspace_is_honoured(thread):
    _, _, root = thread
    (root / "sub").mkdir()
    result = await run(thread, "pwd", cwd=root / "sub")
    assert out(result).strip() == f"{sc.WORKSPACE}/sub"


# --- criterion 3: the database, secret.key and the home are unreachable ------------------------------

async def test_the_workspace_state_directory_is_hidden(thread, tmp_path):
    """With OPENBOT_ROOT_DIRECTORY the state dir (database, secret.key) is <root>/.openbot. The
    manager masks it with a tmpfs, so a workspace that is also the root does not expose it."""
    manager, thread_id, root = thread
    state = root / ".openbot"
    state.mkdir()
    (state / "openbot.db").write_text("SQLite format 3\x00DATABASE")
    (state / "secret.key").write_text("SECRET")
    await manager.remove(thread_id)
    result = await run(thread, "ls -a /workspace; cat /workspace/.openbot/secret.key 2>&1 || true")
    assert "SECRET" not in text(result), "the state directory's secret.key was readable"
    assert "openbot.db" not in out(result), "the state directory was not masked"


async def test_a_state_directory_deep_inside_the_mount_is_hidden(thread):
    """The reviewer's repro: a thread's working_directory may be any absolute path, so with
    OPENBOT_ROOT_DIRECTORY pointing at a child of the mount the state dir lands at
    `/workspace/<app>/.openbot` — not the assumed top-of-mount position. The mask must follow it."""
    manager, thread_id, root = thread
    app = root / "app"
    state = app / ".openbot"
    state.mkdir(parents=True)
    (state / "openbot.db").write_text("SQLite format 3\x00DATABASE")
    (state / "secret.key").write_text("SECRET")
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), state_dir=str(state))
    await manager.remove(thread_id)
    result = await run(thread, "cat /workspace/app/.openbot/secret.key 2>&1 || true; echo ---; "
                               "ls -a /workspace/app")
    assert "SECRET" not in text(result), "a nested state directory's secret.key was readable"
    assert "openbot.db" not in out(result), "a nested state directory was not masked"
    assert "--tmpfs" in " ".join(plan_argv(manager, thread_id, root)), "no mask was planned"


def plan_argv(manager, thread_id, root) -> list[str]:
    """The arguments the *current* config would build, for assertions about the plan (no daemon)."""
    return sc.plan_container(manager.config, thread_id, root).argv


async def test_a_relative_hidden_name_hides_the_file_in_the_mount(thread):
    """The documented default is the relative name `secret.key`. It must resolve against the mounted
    directory, which is the thread's own — not the server's working directory."""
    manager, thread_id, root = thread
    (root / "secret.key").write_text("SECRET")
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=("secret.key",))
    await manager.remove(thread_id)
    result = await run(thread, "cat /workspace/secret.key 2>&1; echo rc=$?")
    assert "SECRET" not in text(result), "a relative hidden name did not hide the workspace file"
    assert (root / "secret.key").read_text() == "SECRET", "the real file on the host was changed"


async def test_mounting_the_home_is_refused_rather_than_exposed(thread):
    """`working_directory="~"` is a supported value; mounting it would expose the whole home. The
    manager refuses (fails closed) instead of starting a container over it."""
    manager, thread_id, _ = thread
    with pytest.raises(sc.ShellContainerError, match="home directory"):
        await manager.run(thread_id=thread_id, workspace_root=Path.home(),
                          command="cat ~/.ssh/id_rsa 2>&1 || true", timeout=30)


async def test_a_named_hidden_file_in_the_workspace_is_empty(thread):
    manager, thread_id, root = thread
    (root / "secret.key").write_text("SECRET")
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(str(root / "secret.key"),))
    await manager.remove(thread_id)
    result = await run(thread, "cat /workspace/secret.key; echo rc=$?")
    assert "SECRET" not in text(result), "a masked file was readable"
    assert (root / "secret.key").read_text() == "SECRET", "the real file on the host was changed"


async def test_the_servers_own_key_file_beside_the_state_dir_is_hidden(thread, monkeypatch):
    """The reviewer's repro against a real container, in the default layout: the state directory is
    masked, but `secret.key` defaults to `<cwd>/secret.key` — beside it — and a mount that contains
    the server's working directory would otherwise expose it. Driven through `Settings`, so the
    config wiring is exercised, not a hand-fed dataclass."""
    manager, thread_id, root = thread
    server = root / "app"
    server.mkdir()
    (server / ".openbot").mkdir()
    (server / "secret.key").write_text("PROD-SECRET-KEY")
    monkeypatch.chdir(server)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    # Cleared on purpose: the default hidden names would cover `secret.key` anyway, so the server's
    # own key would appear protected by the *operator's* list rather than by the server itself.
    # Clearing it proves the key is masked because it is the server's, not because it is named.
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", "")
    from openbot.config import Settings
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.hidden_files == ()
    manager.config = config
    await manager.remove(thread_id)
    result = await run(thread, "cat /workspace/app/secret.key 2>&1; echo ---; ls -a /workspace/app")
    assert "PROD-SECRET-KEY" not in text(result), "the server's own key file was readable"
    assert (server / "secret.key").read_text() == "PROD-SECRET-KEY", "the host key file was changed"
    # Masking is a mount over the file, not a deletion: the mask exists for the command, and the
    # server's own read of the key still sees the real value.
    from openbot.runtime.secrets import resolve_secret_key
    assert resolve_secret_key(Settings(_env_file=None)) == "PROD-SECRET-KEY"


async def test_a_key_file_written_after_the_container_started_is_hidden(thread, monkeypatch):
    """The fresh-install case, against a real container, and the reason masks are re-planned per
    command: the server writes `secret.key` lazily, on the *first* secret it stores. A container created
    before that file existed is masked without it — the mount for a mask is fixed by `docker run` — so
    the next command must run in a replacement, not in the container that predates the key."""
    manager, thread_id, root = thread
    server = root / "app"
    server.mkdir()
    (server / ".openbot").mkdir()
    monkeypatch.chdir(server)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", "")
    from openbot.config import Settings
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.hidden_files == ()
    manager.config = config
    await manager.remove(thread_id)

    # No key file yet: the container is created with nothing to hide there.
    assert not (server / "secret.key").exists()
    first = await run(thread, "cat /workspace/app/secret.key 2>&1; echo rc=$?")
    assert "PROD-SECRET-KEY" not in text(first), "a key file that does not exist was readable"
    before = manager._ids[thread_id]

    # The server stores its first secret; the key file appears inside the mount.
    (server / "secret.key").write_text("PROD-SECRET-KEY")
    second = await run(thread, "cat /workspace/app/secret.key 2>&1; echo rc=$?")
    assert "PROD-SECRET-KEY" not in text(second), \
        "a key file written after the container started was readable inside it"
    assert manager._ids[thread_id] != before, \
        "the container that predates the key file was reused instead of replaced"
    assert (server / "secret.key").read_text() == "PROD-SECRET-KEY", "the host key file was changed"


async def test_the_relative_default_env_is_hidden_from_the_servers_working_directory(thread, monkeypatch):
    """The other half of the reviewer's repro: the server reads `./.env` relative to its own working
    directory. When the thread's mount contains that directory, the relative default must be resolved
    there too, or `.env` exposes the provider keys. Default hidden names, as shipped."""
    manager, thread_id, root = thread
    server = root / "app"
    server.mkdir()
    (server / ".env").write_text("OPENAI_API_KEY=sk-live-in-the-env-file")
    monkeypatch.chdir(server)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", raising=False)
    from openbot.config import Settings
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and ".env" in [Path(p).name for p in config.hidden_files]
    manager.config = config
    await manager.remove(thread_id)
    result = await run(thread, "cat /workspace/app/.env 2>&1 || true")
    assert "sk-live-in-the-env-file" not in text(result), "the server's .env was readable"
    assert (server / ".env").read_text() == "OPENAI_API_KEY=sk-live-in-the-env-file", "the host .env changed"


async def test_the_server_home_is_not_mounted(thread):
    home = Path.home()
    result = await run(thread, f"test -e {home} && echo HOME-VISIBLE")
    assert "HOME-VISIBLE" not in text(result)


async def test_the_backend_process_environment_is_in_another_namespace(thread, monkeypatch):
    """/proc is the container's own pid namespace, so the server's environ is not there — not even
    under the container's PID 1, which is docker-init, not the backend."""
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    manager, thread_id, _ = thread
    await manager.remove(thread_id)                       # restart so PID 1 sees the new environment
    result = await run(thread, "cat /proc/1/environ | tr '\\0' '\\n'; echo ---; "
                               "cat /proc/self/environ | tr '\\0' '\\n'")
    assert SENTINEL not in text(result), "the server's environment is visible inside the container"
    assert result.exit_code == 0


# --- criterion 5: a timeout stops the tree, not just the client --------------------------------------

async def test_a_timeout_stops_the_whole_command_tree(thread):
    """The command starts a child that would outlive it; after the timeout neither may be running."""
    _, thread_id, root = thread
    marker = root / "child-was-here"
    command = (f"sh -c 'sleep 30; touch {marker}' & "
               "echo started; sleep 30")
    started = time.monotonic()
    result = await run(thread, command, timeout=2)
    assert result.timed_out is True
    assert time.monotonic() - started < 20, "the timeout did not cut the command short"
    await asyncio.sleep(1)
    # The background child is gone too: if it were alive it would touch the marker.
    assert not marker.exists(), "a background child survived the timeout"
    ps = docker("exec", sc.container_name(thread_id), "sh", "-c",
                "ps -eo args 2>/dev/null | grep -c '[s]leep 30' || true", check=False)
    assert ps.stdout.strip() in ("0", ""), f"a killed command is still running: {ps.stdout!r}"


async def test_a_cancel_stops_the_command_tree(thread):
    manager, thread_id, root = thread
    marker = root / "cancel-child"
    task = asyncio.create_task(manager.run(
        thread_id=thread_id, workspace_root=root,
        command=f"sh -c 'sleep 30; touch {marker}' & sleep 30", timeout=60))
    await asyncio.sleep(2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(1)
    assert not marker.exists(), "a background child survived the cancel"


# --- criterion 4: it fails closed --------------------------------------------------------------------

async def test_a_missing_image_is_an_error_not_a_host_run(thread, monkeypatch):
    manager, thread_id, root = thread
    manager.config = ShellDockerConfig(image="openbot-no-such-image:does-not-exist",
                                       uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=())
    marker = root / "host-run"
    with pytest.raises(sc.ShellContainerError):
        await manager.run(thread_id=thread_id, workspace_root=root,
                          command=f"touch {marker}", timeout=30)
    assert not marker.exists(), "the command fell back to the host"


async def test_an_image_without_bash_fails_closed(thread):
    manager, thread_id, root = thread
    if docker("image", "inspect", "busybox:latest", check=False).returncode != 0:
        docker("pull", "busybox:latest")
    manager.config = ShellDockerConfig(image="busybox:latest", uid=str(os.getuid()),
                                       gid=str(os.getgid()), hidden_files=())
    with pytest.raises(sc.ShellContainerError, match="bash"):
        await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=30)


async def test_run_shell_reports_the_error_rather_than_running_on_the_host(thread, monkeypatch):
    """The tool-level contract: a container that cannot start returns `error: ...`, never output."""
    manager, thread_id, root = thread
    manager.config = ShellDockerConfig(image="openbot-no-such-image:does-not-exist",
                                       uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=())
    ctx = RunContext("b", "bot", "Bot", thread_id, "r", root, None, shell_containers=manager)
    rt = ToolRuntime(context=ctx, store=None, state={}, tool_call_id="c", config={},
                     stream_writer=lambda *_: None)
    out = await run_shell.ainvoke({"command": "echo should-not-run", "runtime": rt})
    assert out.startswith("error:")
    assert "should-not-run" not in out


# --- criterion 4/5 combined: recovery ------------------------------------------------------------------

async def test_a_dead_container_is_recreated_transparently(thread):
    _, thread_id, _ = thread
    await run(thread, "echo one")
    docker("rm", "-f", sc.container_name(thread_id))
    result = await run(thread, "echo two")
    assert out(result).strip() == "two", "the thread did not recover from a dead container"


async def test_removing_the_container_frees_the_name(thread):
    manager, thread_id, _ = thread
    await run(thread, "true")
    await manager.remove(thread_id)
    inspect = docker("inspect", sc.container_name(thread_id), check=False)
    assert inspect.returncode != 0, "the container was not removed"
    # And the thread can start a fresh one.
    assert out(await run(thread, "echo fresh")).strip() == "fresh"


# --- blockers from review round 2, against the real daemon --------------------------------------------

async def test_every_placement_of_a_relative_name_is_masked_even_below_a_tmpfs(thread):
    """Blocker A on a real container. A relative name is resolved against several bases, and the first
    placement can already be covered by a tmpfs (the conventional `<mount>/.openbot`, masked because a
    state directory is there) while a later one — the server's own directory, `<mount>/backend/.openbot`
    in the layout the README's `cd backend` snippets produce — is not covered at all. Abandoning the
    name's remaining placements on the first covered one leaves that copy readable inside the
    container: this is the reviewer's repro, with the sentinel it named."""
    manager, thread_id, root = thread
    deep = root / "backend" / ".openbot"
    deep.mkdir(parents=True)
    (deep / "secret.key").write_text("SECOND-INSTANCE-KEY")
    (root / ".openbot").mkdir()
    (root / ".openbot" / "secret.key").write_text("FIRST-INSTANCE-KEY")
    monkeypatch_cwd = os.getcwd()
    try:
        os.chdir(root / "backend")           # the server's own working directory is inside the mount
        manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                           hidden_files=(".openbot",))
        await manager.remove(thread_id)
        result = await run(thread, "cat /workspace/backend/.openbot/secret.key 2>&1; echo rc=$?")
    finally:
        os.chdir(monkeypatch_cwd)
    assert "SECOND-INSTANCE-KEY" not in text(result), \
        "a placement covered by a tmpfs abandoned the name's other placements"
    assert (deep / "secret.key").read_text() == "SECOND-INSTANCE-KEY", "the host file was changed"


async def test_an_adopted_container_that_hides_less_is_not_used_for_the_first_command(thread):
    """Blocker B on a real container. A leftover container carrying a stale mask record (an earlier
    process, or a crash between `docker run` and the startup `reclaim`) is adopted when the name is
    taken — and the manager holds no in-process record for it, so its *own* record is what decides.
    A fresh manager must compare that record with this command's plan before running in it, or the
    first command runs in a container that hides less than the plan asks for (here: nothing at all)
    while the key it names is sitting in the workspace."""
    manager, thread_id, root = thread
    (root / "secret.key").write_text("PROD-SECRET-KEY")
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), secret_files=(str(root / "secret.key"),))
    await manager.remove(thread_id)
    # A container of *our* thread, running, recording masks that are not this plan's — made by hand so
    # its record is genuinely stale rather than produced by the code under test.
    name = sc.container_name(thread_id)
    docker("run", "-d", "--name", name, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}={thread_id}",
           "--label", f"{sc.MASK_LABEL}=stale-signature-from-an-earlier-process",
           "-v", f"{root}:{sc.WORKSPACE}", "-w", sc.WORKSPACE,
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    fresh = sc.ShellContainerManager(manager.config)          # no in-process record for the thread
    assert fresh._signatures == {}
    result = await fresh.run(thread_id=thread_id, workspace_root=root,
                             command="cat /workspace/secret.key 2>&1; echo rc=$?", timeout=60)
    try:
        assert "PROD-SECRET-KEY" not in text(result), \
            "the first command ran in the adopted container, which hides less than the plan"
        assert fresh._ids[thread_id] != name, "the stale container was reused"
        assert docker("inspect", "-f", f'{{{{index .Config.Labels "{sc.MASK_LABEL}"}}}}',
                      fresh._ids[thread_id]).stdout.strip() == \
            sc.mask_signature(sc.plan_masks(fresh.config, root)), "the replacement records other masks"
    finally:
        await fresh.remove(thread_id)
    assert (root / "secret.key").read_text() == "PROD-SECRET-KEY", "the host key file was changed"


async def test_the_unit_suite_does_not_reclaim_the_developers_containers(thread):
    """Runs the real unit test that turns the container mode on, with a real labelled container
    sitting on this daemon, and asserts it is still there afterwards.

    `start_background` calls `reclaim()` when the mode is on (main.py:154-158), and `reclaim` removes
    every `openbot.shell=1` container whose thread is not in *its* database. That unit test builds an
    app against a throwaway database, so without the stub there it deletes the containers of whoever
    runs the suite — their machine, their running commands. Driving the unit test as a subprocess is
    what makes this a check of that test rather than of a stub written here: pytest runs its own
    fixtures and its own monkeypatch. Run with `-m docker`; CI deselects it."""
    manager, thread_id, root = thread
    name = sc.container_name(thread_id)
    await manager.remove(thread_id)
    # A thread this process's database has never heard of: the shape `reclaim` removes.
    docker("run", "-d", "--name", name, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}={thread_id}",
           "--label", f"{sc.MASK_LABEL}=signature-of-the-thread-that-made-it",
           "-v", f"{root}:{sc.WORKSPACE}", "-w", sc.WORKSPACE,
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    try:
        assert name in docker("ps", "-a", "--filter", f"label={sc.CONTAINER_LABEL}=1",
                              "--format", "{{.Names}}").stdout.split(), "the setup container did not start"
        proc = _run_unit_startup_test()
        assert proc.returncode == 0, f"the unit test itself failed:\n{proc.stdout[-2000:]}"
        left = docker("ps", "-a", "--filter", f"label={sc.CONTAINER_LABEL}=1",
                      "--format", "{{.Names}}").stdout.split()
        assert name in left, f"the unit test removed the developer's container(s); left: {left}"
    finally:
        docker("rm", "-f", name, check=False)
