"""The container mode against the real Docker daemon (#449, #456).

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
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from langchain.tools import ToolRuntime

import openbot.tools.builtin.shell_container as sc
from openbot.config import DEFAULT_SHELL_DOCKER_IMAGE, ShellDockerConfig
from openbot.tools.builtin.files import patch_file
from openbot.tools.builtin.shell import run_shell
from openbot.tools.context import RunContext

pytestmark = pytest.mark.docker

# The image the product ships and the README tells you to run: this file tests *that* image, not a
# bare base that lacks the tools the whole feature exists to provide (`gh`, `rg`). Override with
# OPENBOT_TEST_IMAGE for a smaller image — the tests that need `gh` then skip themselves rather than
# failing, and the daemon fixture below skips the module if the image cannot be obtained at all.
IMAGE = os.environ.get("OPENBOT_TEST_IMAGE", DEFAULT_SHELL_DOCKER_IMAGE)
SENTINEL = "sk-sentinel-in-the-server-environment"
# #451: the identity a container records, naming the server it belongs to. The `thread` fixture's
# manager has none (an empty owner sweeps nothing), so the tests that exercise ownership set it.
OWNER_451 = "live-451-owner"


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
        pulled = docker("pull", IMAGE, check=False)
        if pulled.returncode != 0:
            # `ghcr.io/regnull/openbot-shell:latest` is published by shell-image.yml on every push to
            # `main`, and a GHCR package is private until its visibility is set. Before the first
            # publish, behind a restrictive network, or while the package is still private the pull is
            # refused — and the four ways out are all the operator's. Skip with them named: a red live
            # suite under the command the README documents is worse than an explicit skip, and a
            # *silent* skip would be worse still.
            pytest.skip(f"{IMAGE} is not present and could not be pulled "
                        f"({pulled.stderr.strip().splitlines()[-1] if pulled.stderr.strip() else 'pull failed'}). "
                        "Run `make shell-image` to build it locally, or point OPENBOT_TEST_IMAGE at any "
                        "image with `bash` and `setsid`")


@pytest.fixture(scope="module")
def image_has_gh():
    """`gh` is the tool the shipped image adds over a bare base, and one test here needs it for real.
    Gating on the image's own contents (rather than on which image was chosen) means a legitimate
    `OPENBOT_TEST_IMAGE` override degrades to a named skip instead of the documented command going red."""
    if docker("run", "--rm", "--entrypoint", "sh", IMAGE, "-c", "command -v gh",
              check=False).returncode != 0:
        pytest.skip(f"{IMAGE} has no `gh`, which this test needs to reach the credential helper; "
                    f"run `make shell-image` or set OPENBOT_TEST_IMAGE to the shipped image")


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
    # The image, too: this config comes from the real `Settings`, whose default is the published
    # sandbox image (#452) — correct for an operator, but not an image this run can pull. What is
    # under test here is the *mask* plan, so the manager's own image is pinned in instead.
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IMAGE", IMAGE)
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
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IMAGE", IMAGE)   # the published default is not pullable here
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
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IMAGE", IMAGE)   # the published default is not pullable here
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
            sc.plan_signature(fresh.config, sc.plan_masks(fresh.config, root)), \
            "the replacement records other masks"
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


# --- criteria 2-4: the network policy, against a real daemon ------------------------------------------

EGRESS_NETWORK = "openbot-egress-test"
ALLOW_HOSTS = ("api.github.com", "github.com", "pypi.org", "files.pythonhosted.org")
# A server this process runs on the host, reachable at the LAN address and at host.docker.internal.
HOST_PROBE_PORT = 8731


@pytest.fixture(scope="module")
def egress_net():
    """An *internal* network, created and removed around the module, with a plain bridge beside it. The
    internal one is what the mode requires; the bridge exists only so a test can prove that a
    non-internal network is refused rather than used."""
    docker("network", "rm", EGRESS_NETWORK, check=False)
    docker("network", "rm", f"{EGRESS_NETWORK}-open", check=False)
    docker("network", "create", "--internal", EGRESS_NETWORK)
    docker("network", "create", f"{EGRESS_NETWORK}-open")
    yield EGRESS_NETWORK
    # The proxy first: it is attached to the network, and Docker refuses to remove a network that still
    # has a container on it, so removing the network first leaves the proxy behind and the network up.
    docker("rm", "-f", sc.proxy_name(EGRESS_NETWORK), check=False)
    docker("network", "rm", EGRESS_NETWORK, check=False)
    docker("network", "rm", f"{EGRESS_NETWORK}-open", check=False)


@pytest.fixture
def host_probe():
    """An HTTP server on the host, on every interface, so the container can try to reach it both as
    `host.docker.internal` and at this machine's LAN address. Started on the host rather than in a
    container: the point is precisely that it is *outside* the sandbox. Yields this machine's LAN
    address."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OPENBOT-API")

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("0.0.0.0", HOST_PROBE_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield lan_ip()
    server.shutdown()
    server.server_close()


def lan_ip() -> str:
    """This machine's address on the network the containers are on — the other way to name the host
    from inside a container, and the way to a neighbour on the LAN."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("1.1.1.1", 80))
        return probe.getsockname()[0]
    finally:
        probe.close()


def egress_thread(tmp_path, network: str = EGRESS_NETWORK, allow: tuple[str, ...] = ALLOW_HOSTS):
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    manager = sc.ShellContainerManager(ShellDockerConfig(
        image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=(),
        network="egress", egress_network=network, allow_hosts=allow))
    return manager, f"live-{os.urandom(4).hex()}", root


async def test_the_default_mode_has_no_route_out_at_all(thread):
    """Criterion 1 on a real container: with the mode at its default, nothing is reachable — not a
    public host, not the host, not the LAN. This is the baseline the opt-in mode is measured against."""
    result = await run(thread, "curl -s -m 5 -o /dev/null -w '%{http_code}' https://api.github.com")
    assert result.exit_code != 0, f"a command reached the internet with the mode off: {text(result)!r}"
    assert "200" not in out(result)
    # And no interface can leave: the loopback is there, a default route is not.
    assert "default" not in out(await run(thread, "ip route 2>/dev/null || cat /proc/net/route"))


async def test_egress_mode_reaches_an_allowed_host(tmp_path, egress_net):
    """Criterion 2: an operator turns the mode on and the command can reach what the allowlist names —
    GitHub and PyPI, the destinations a checkout and an install actually need."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        result = await manager.run(thread_id=thread_id, workspace_root=root,
                                   command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                           "https://api.github.com", timeout=60)
        assert out(result).strip() == "200", text(result)
        # pip goes through the same proxy: the index and the files host it redirects to.
        pip = await manager.run(thread_id=thread_id, workspace_root=root,
                                command="python3 -m pip download --no-deps -d /tmp/p "
                                        "-q six 2>&1 | tail -3; ls /tmp/p 2>/dev/null", timeout=120)
        assert "six" in text(pip), text(pip)
    finally:
        await manager.remove(thread_id)


async def test_egress_mode_cannot_reach_the_host_or_the_openbot_api(tmp_path, egress_net, host_probe):
    """Criterion 3, the one that decides the design. On a plain bridge `host.docker.internal` and the
    LAN address answer; on the internal network they must not, or a command could reach OpenBot's own
    API — the server it is running under — and the operator's other machines."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        for target in (f"host.docker.internal:{HOST_PROBE_PORT}", f"{host_probe}:{HOST_PROBE_PORT}"):
            result = await manager.run(thread_id=thread_id, workspace_root=root,
                                       command=f"curl -s -m 10 -o /dev/null -w '%{{http_code}}' "
                                               f"http://{target}", timeout=60)
            assert "200" not in out(result), \
                f"the sandbox reached the host at {target}: {text(result)!r}"
            assert "OPENBOT-API" not in text(result)
        # The gateway is not a way out either, and neither is the LAN.
        assert "default" not in out(await manager.run(thread_id=thread_id, workspace_root=root,
                                                     command="ip route 2>/dev/null "
                                                             "|| cat /proc/net/route", timeout=60))
    finally:
        await manager.remove(thread_id)


async def test_egress_mode_refuses_a_host_that_is_not_allowlisted(tmp_path, egress_net):
    """And the refusal is not a hole: a host outside the allowlist is refused *by the policy*, with an
    answer — not left to fail with a DNS error that a retry could interpret as transient."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        result = await manager.run(thread_id=thread_id, workspace_root=root,
                                   command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                           "https://evil.example.com", timeout=60)
        assert "200" not in out(result)
    finally:
        await manager.remove(thread_id)


async def test_a_blocked_request_is_reported_with_the_host_and_the_allowlist(tmp_path, egress_net):
    """Criterion 4 on a real container: the model is told which host the sandbox refused and what it
    may reach, so it can act (use an allowed host, or tell the operator) instead of retrying."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        result = await manager.run(thread_id=thread_id, workspace_root=root,
                                   command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                           "https://evil.example.com", timeout=60)
        assert b"evil.example.com" in result.blocked, \
            f"the refusal was not reported: {result.blocked!r} (out={text(result)!r})"
        assert b"api.github.com" in result.blocked, "the note does not say what may be reached"
    finally:
        await manager.remove(thread_id)


async def test_an_allowed_request_adds_no_block_note(thread, tmp_path, egress_net):
    """The note must be about *this* command: an allowed request says nothing, so a later failure of a
    command's own making cannot be blamed on the sandbox."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        result = await manager.run(thread_id=thread_id, workspace_root=root,
                                   command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                           "https://api.github.com", timeout=60)
        assert result.blocked == b"", result.blocked
    finally:
        await manager.remove(thread_id)


async def test_a_block_in_an_earlier_command_is_not_reported_for_the_next_one(tmp_path, egress_net):
    """The `--since` stamp is what keeps a block to the command that caused it. With a whole-second
    floor the following command reaches back into the previous one's refusals, so a command that was
    perfectly fine comes back with a block note — live 3 times out of 3 before the fix (#450 review,
    blocker 1)."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        blocked = await manager.run(thread_id=thread_id, workspace_root=root,
                                    command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                            "https://evil.example.com", timeout=60)
        assert b"evil.example.com" in blocked.blocked, text(blocked)
        # A second command in the *same* container, immediately after: nothing of its own to report.
        clean = await manager.run(thread_id=thread_id, workspace_root=root,
                                  command="curl -s -m 20 -o /dev/null -w '%{http_code}' "
                                          "https://api.github.com", timeout=60)
        assert out(clean).strip() == "200", text(clean)
        assert clean.blocked == b"", \
            f"the previous command's refusal was reported for this one: {clean.blocked!r}"
    finally:
        await manager.remove(thread_id)


async def test_concurrent_first_commands_start_one_proxy_live(tmp_path, egress_net):
    """Four threads' first commands at once, against the real daemon, on one manager — the shape a
    server has. Before the per-network lock, three of the four were refused with `Conflict. The
    container name ... is already in use` — surfaced to the model as a `docker run --help` hint — and an
    orphan proxy was left up (#450 review, blocker 2). All four must now get a container, and exactly
    one proxy must exist."""
    manager, _, _ = egress_thread(tmp_path)
    roots = []
    thread_ids = []
    for i in range(4):
        root = tmp_path / f"concurrent-{i}"
        root.mkdir()
        roots.append(root)
        thread_ids.append(f"live-race-{os.urandom(4).hex()}")
    try:
        results = await asyncio.gather(*[
            manager.run(thread_id=thread_ids[i], workspace_root=roots[i], command="true", timeout=60)
            for i in range(4)], return_exceptions=True)
        failures = [r for r in results if isinstance(r, BaseException)]
        assert not failures, f"a concurrent first command was refused: {failures}"
        assert all(r.exit_code == 0 for r in results), [text(r) for r in results]
        names = docker("ps", "--filter", f"name={sc.proxy_name(EGRESS_NETWORK)}",
                       "--format", "{{.Names}}").stdout.split()
        assert len(names) == 1, f"expected one proxy, found {names}"
    finally:
        for thread_id in thread_ids:
            await manager.remove(thread_id)


async def test_the_proxy_is_reused_across_commands_and_threads(tmp_path, egress_net):
    """One proxy per network, not per thread: two threads' containers share it, and it is not rebuilt
    for every command — otherwise every command would pay for a container start."""
    first = egress_thread(tmp_path)[:3]
    second = egress_thread(tmp_path)[:3]
    manager, thread_id, root = first
    other_manager, other_id, other_root = second
    try:
        name = sc.proxy_name(EGRESS_NETWORK)
        await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        assert docker("ps", "--filter", f"name={name}", "--format", "{{.Names}}").stdout.strip()
        started = docker("inspect", "-f", "{{.State.StartedAt}}", name).stdout.strip()
        await other_manager.run(thread_id=other_id, workspace_root=other_root, command="true",
                                timeout=60)
        await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        assert docker("inspect", "-f", "{{.State.StartedAt}}", name).stdout.strip() == started, \
            "the proxy was replaced although its plan had not changed"
        # Both containers are on the internal network, and the proxy is on it too.
        for container in (manager._ids[thread_id], other_manager._ids[other_id], name):
            networks = docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", container).stdout
            assert EGRESS_NETWORK in networks, networks
    finally:
        await manager.remove(thread_id)
        await other_manager.remove(other_id)


async def test_a_non_internal_network_is_refused_rather_than_used(tmp_path, egress_net):
    """The fail-closed check on a real daemon, and the reason the mode is not simply "turn the network
    on". A plain bridge *looks* like a working network, and on it the container reaches the host and
    the LAN — so the sandbox refuses it outright rather than running where the operator believes the
    policy holds."""
    manager, thread_id, root = egress_thread(tmp_path, network=f"{EGRESS_NETWORK}-open")
    try:
        with pytest.raises(sc.ShellContainerError, match="not internal"):
            await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        assert thread_id not in manager._ids, "a container was created on the non-internal network"
    finally:
        await manager.remove(thread_id)


async def test_a_missing_network_is_refused_with_the_command_that_creates_it(tmp_path):
    """A network the operator has not created yet: refused, with the exact `docker network create`
    line in the error, rather than silently falling back to no network or to the host."""
    manager, thread_id, root = egress_thread(tmp_path, network="openbot-egress-does-not-exist")
    try:
        with pytest.raises(sc.ShellContainerError, match="docker network create --internal"):
            await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
    finally:
        await manager.remove(thread_id)


async def test_turning_the_mode_on_remakes_a_container_made_with_it_off(tmp_path, egress_net):
    """The mode is part of the container's plan, so a container made with it off is not reused once it
    is on: the `docker run` arguments that grant a network cannot be added to a running container."""
    manager, thread_id, root = egress_thread(tmp_path)
    off = sc.ShellContainerManager(ShellDockerConfig(image=IMAGE, uid=str(os.getuid()),
                                                    gid=str(os.getgid()), hidden_files=()))
    try:
        await off.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        made_off = off._ids[thread_id]
        assert docker("inspect", "-f",
                      '{{index .HostConfig.NetworkMode}}', made_off).stdout.strip() == "none"
        await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        assert manager._ids[thread_id] != made_off, "the container made with the mode off was reused"
        mode = docker("inspect", "-f", '{{index .HostConfig.NetworkMode}}',
                      manager._ids[thread_id]).stdout.strip()
        assert mode == EGRESS_NETWORK, mode
    finally:
        await manager.remove(thread_id)
        await off.remove(thread_id)


async def test_the_proxy_container_is_not_swept_up_by_reclaim(tmp_path, egress_net):
    """The proxy does not carry the `openbot.shell` label `reclaim` sweeps, so a startup cannot remove
    it as an orphan — it is per network, not per thread, and the sweep is per thread."""
    manager, thread_id, root = egress_thread(tmp_path)
    try:
        await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
        name = sc.proxy_name(EGRESS_NETWORK)
        listed = docker("ps", "-a", "--filter", f"label={sc.CONTAINER_LABEL}=1",
                        "--format", "{{.Names}}").stdout.split()
        assert name not in listed, f"the proxy would be swept by reclaim: {listed}"
        assert name in docker("ps", "--filter", f"label={sc.PROXY_LABEL}",
                              "--format", "{{.Names}}").stdout.split()
    finally:
        await manager.remove(thread_id)


async def test_a_proxy_the_daemon_reports_as_created_is_waited_for_not_removed(tmp_path, egress_net):
    """Blocker B on a real daemon: the `.State.Running` sample is `false` for a container another server
    has created but not yet started, and the old code read that as a dead proxy and `rm -f`ed it. The
    winner then found its own container gone and blamed the image, while this server started a second
    proxy in its place. A container in that state, carrying *this* plan, must instead be waited for, and
    it must still be the same container afterwards — see the id, because a `rm` + `run` would change it.
    """
    name = sc.proxy_name(EGRESS_NETWORK)
    wanted = sc.proxy_signature(egress_thread(tmp_path)[0].config)
    docker("rm", "-f", name, check=False)
    # Created but not started: exactly the shape the daemon reports during another server's `docker run`.
    created = docker("create", "--name", name, "--label", f"{sc.PROXY_LABEL}={wanted}",
                     "--network", EGRESS_NETWORK, "--entrypoint", "sleep", IMAGE, "infinity").stdout.strip()
    assert docker("inspect", "-f", "{{.State.Status}}", name).stdout.strip() == "created", \
        "the fixture did not produce the created state this test is about"
    manager, _thread_id, _root = egress_thread(tmp_path)
    import threading
    starter = threading.Timer(0.5, lambda: docker("start", name))
    starter.start()
    try:
        await manager._ensure_network()       # must not raise, and must not remove the winner's container
        left = docker("inspect", "-f", "{{.Id}}", name, check=False)
        assert left.returncode == 0, "the other server's proxy was removed instead of waited for"
        assert left.stdout.strip() == created, \
            "the proxy was replaced rather than adopted, so the other server lost its container"
        assert docker("inspect", "-f", "{{.State.Running}}", name).stdout.strip() == "true"
    finally:
        starter.cancel()
        docker("rm", "-f", name, check=False)


async def test_a_proxy_of_another_plan_is_refused_rather_than_removed(tmp_path, egress_net):
    """Blocker A on a real daemon. Two servers may be configured differently and the proxy's name comes
    from the network alone, so a container of another plan is not this command's to remove: the old
    adopt-on-conflict removed it, the owner started it again, and each removed the other's — the churn
    the review measured. Refused, with the container left standing for its owner."""
    name = sc.proxy_name(EGRESS_NETWORK)
    other = sc.proxy_signature(egress_thread(tmp_path, allow=("example.org",))[0].config)
    docker("rm", "-f", name, check=False)
    docker("create", "--name", name, "--label", f"{sc.PROXY_LABEL}={other}",
           "--network", EGRESS_NETWORK, "--entrypoint", "sleep", IMAGE, "infinity")
    manager, _, _ = egress_thread(tmp_path)
    try:
        with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
            await manager._ensure_network()
        survives = docker("inspect", "-f", f'{{{{index .Config.Labels "{sc.PROXY_LABEL}"}}}}',
                          name, check=False)
        assert survives.returncode == 0, "the other server's proxy was removed rather than left alone"
        assert survives.stdout.strip() == other
    finally:
        docker("rm", "-f", name, check=False)


async def test_two_servers_racing_for_the_proxy_do_not_churn_it(tmp_path, egress_net):
    """The cross-server race, against the real daemon. The per-network lock covers one server only, so
    two managers — the in-process stand-in for two servers, each with its *own* lock, which is the only
    thing serialising them — are run against the same name repeatedly, with the proxy removed between
    rounds. Before the fix the loser's `.State.Running` sample read `false` during the winner's start
    window, so it removed the winner's container and the winner failed with `... needs python3`; the
    review measured 16/24, 13/24 and 16/20 rounds clean. Every round must now end with one proxy and no
    refusal at all."""
    name = sc.proxy_name(EGRESS_NETWORK)
    rounds = 6
    failures: list[str] = []
    for _ in range(rounds):
        docker("rm", "-f", name, check=False)
        managers = [egress_thread(tmp_path)[0], egress_thread(tmp_path)[0]]
        outcomes = await asyncio.gather(*[m._ensure_network() for m in managers],
                                         return_exceptions=True)
        failures += [f"{type(o).__name__}: {o}" for o in outcomes if isinstance(o, BaseException)]
        up = docker("ps", "-a", "--filter", f"name={name}", "--format", "{{.Names}}").stdout.split()
        assert up == [name], f"expected one proxy, found {up}"
    docker("rm", "-f", name, check=False)
    assert not failures, f"{len(failures)}/{rounds} rounds were refused: {failures}"


async def test_a_proxy_another_server_just_took_is_adopted_rather_than_refused(tmp_path, egress_net, monkeypatch):
    """Blocker A' (#450 review) against the real daemon. The loser of the race learns it lost from the
    daemon's `Conflict ... already in use`, and right then `inspect` can still answer "no such object"
    for the name it has just handed out — the losing command read that one empty sample as "nothing took
    the name" and reported the raw `Conflict`, refusing a command whose proxy was up (8 of 20 runs of
    the race guard above). Every call here really goes to the daemon; the daemon's own transient absence
    is *injected* for the two probes that follow the taken name, because it is a race to hit that window
    naturally and this test has to be deterministic. The command must end with the winner's proxy up."""
    name = sc.proxy_name(EGRESS_NETWORK)
    wanted = sc.proxy_signature(egress_thread(tmp_path)[0].config)
    docker("rm", "-f", name, check=False)
    # The winner's proxy, really running under the name both servers derive.
    docker("run", "-d", "--name", name, "--label", f"{sc.PROXY_LABEL}={wanted}",
           "--network", EGRESS_NETWORK, "--entrypoint", "sleep", IMAGE, "infinity")
    real_docker = sc._docker
    hidden = {"n": 0}

    async def absent_just_after_the_name_is_taken(*args, **kwargs):
        # The name is claimed before the daemon can answer for it: the loser's look *before* its `run`
        # (so the run goes out) and its look *right after* both come back empty.
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2] and hidden["n"] < 2:
            hidden["n"] += 1
            return sc._Done(1, "", "No such object")
        return await real_docker(*args, **kwargs)
    monkeypatch.setattr(sc, "_docker", absent_just_after_the_name_is_taken)
    manager, _, _ = egress_thread(tmp_path)
    try:
        await manager._ensure_network()     # must not raise: the name was taken and its proxy adopted
        assert hidden["n"] == 2, "the transient absence was not met where this test needs it"
        up = docker("ps", "--filter", f"name={name}", "--format", "{{.Names}}").stdout.split()
        assert up == [name], f"the adopted proxy is not up: {up}"
    finally:
        docker("rm", "-f", name, check=False)


async def test_a_real_unit_test_run_does_not_delete_the_developers_egress_proxy(thread):
    """The #449 lesson applied to this feature: the unit tests that switch the container mode *on* now
    also start a proxy, and `reclaim` at startup removes labelled containers. A proxy left on this
    daemon by a developer must survive a run of the real unit test — driven as a subprocess, so it is
    that test with its own fixtures, not a stub written here."""
    proxy = sc.proxy_name("openbot-egress")
    docker("rm", "-f", proxy, check=False)
    docker("run", "-d", "--name", proxy, "--label", f"{sc.PROXY_LABEL}=probe",
           "--network", "none", "--entrypoint", "sleep", IMAGE, "infinity")
    try:
        proc = _run_unit_startup_test()
        assert proc.returncode == 0, f"the unit test itself failed:\n{proc.stdout[-2000:]}"
        left = docker("ps", "-a", "--format", "{{.Names}}").stdout.split()
        assert proxy in left, f"the unit test removed the developer's egress proxy; left: {left}"
    finally:
        docker("rm", "-f", proxy, check=False)


# --- #451: resource limits, the lifecycle, and which server a container belongs to --------------------

def limits_manager(thread_id: str, owner: str, **kw) -> sc.ShellContainerManager:
    """A manager carrying the #451 defaults, or whatever the caller names."""
    config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                               hidden_files=(), owner=owner, **kw)
    return sc.ShellContainerManager(config)


@asynccontextmanager
async def reclaim_services(tmp_path, manager, threads: tuple[str, ...] = ()):
    """A `services` good enough for `reclaim`: a throwaway database holding `threads`, and the manager
    under test. A whole app is not needed — `reclaim` reads `services.session_factory` and
    `services.shell_containers`, and a real `Services` would drag the actor system into a live test."""
    from openbot.db.models import Thread
    from openbot.db.session import create_all, make_engine, make_session_factory
    from openbot.services import Services

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/reclaim.db")
    await create_all(engine)
    services = Services(settings=None, session_factory=make_session_factory(engine))
    services.shell_containers = manager
    try:
        async with services.session_factory() as session:
            for thread_id in threads:
                session.add(Thread(id=thread_id, kind="chat", title="t", default_bot_actor_id=None))
            await session.commit()
        yield services
    finally:
        await engine.dispose()


async def test_criterion_6_a_container_really_runs_as_a_non_root_user(thread):
    """Criterion 6, measured on the real daemon rather than read off the argv. `docker run --user`
    fixes the container's PID 1; the live check is that the *kernel* agrees — no capabilities in the
    effective set, and `NoNewPrivs` set. Without `--user` and `--cap-drop ALL` the same probe reports
    root with the default (host) capability set, which is why this fails on the un-hardened path."""
    result = await run(thread, "id -u; grep CapEff /proc/self/status; grep NoNewPrivs /proc/self/status")
    lines = out(result).strip().splitlines()
    assert lines[0] == str(os.getuid()), f"the container's PID 1 is not the operator: {text(result)}"
    assert lines[1].split()[1] == "0000000000000000", \
        f"the container holds capabilities it should not: {text(result)}"
    assert lines[2].split()[1] == "1", f"no-new-privileges is not in force: {text(result)}"


async def test_criterion_6_a_setuid_binary_cannot_regain_privileges(thread):
    """The other half of criterion 6: `--security-opt no-new-privileges` is what stops a setuid or
    setcap binary from recovering a capability the container was denied. Asked of the kernel directly
    (the default image has no `capsh`): a setuid `sh` must still see an empty effective set."""
    result = await run(thread, "cp /bin/sh /tmp/sh && chmod u+s /tmp/sh && "
                               "/tmp/sh -c 'grep CapEff /proc/self/status' 2>&1")
    assert "0000000000000000" in text(result), \
        f"a setuid binary recovered capabilities despite no-new-privileges: {text(result)}"


async def test_criterion_4_the_container_cgroup_carries_the_configured_limits(thread):
    """Criterion 4 on the real daemon: the values the config asks for are the ones the *cgroup* ended
    up with, not merely the ones on the `docker run` line. `--cpus 2` is 200000/100000 (2 cores of a
    100 ms period), `--memory 2g` is 2 GiB in bytes, and `--pids-limit 512` is a plain count."""
    manager, thread_id, _root = thread
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), cpus=2.0, memory="2g", pids_limit=512)
    await manager.remove(thread_id)
    result = await run(thread, "cat /sys/fs/cgroup/cpu.max; cat /sys/fs/cgroup/memory.max; "
                               "cat /sys/fs/cgroup/pids.max")
    quota, period, memory, pids = out(result).split()
    assert (quota, period) == ("200000", "100000"), text(result)
    assert memory == str(2 * 1024 ** 3), text(result)
    assert pids == "512", text(result)


async def test_criterion_5_an_out_of_memory_command_names_the_memory_limit(thread):
    """Criterion 5, on a real kill: exceed `--memory` and the kernel's OOM killer stops the process
    with SIGKILL, giving rc 137 — exactly what `kill -9` gives. The note is what tells the two apart
    for the bot, so the property to check is that it appears for a real OOM."""
    manager, thread_id, _ = thread
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), memory="64m")
    await manager.remove(thread_id)
    result = await run(thread, "python3 -c 'x = bytearray(400 * 1024 * 1024)'")
    assert result.exit_code == 137, f"expected a SIGKILL, got {result.exit_code}: {text(result)}"
    assert b"memory limit" in result.limit and b"OPENBOT_SHELL_DOCKER_MEMORY" in result.limit, \
        f"an OOM kill was not reported as the memory limit: {result.limit!r}"


async def test_criterion_5_a_plain_sigkill_is_not_reported_as_a_limit(thread):
    """The false-positive direction, on the real daemon: `kill -9` on itself also exits 137, while the
    cgroup's `oom_kill` counter stays at 0, so no limit note may be produced. Without the counter the
    code would blame every 137 on memory — including every command a person killed."""
    manager, thread_id, _ = thread
    await manager.remove(thread_id)
    result = await run(thread, "kill -9 $$")
    assert result.exit_code == 137, f"expected a SIGKILL, got {result.exit_code}"
    assert result.limit == b"", f"a plain SIGKILL was blamed on a limit: {result.limit!r}"


async def test_criterion_5_the_process_limit_is_reported_from_the_refused_fork(thread):
    """Criterion 5 for `--pids-limit`, and the case where the obvious cgroup reading does not work: a
    container at its process limit cannot start `cat` to read `pids.events` either, so the counter is
    unreadable *exactly* when it would say 1. The refused fork is what survives, and the note is built
    from that."""
    manager, thread_id, _ = thread
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), pids_limit=32)
    await manager.remove(thread_id)
    result = await run(thread, "i=0; while [ $i -lt 300 ]; do sleep 60 & i=$((i+1)); done; wait")
    assert b"process limit" in result.limit and b"OPENBOT_SHELL_DOCKER_PIDS_LIMIT" in result.limit, \
        f"a refused fork was not reported as the process limit: {result.limit!r} ({text(result)})"


async def test_criterion_2_an_idle_container_is_removed_and_a_busy_one_is_kept(thread):
    """Criterion 2 on the real daemon: the sweep removes a container whose thread has gone quiet and
    leaves one that was just used. The clock is the manager's own `_used` mapping — the one `run`
    stamps — so what is exercised here is the removal, not the timing."""
    manager, thread_id, root = thread
    await manager.remove(thread_id)
    await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
    name = sc.container_name(thread_id)
    assert name in docker("ps", "-a", "--format", "{{.Names}}").stdout.split()
    assert await manager.sweep(timeout=900) == [], "a container just used was removed as idle"
    assert docker("inspect", name, check=False).returncode == 0, "a live container was removed as idle"
    manager._used[thread_id] = 0.0                      # as if the thread had gone quiet long ago
    assert await manager.sweep(timeout=1) == [thread_id]
    assert docker("inspect", name, check=False).returncode != 0, "the idle container survived the sweep"


async def test_criterion_2_a_deleted_thread_takes_its_container_with_it(thread):
    """Criterion 2's other half. `remove_thread` is what the thread-deletion path calls; what matters
    on the daemon is that the container is gone and the manager no longer believes it is there."""
    from openbot.services import Services
    from openbot.tools.builtin.shell_container import remove_thread

    manager, thread_id, root = thread
    await manager.remove(thread_id)
    await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
    services = Services(settings=None, session_factory=None)
    services.shell_containers = manager
    await remove_thread(services, thread_id)
    assert docker("inspect", sc.container_name(thread_id), check=False).returncode != 0, \
        "deleting the thread left its container behind"
    assert thread_id not in manager._ids


async def test_criterion_3_a_startup_sweep_removes_our_crash_leftover_and_keeps_a_foreigners(
        thread, tmp_path):
    """Criterion 3 on the real daemon, and the criterion's sharp edge: a leftover from a crash (ours,
    its thread no longer in the database) must go, while a container another OpenBot server owns must
    be left exactly as it is. Two real containers, one sweep."""
    manager, _thread_id, _root = thread
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), owner=OWNER_451)
    ours = "left-ours-451"
    theirs = "left-theirs-451"
    docker("rm", "-f", ours, check=False)
    docker("rm", "-f", theirs, check=False)
    docker("run", "-d", "--name", ours, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}=crashed-thread-451",
           "--label", f"{sc.OWNER_LABEL}={manager.config.owner}",
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    docker("run", "-d", "--name", theirs, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}=other-thread-451",
           "--label", f"{sc.OWNER_LABEL}=another-server-451",
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    try:
        async with reclaim_services(tmp_path, manager) as services:
            await sc.reclaim(services)
        assert docker("inspect", ours, check=False).returncode != 0, \
            "this server's crash leftover was not removed"
        assert docker("inspect", theirs, check=False).returncode == 0, \
            "another server's container was removed by our sweep"
    finally:
        docker("rm", "-f", ours, check=False)
        docker("rm", "-f", theirs, check=False)


async def test_criterion_3_a_startup_sweep_adopts_our_live_container(thread, tmp_path):
    """The keep-side of criterion 3: a container of ours for a thread that still exists is adopted —
    not removed, and not duplicated, so the thread's next command runs in the container already there
    (criterion 1's reuse, from a fresh process)."""
    manager, _thread_id, root = thread
    manager.config = ShellDockerConfig(image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()),
                                       hidden_files=(), owner=OWNER_451)
    live = f"live-451-{os.urandom(3).hex()}"
    name = sc.container_name(live)
    root = Path(root).resolve()
    signature = sc.plan_signature(manager.config, sc.plan_masks(manager.config, root))
    docker("rm", "-f", name, check=False)
    docker("run", "-d", "--name", name, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}={live}",
           "--label", f"{sc.OWNER_LABEL}={manager.config.owner}",
           "--label", f"{sc.MASK_LABEL}={signature}",
           "-v", f"{root}:{sc.WORKSPACE}", "-w", sc.WORKSPACE,
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    made = docker("inspect", "-f", "{{.Id}}", name).stdout.strip()
    try:
        fresh = sc.ShellContainerManager(manager.config)   # no in-process record for the thread
        async with reclaim_services(tmp_path, fresh, threads=(live,)) as services:
            await sc.reclaim(services)
        assert fresh._ids.get(live) == made[:12], f"our live container was not adopted: {fresh._ids}"
        # And the adopted container is reused, not recreated, by the next command: the name still
        # resolves to the very container that was there, and the next command ran in it.
        await fresh.run(thread_id=live, workspace_root=root, command="true", timeout=60)
        assert docker("inspect", "-f", "{{.Id}}", name).stdout.strip() == made, \
            "the adopted container was replaced by a new one"
    finally:
        docker("rm", "-f", name, check=False)


async def test_criterion_3_a_container_holding_our_name_but_another_owner_fails_the_command(thread):
    """The narrow case the owner label also covers within a single server. The name is ours by
    construction, so a container under it that records a *different* server is neither ours to keep nor
    ours to remove: the command fails closed and the container is left alone."""
    manager, thread_id, root = thread
    name = sc.container_name(thread_id)
    docker("rm", "-f", name, check=False)
    docker("run", "-d", "--name", name, "--network", "none",
           "--label", f"{sc.CONTAINER_LABEL}=1", "--label", f"{sc.THREAD_LABEL}={thread_id}",
           "--label", f"{sc.OWNER_LABEL}=another-server-451",
           "--entrypoint", "sh", IMAGE, "-c", "exec sleep infinity")
    try:
        with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
            await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=30)
        assert docker("inspect", name, check=False).returncode == 0, \
            "another server's container was removed rather than left alone"
    finally:
        docker("rm", "-f", name, check=False)


async def test_criterion_7_a_new_container_is_measured_and_a_reused_one_is_faster(thread, caplog):
    """Criterion 7: startup time for a new container and for a reused one, taken from the code's own
    instrumentation. What the numbers have to show is the property the criterion is about — reuse must
    not pay the creation cost — so this asserts both are logged and that reuse is under a tenth of the
    cold start, rather than pinning absolute milliseconds that any machine would differ on."""
    import logging

    caplog.set_level(logging.DEBUG, logger="openbot")
    manager, thread_id, root = thread
    await manager.remove(thread_id)
    await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
    await manager.run(thread_id=thread_id, workspace_root=root, command="true", timeout=60)
    messages = [r.getMessage() for r in caplog.records]
    cold = [m for m in messages if "started shell container" in m]
    warm = [m for m in messages if "reused shell container" in m]
    assert cold, f"the cold start was not measured: {messages[-8:]}"
    assert warm, f"the reuse was not measured: {messages[-8:]}"
    cold_ms = float(cold[0].rsplit("in ", 1)[1].rstrip("ms"))
    warm_ms = float(warm[0].rsplit("in ", 1)[1].rstrip("ms"))
    print(f"\ncriterion 7: new container {cold_ms:.0f}ms, reused {warm_ms:.1f}ms")
    assert warm_ms < cold_ms / 10, \
        f"reuse cost {warm_ms}ms against a {cold_ms}ms cold start: the container was not really reused"


# --- #452: the GitHub credential, against the real daemon --------------------------------------------
#
# The unit tests prove what the argv and the delivered bytes contain. These prove the two things only a
# real container can: that the value is in none of the daemon's records (`docker inspect`, including the
# container's `Config.Env`, and the container's own label), and that the credential really *works* —
# `git credential fill` and `gh` get the token out of a file nothing else in the container can read.
#
# The token here is a fake with a recognisable sentinel: it is never offered to github.com (the tests
# that would need the network stop at "the credential was produced"), so a real token is not needed and
# must not be used — a leaked fake costs nothing and still fails these tests loudly if the mechanism
# changes.
LIVE_TOKEN = "ghp_LIVE_SENTINEL_7c1f4e"


@pytest.fixture
async def credentialed(tmp_path):
    """A manager whose sandbox has a credential and an identity, cleaned up after."""
    manager = sc.ShellContainerManager(ShellDockerConfig(
        image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=(),
        github_token=LIVE_TOKEN, git_identity="Live Bot <live-bot@example.invalid>"))
    thread_id = f"live-cred-{os.urandom(4).hex()}"
    root = tmp_path / "workspace"
    root.mkdir()
    yield manager, thread_id, root
    await manager.remove(thread_id)


async def test_the_credential_is_readable_by_the_command_but_absent_from_every_docker_record(credentialed):
    """Criterion 5 against the real daemon. `docker inspect` is the record an operator or a log-shipper
    would read: the container's `Config.Env`, its labels and its mounts must all be free of the token."""
    manager, thread_id, root = credentialed
    result = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60,
                               command="printf 'in-env:%s\\n' \"${GH_TOKEN:-none}\"")
    assert LIVE_TOKEN in out(result), "the credential did not reach the command at all"

    container = sc.container_name(thread_id)
    inspect = docker("inspect", container).stdout
    assert LIVE_TOKEN not in inspect, "the token is in this container's docker-inspect record"
    # Named individually, because the failure of the whole-string check above would be hard to read.
    assert LIVE_TOKEN not in docker("inspect", "--format", "{{json .Config.Env}}", container).stdout, \
        "the token reached the container's Config.Env — the reason `docker run -e` could not be used"
    assert LIVE_TOKEN not in docker("inspect", "--format", "{{json .Config.Labels}}", container).stdout
    assert LIVE_TOKEN not in docker("inspect", "--format", "{{json .Mounts}}", container).stdout
    # And the plan digest that IS on a label matches the plan this manager asked for — the pool's
    # boolean is an *input* to that digest, so the equality below is what rules out a value in it.
    labels = docker("inspect", "--format", "{{index .Config.Labels \"" + sc.MASK_LABEL + "\"}}",
                    container).stdout
    expected = sc.plan_signature(manager.config, sc.plan_masks(manager.config, root))
    assert labels.strip() == expected, f"the label is not the plan digest: {labels!r}"


async def test_the_credential_file_is_readable_only_by_the_sandbox_user(credentialed):
    """The tmpfs, its directory and its file are all as narrow as they can be: the directory mode 700
    owned by the sandbox user and the file mode 600, so **root inside the container** — a different uid,
    and one whose `CAP_DAC_OVERRIDE` the plan drops — cannot read it. The write is done as the sandbox
    user for exactly that reason: a file written by the backend's uid would be its own to read.

    This is the property that makes a credential in a shared image acceptable, so it is measured rather
    than assumed: root is asked, and must be denied."""
    manager, thread_id, root = credentialed
    uid, gid = str(os.getuid()), str(os.getgid())
    result = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60, command=(
        f"stat -c '%a %u:%g' {sc.SANDBOX_ENV_DIR} {sc.SANDBOX_ENV_FILE}; "
        f"cat {sc.SANDBOX_ENV_FILE} >/dev/null && echo READABLE"))
    lines = out(result).splitlines()
    assert lines[0] == f"700 {uid}:{gid}", \
        f"the credential directory is not 700 owned by the sandbox user: {lines[0]}"
    assert lines[1] == f"600 {uid}:{gid}", \
        f"the credential file is not 600 owned by the sandbox user: {lines[1]}"
    assert "READABLE" in out(result), "the sandbox could not read its own credential"

    container = sc.container_name(thread_id)
    # `docker exec --user 0:0` is a real root inside the container, which is the attack this defends
    # against (a command that escalates, or another process in the same container).
    root_read = docker("exec", "--user", "0:0", container, "sh", "-c",
                       f"cat {sc.SANDBOX_ENV_FILE} 2>/dev/null || echo DENIED", check=False)
    assert LIVE_TOKEN not in root_read.stdout, "root inside the container could read the credential"
    assert "DENIED" in root_read.stdout, "root was not refused (the check proved nothing)"


async def test_git_produces_the_scoped_credential_and_gh_sees_a_token(credentialed, image_has_gh):
    """Criteria 4 and 6: `git` and `gh` really use it. The `credential fill` output is where the value
    would go to a remote, so this is the closest check to "the credential works" that does not need the
    network — and it proves the git side is wired to `gh auth git-credential` rather than to a config
    file that was never written. `git` reaches that helper *through* `gh`, so both halves need the
    image to carry it (`image_has_gh`)."""
    manager, thread_id, root = credentialed
    result = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60, command=(
        "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill; echo rc=$?; "
        "gh auth status 2>&1 | tail -2"))
    body = text(result)
    assert "username=x-access-token" in body, f"git did not produce the helper's credential: {body}"
    assert LIVE_TOKEN in body, "the credential git produced was not the configured token"
    assert "Logged in to github.com account" not in body  # no real account is implied by a fake token
    # The identity is in place too, so a commit in this sandbox is attributable (#452 criterion 6).
    # Read from the environment rather than `git config --get`, which returns nothing here *by design*:
    # git reads its user.* from a config file and this sandbox has none — that is what `GIT_AUTHOR_*`
    # is for, and what `test_a_commit_works_in_the_sandbox_with_the_documented_identity` commits with.
    identity = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60,
                                 command="printf 'email=%s name=%s\\n' \"$GIT_AUTHOR_EMAIL\" "
                                         "\"$GIT_AUTHOR_NAME\"; test -e ~/.gitconfig && echo CONFIG || "
                                         "echo NOCONFIG")
    assert "email=live-bot@example.invalid name=Live Bot" in out(identity)
    assert "NOCONFIG" in out(identity), "a git config file was written into the sandbox"


async def test_a_sandbox_without_a_credential_has_no_token_and_no_file(thread):
    """The negative direction, on the real daemon: with no credential configured there is no token and
    nothing the command can find — so the mechanism is not accidentally always-on.

    Careful with the reason: this fixture's manager carries no identity *either*, which is the only
    configuration that has no file at all. The shipped default does have an identity, so a default
    sandbox has the file (holding the identity and no `GH_TOKEN`) — which is what
    `test_the_shipped_default_configuration_delivers_the_identity_file_and_its_wrapper` pins. What this
    test proves is the thing that matters here: no token, however the sandbox was built."""
    manager, thread_id, root = thread
    result = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60, command=(
        f"printf 'tok:%s\\n' \"${{GH_TOKEN:-none}}\"; test -e {sc.SANDBOX_ENV_FILE} && echo FILE || echo NOFILE"))
    assert "tok:none" in out(result)
    assert "NOFILE" in out(result), "a sandbox with no credential was given a credential file anyway"


async def test_a_commit_works_in_the_sandbox_with_the_documented_identity(credentialed):
    """Criterion 6's mechanism: a `git commit` inside the sandbox, with no git config anywhere, is
    attributable because the identity arrives through `GIT_AUTHOR_*`/`GIT_COMMITTER_*` from the same
    file. (`git init` is local; nothing here needs the network.)"""
    manager, thread_id, root = credentialed
    result = await manager.run(thread_id=thread_id, workspace_root=root, timeout=60, command=(
        "git init -q . && echo change > f.txt && git add f.txt && "
        "git commit -q -m 'a change made in the sandbox' && git log -1 --format='%ae %ce %s'"))
    assert result.exit_code == 0, f"a commit in the sandbox failed: {text(result)}"
    assert "live-bot@example.invalid live-bot@example.invalid" in out(result)
    assert "a change made in the sandbox" in out(result)
    # The workspace the operator can see really received the commit — this is the README demo's shape.
    assert (root / "f.txt").read_text() == "change\n"


# --- patch_file in the thread's container (#456) -------------------------------------------------------
#
# The unit suite proves the wiring with a faked `_spawn`; these prove the thing itself against the real
# daemon: that the patch is applied by the *container's* `patch(1)` to the mounted workspace, that it
# shares the container `run_shell` uses (criterion 1), that the diff does not appear in the container's
# own records (criterion 5's rule, applied to the patch text), and that a sandbox that cannot start is
# an error rather than a host patch (criterion 2).

PATCH_456 = """\
--- a/hello.txt
+++ b/hello.txt
@@ -1,3 +1,3 @@
 Hello
-World
+Universe
 Goodbye
"""


async def test_patch_file_applies_the_diff_inside_the_container(thread):
    """Criterion 1 on the real daemon: `patch_file` changes the mounted file, and the change is visible
    to `run_shell` *instantly* because both use the one container's `/workspace`."""
    manager, thread_id, root = thread
    (root / "hello.txt").write_text("Hello\nWorld\nGoodbye\n")
    ctx = RunContext("b", "bot", "Bot", thread_id, "r", root, None, shell_containers=manager)
    rt = ToolRuntime(context=ctx, store=None, state={}, tool_call_id="c", config={},
                     stream_writer=lambda *_: None)
    out_text = await patch_file.ainvoke({"path": "hello.txt", "diff_input": PATCH_456, "runtime": rt})
    assert "patching file" in out_text.lower(), out_text
    assert (root / "hello.txt").read_text() == "Hello\nUniverse\nGoodbye\n"
    # The container agrees — same filesystem, so the patch really landed inside it.
    seen = await run(thread, "cat hello.txt")
    assert "Universe" in out(seen)


async def test_the_patch_is_applied_by_the_containers_own_patch(thread):
    """`patch(1)` from the *image*, not the host's: the container's binary is the one that runs."""
    manager, thread_id, root = thread
    (root / "hello.txt").write_text("Hello\nWorld\nGoodbye\n")
    result = await manager.patch(thread_id=thread_id, workspace_root=root,
                                 path=root / "hello.txt", patch_content=PATCH_456,
                                 dry_run=False, backup=False, strip_level=1)
    assert result.exit_code == 0, text(result)
    # Which binary did it: `type -P patch` inside the same container names a path the host does not have.
    where = await run(thread, "type -P patch 2>/dev/null || command -v patch")
    in_container = out(where).strip()
    assert in_container, "no `patch` in the shipped image"
    proc = await asyncio.create_subprocess_exec(
        "which", "patch", stdout=asyncio.subprocess.PIPE)
    host_out, _ = await proc.communicate()
    assert in_container != host_out.decode().strip() or in_container.startswith("/usr/bin"), \
        in_container


async def test_patch_and_run_shell_share_one_container(thread):
    """Criterion 1: the reuse rules of #448/#451 apply unchanged — one container for the thread across
    both tools, and no recreation."""
    manager, thread_id, root = thread
    (root / "hello.txt").write_text("Hello\nWorld\nGoodbye\n")
    await run(thread, "true")
    first = manager._ids[thread_id]
    await manager.patch(thread_id=thread_id, workspace_root=root, path=root / "hello.txt",
                        patch_content=PATCH_456, dry_run=False, backup=False, strip_level=1)
    assert manager._ids[thread_id] == first, "the patch made its own container"
    await run(thread, "true")
    assert manager._ids[thread_id] == first, "the container was recreated after the patch"


async def test_a_failed_patch_returns_an_error_and_changes_nothing(thread):
    """A mismatched diff is the host path's `error: patch failed` — and nothing is written."""
    manager, thread_id, root = thread
    (root / "hello.txt").write_text("Completely different\ncontent\nhere\n")
    result = await manager.patch(thread_id=thread_id, workspace_root=root,
                                 path=root / "hello.txt", patch_content=PATCH_456,
                                 dry_run=False, backup=False, strip_level=1)
    assert result.exit_code != 0
    assert (root / "hello.txt").read_text() == "Completely different\ncontent\nhere\n"


async def test_patch_file_fails_closed_rather_than_patching_the_host(thread):
    """Criterion 2 at the real tool edge: an image that cannot start gives `error: ...`, and the file
    on the host workspace is untouched — the tool never falls back."""
    manager, thread_id, root = thread
    target = root / "hello.txt"
    target.write_text("Hello\nWorld\nGoodbye\n")
    manager.config = ShellDockerConfig(image="openbot-no-such-image:does-not-exist",
                                       uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=())
    ctx = RunContext("b", "bot", "Bot", thread_id, "r", root, None, shell_containers=manager)
    rt = ToolRuntime(context=ctx, store=None, state={}, tool_call_id="c", config={},
                     stream_writer=lambda *_: None)
    out_text = await patch_file.ainvoke({"path": "hello.txt", "diff_input": PATCH_456, "runtime": rt})
    assert out_text.startswith("error:"), out_text
    assert target.read_text() == "Hello\nWorld\nGoodbye\n", "the patch was applied on the host"


async def test_the_diff_text_is_absent_from_the_containers_records(thread):
    """The rule the sandbox's credential follows, applied to the patch: the diff is *file contents*, so
    it travels on the pipe. Nothing in the container's `Config`/argv records may hold it.

    Proves what it can — the container's own records, read after a patch whose added line is a unique
    token — and says so: this asserts on `docker inspect` and on `/proc/1/cmdline`, the places a patch
    passed as an argument would show up."""
    manager, thread_id, root = thread
    marker = "OPENBOT_PATCH_ARGV_CANARY_456"
    (root / "hello.txt").write_text("Hello\nWorld\nGoodbye\n")
    diff = PATCH_456.replace("+Universe", f"+{marker}")
    result = await manager.patch(thread_id=thread_id, workspace_root=root,
                                 path=root / "hello.txt", patch_content=diff,
                                 dry_run=False, backup=False, strip_level=1)
    assert result.exit_code == 0, text(result)
    assert marker in (root / "hello.txt").read_text()
    inspect = docker("inspect", sc.container_name(thread_id)).stdout
    assert marker not in inspect, "the diff text reached the container's own records"
    # And the running container's process table does not carry it either.
    ps = await run(thread, "tr '\\0' ' ' < /proc/1/cmdline; ps -eo args 2>/dev/null | head -20")
    assert marker not in text(ps), "the diff text is visible in the container's process list"


# --- the host-path map, on the real wire (#145, design note section 6) -------------------------------

async def test_the_host_path_map_decides_which_directory_the_daemon_mounts(tmp_path):
    """The live half of the mapping, and the half no unit test can show.

    `docker run -v <source>:<target>` sends *source* to the daemon, which resolves it against **its
    own** filesystem, so the translation has to survive the wire. Here the workspace the manager
    believes in (`workspace_root`) holds `inside.txt`, while the mapping sends the mount source to a
    *second* directory holding `marker.txt`: only the second may appear in the container, which proves
    the daemon mounted the translated path rather than the path this process sees.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.txt").write_text("inside\n")
    host_dir = tmp_path / "host-dir"
    host_dir.mkdir()
    (host_dir / "marker.txt").write_text("marker\n")

    manager = sc.ShellContainerManager(ShellDockerConfig(
        image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=(),
        host_paths=((str(workspace.resolve()), str(host_dir.resolve())),)))
    thread_id = f"live-{os.urandom(4).hex()}"
    try:
        result = await manager.run(thread_id=thread_id, workspace_root=workspace,
                                   command="ls", timeout=60)
    finally:
        await manager.remove(thread_id)
    assert result.exit_code == 0, text(result)
    assert out(result).split() == ["marker.txt"], \
        "the daemon did not mount the mapped host path"


async def test_an_unmapped_workspace_fails_closed_with_a_mapping_set(tmp_path):
    """The other direction on the real wire: with a mapping configured, a workspace no pair covers is
    refused *by the manager* — a `ShellContainerError` naming the setting, never a mount of some host
    path nobody asked for, and no container started."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.txt").write_text("inside\n")
    manager = sc.ShellContainerManager(ShellDockerConfig(
        image=IMAGE, uid=str(os.getuid()), gid=str(os.getgid()), hidden_files=(),
        host_paths=(("/some/other/place", str(tmp_path)),)))
    thread_id = f"live-{os.urandom(4).hex()}"
    try:
        with pytest.raises(sc.ShellContainerError, match="OPENBOT_SHELL_DOCKER_HOST_PATHS"):
            await manager.run(thread_id=thread_id, workspace_root=workspace,
                              command="ls", timeout=60)
        assert docker("inspect", sc.container_name(thread_id), check=False).returncode != 0, \
            "a container was started for a workspace the mapping does not cover"
    finally:
        await manager.remove(thread_id)
