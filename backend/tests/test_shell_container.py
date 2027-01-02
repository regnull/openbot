"""`run_shell` in a per-thread container, without Docker (#449).

These run in the default suite: everything that would touch the daemon is behind the module-level
seams (`_docker`, `_spawn`) or the config, so a machine with no Docker at all still exercises the
decisions — which arguments are built, what happens when the container will not start, and that a
timeout or a cancel stops the whole command tree rather than just the client. The checks that need a
real daemon live in `test_shell_container_live.py` under the opt-in `docker` marker.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from langchain.tools import ToolRuntime
from pydantic import ValidationError

import openbot.tools.builtin.files as files_mod
import openbot.tools.builtin.shell as shell_mod
import openbot.tools.builtin.shell_container as sc
from openbot.config import (
    DEFAULT_SHELL_DOCKER_IMAGE,
    DEFAULT_SHELL_GIT_IDENTITY,
    Settings,
    ShellDockerConfig,
)
from openbot.tools.builtin.files import patch_file
from openbot.tools.builtin.shell import run_shell
from openbot.tools.context import RunContext


def ctx(root: Path, **kw) -> RunContext:
    root.mkdir(parents=True, exist_ok=True)
    return RunContext("b", "bot", "Bot", "t-1", "r", root.resolve(), None, **kw)


def rt(root: Path, **kw) -> ToolRuntime:
    return ToolRuntime(context=ctx(root, **kw), store=None, state={}, tool_call_id="c",
                       config={}, stream_writer=lambda *_: None)


# The identity every manager in this file claims, so the startup sweep's ownership filter has
# something to compare against. A test that wants the *unattributable* case builds its own config with
# `owner=""`.
OWNER = "owner-abc123"


def manager(image: str = "test/image:1", owner: str = OWNER) -> sc.ShellContainerManager:
    return sc.ShellContainerManager(ShellDockerConfig(image=image, uid="1000", gid="1000",
                                                      hidden_files=(), owner=owner))


class FakeProc:
    """The bit of asyncio.subprocess.Process the manager's command path uses."""

    def __init__(self, out: bytes = b"", err: bytes = b"", rc: int = 0, hang: bool = False) -> None:
        self._out, self._err, self._rc, self._hang = out, err, rc, hang
        self.returncode: int | None = None
        self.killed = False
        self.started = asyncio.Event()

    async def communicate(self, _input=None):
        self.started.set()
        if self._hang:
            await asyncio.Event().wait()          # never returns; the caller's timeout fires
        self.returncode = self._rc
        return self._out, self._err

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self):
        return self.returncode


@pytest.fixture
def calls(monkeypatch):
    """Record every control command and every command client, so a test can assert on the trace."""
    seen: dict[str, list] = {"docker": [], "spawned": []}
    done: dict[str, sc._Done] = {}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        for key, value in done.items():
            if args[:len(key.split())] == tuple(key.split()):
                return value
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")

    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    return seen, done


def _is_docker(*args) -> bool:
    return args and args[0] == "docker"


# --- the switch itself (criterion 1) -------------------------------------------------------------------

def test_shell_docker_is_off_by_default(monkeypatch):
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER", raising=False)
    settings = Settings(_env_file=None)
    assert settings.shell_docker is False
    assert settings.shell_docker_config is None


def test_shell_docker_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IMAGE", "alpine:3")
    settings = Settings(_env_file=None)
    config = settings.shell_docker_config
    assert config is not None and config.image == "alpine:3"


def test_shell_docker_off_values(monkeypatch):
    for value in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("OPENBOT_SHELL_DOCKER", value)
        assert Settings(_env_file=None).shell_docker is False, value


def test_shell_docker_hidden_files_default_and_csv(monkeypatch):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert [Path(p).name for p in config.hidden_files] == ["secret.key", "mcp_token.key", ".env"]
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", "a.key, b.key")
    config = Settings(_env_file=None).shell_docker_config
    assert [Path(p).name for p in config.hidden_files] == ["a.key", "b.key"]


def test_shell_docker_is_not_runtime_editable():
    # The settings API can only set keys in TUNABLES, so leaving it out is what stops a bot from
    # switching the sandbox off with a PATCH /settings call. Both lines below are kept: the first
    # rules out a future `shell_docker_*` setting by name, the second pins the exact key.
    from openbot.runtime.app_settings import TUNABLES
    assert not [k for k in TUNABLES if k.startswith("shell_docker")]
    assert "shell_docker" not in TUNABLES


# --- the container's arguments (criteria 2 and 3) ------------------------------------------------------

def test_plan_mounts_the_thread_workspace_and_nothing_else(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    plan_config = ShellDockerConfig("img:1", "1000", "1000", ())
    plan = sc.plan_container(plan_config, "t-1", ws)
    argv = plan.argv
    assert plan.name == "openbot-shell-t-1"
    assert argv[:4] == ["run", "-d", "--name", "openbot-shell-t-1"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--init" in argv
    assert f"{ws.resolve()}:{sc.WORKSPACE}" in argv
    assert argv[argv.index("-w") + 1] == sc.WORKSPACE
    # Nothing else is mounted: no state directory exists here yet, so there is no mask. (A mask at an
    # absent path would make Docker create it on the host, in the operator's working directory.)
    assert "--tmpfs" not in argv
    # Exactly one host bind mount: the workspace. Nothing from the server's home or the state dir.
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-v"] == [f"{ws.resolve()}:{sc.WORKSPACE}"]
    assert "openbot.shell=1" in argv and "openbot.thread=t-1" in argv
    # The mask record goes on the container. It is load-bearing, not decoration: `reclaim` (after a
    # restart) and the per-command re-check both judge a container by this label, so a `docker run`
    # without it leaves a container nothing can vouch for. Its *value* is the digest of the plan built
    # here — a container whose mounts and record disagreed could not be trusted either way.
    assert argv[argv.index(f"{sc.MASK_LABEL}={sc.plan_signature(plan_config, plan.masks)}")] == \
        f"{sc.MASK_LABEL}={sc.plan_signature(plan_config, plan.masks)}", "the mask record was not passed to docker run"


def test_plan_passes_no_server_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-sentinel")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:////data/openbot.db")
    ws = tmp_path / "workspace"
    ws.mkdir()
    plan = sc.plan_container(ShellDockerConfig("img:1", "1000", "1000", ()), "t-1", ws)
    env = [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-e"]
    assert env == ["HOME=/tmp", "USER=openbot", "LOGNAME=openbot", "LANG=C.UTF-8",
                   f"PATH={sc.CONTAINER_PATH}"]
    # An env var being *set in the server* must not add a flag, so the client's environ is never read.
    assert not [e for e in env if e.startswith(("OPENAI_API_KEY=", "DATABASE_URL="))]


def test_plan_masks_the_state_dir_and_named_files(tmp_path):
    ws = tmp_path / "workspace"
    (ws / ".openbot").mkdir(parents=True)
    (ws / "secret.key").write_text("k")
    (ws / "sub").mkdir()
    (ws / "sub" / "mcp_token.key").write_text("k")
    config = ShellDockerConfig("img:1", "1000", "1000",
                               (str(ws / "secret.key"), str(ws / "sub" / "mcp_token.key"),
                                str(tmp_path / "outside.key")))
    plan = sc.plan_container(config, "t-1", ws)
    masks = [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-v"]
    assert f"/dev/null:{sc.WORKSPACE}/secret.key" in masks
    assert f"/dev/null:{sc.WORKSPACE}/sub/mcp_token.key" in masks
    # The state directory is masked wholesale by the tmpfs, so its files never need a mount of their own.
    assert f"/dev/null:{sc.WORKSPACE}/.openbot" not in masks
    # A file outside the mount is not reachable from the container, so there is nothing to mask.
    assert not [m for m in masks if "outside.key" in m]


def test_hidden_files_under_a_subdirectory_workspace_are_left_alone(tmp_path):
    # The runner hands the *thread's* directory, which is a subdirectory of WORKSPACE_ROOT by default.
    # secret.key sits beside the workspace then, not inside it, so the mount already excludes it.
    root = tmp_path / "workspace"
    (root / "thread").mkdir(parents=True)
    (root / "secret.key").write_text("k")
    config = ShellDockerConfig("img:1", "1000", "1000", (str(root / "secret.key"),))
    plan = sc.plan_container(config, "t-1", root / "thread")
    assert [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-v"] == \
        [f"{(root / 'thread').resolve()}:{sc.WORKSPACE}"]


def test_the_state_dir_is_masked_wherever_it_resolves_inside_the_mount(tmp_path):
    # A thread's working_directory may be *any* absolute path, so the state directory can sit deep
    # inside the mount (here `<app>` is a child of the mount) rather than at `/workspace/.openbot`.
    # The mask follows the resolved position instead of assuming the top of the mount.
    root = tmp_path / "workspace"
    state = root / "app" / ".openbot"
    state.mkdir(parents=True)
    (state / "secret.key").write_text("SECRET")
    config = ShellDockerConfig("img:1", "1000", "1000", (), state_dir=str(state))
    plan = sc.plan_container(config, "t-1", root)
    assert f"{sc.WORKSPACE}/app/.openbot" in plan.masks.tmpfs
    assert plan.masks.files == ()
    assert "--tmpfs" in plan.argv


def test_the_state_dir_is_masked_even_before_it_exists(tmp_path):
    # The mask is fixed when the container is created, so it cannot wait for the database (or a
    # secret.key written later) to appear: this server's own state directory is masked whether or not
    # it is there yet, and is masked as a directory rather than as an empty file.
    root = tmp_path / "workspace"
    root.mkdir()
    config = ShellDockerConfig("img:1", "1000", "1000", (), state_dir=str(root / ".openbot"))
    plan = sc.plan_container(config, "t-1", root)
    assert f"{sc.WORKSPACE}/.openbot" in plan.masks.tmpfs
    assert not (root / ".openbot").exists(), "building the plan created the state directory on the host"


def test_a_relative_hidden_name_is_resolved_against_the_mount(tmp_path, monkeypatch):
    # The documented defaults are relative names. Resolving them against the server's working
    # directory (or against the configured WORKSPACE_ROOT only) can point at a path the mount does not
    # have, and then the name vanishes without a word. Names are resolved against the mount first, so
    # `secret.key` still hides the file the command can actually see.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.key").write_text("DECOY")
    monkeypatch.chdir(elsewhere)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "secret.key").write_text("SECRET")
    config = ShellDockerConfig("img:1", "1000", "1000", ("secret.key",), workspace_root=".")
    plan = sc.plan_container(config, "t-1", root)
    masked = [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-v" and "dev/null" in plan.argv[i + 1]]
    assert f"/dev/null:{sc.WORKSPACE}/secret.key" in masked, "a relative hidden name was dropped"
    assert plan.masks.unplaced == ()


def test_a_mount_that_is_the_server_home_is_refused():
    # `working_directory="~"` is accepted by validate_workspace_directory, and mounting the whole home
    # would put dotfiles and ~/.ssh in the command's reach. That is refused rather than exposed.
    config = ShellDockerConfig("img:1", "1000", "1000", ())
    with pytest.raises(sc.ShellContainerError, match="home directory"):
        sc.plan_container(config, "t-1", Path.home())
    # A directory *inside* the home is fine: only the whole home (or an ancestor of it) is refused.
    inside = Path.home() / "openbot-shell-mount-probe"
    try:
        inside.mkdir(exist_ok=True)
        assert sc.plan_container(config, "t-1", inside).name == "openbot-shell-t-1"
    finally:
        inside.rmdir()


def test_a_mount_above_the_server_home_is_refused():
    # A thread rooted at an ancestor of `~` (say `/Users`, or `/` itself) also exposes the whole home.
    config = ShellDockerConfig("img:1", "1000", "1000", ())
    home = Path.home().resolve()
    assert home.parents, "this test needs the home directory to have a parent"
    with pytest.raises(sc.ShellContainerError, match="home directory"):
        sc.plan_container(config, "t-1", home.parents[0])


def test_the_reviewers_repro_is_masked_end_to_end_through_the_real_config(tmp_path, monkeypatch):
    """The reviewer's repro: `OPENBOT_ROOT_DIRECTORY=<app>` and a thread whose working_directory is
    `<app>`'s **parent**, so the state dir lands at `/workspace/<app>/.openbot` and the old fixed
    top-of-mount mask missed it. `PROD-SECRET-KEY` was readable. Built from `Settings` — the real
    config path — not a hand-fed `ShellDockerConfig`, so the wiring in `shell_docker_config` is
    covered too."""
    app = tmp_path / "app"
    state = app / ".openbot"
    state.mkdir(parents=True)
    (state / "secret.key").write_text("PROD-SECRET-KEY")
    (tmp_path / "secret.key").write_text("PROD-SECRET-KEY")
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(app))
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    # The thread's directory is the app's parent, i.e. the whole mount.
    plan = sc.plan_container(config, "t-1", tmp_path)
    assert f"{sc.WORKSPACE}/app/.openbot" in plan.masks.tmpfs, \
        "the resolved state directory was not masked where it actually lands"
    assert plan.masks.unplaced == (), "the default hidden names could not be placed"
    # And the relative defaults resolve to the workspace the command can see.
    masked = {plan.argv[i + 1] for i, a in enumerate(plan.argv)
              if a == "-v" and plan.argv[i + 1].startswith("/dev/null:")}
    assert {f"/dev/null:{sc.WORKSPACE}/secret.key"} <= masked


def test_a_relative_hidden_name_masks_every_base_that_exists(tmp_path, monkeypatch):
    # A relative name is resolved against three bases on purpose (`_placements`), and more than one of
    # them can exist under the mount at once: the README's Docker/testing snippets run the server from
    # `backend/`, so a `.env` at the mount root *and* one in the server's own directory both sit inside
    # the mount. Masking only the first placement leaves the other copy readable — and `.env` holds the
    # provider keys.
    server_dir = tmp_path / "backend"
    server_dir.mkdir()
    (server_dir / ".env").write_text("OPENAI_API_KEY=sk-in-the-server-dir")
    root = tmp_path
    (root / ".env").write_text("OPENAI_API_KEY=sk-at-the-mount-root")
    monkeypatch.chdir(server_dir)
    config = ShellDockerConfig("img:1", "1000", "1000", (".env",), workspace_root=".")
    plan = sc.plan_container(config, "t-1", root)
    masked = {plan.argv[i + 1] for i, a in enumerate(plan.argv)
              if a == "-v" and plan.argv[i + 1].startswith("/dev/null:")}
    assert {f"/dev/null:{sc.WORKSPACE}/.env",
            f"/dev/null:{sc.WORKSPACE}/backend/.env"} <= masked, \
        "only one placement of a relative hidden name was masked"


def test_a_placement_covered_by_a_tmpfs_does_not_abandon_the_name(tmp_path, monkeypatch):
    # `covered()` is a fact about *one placement*, not about the configured name. A relative name has
    # several placements and the first can already sit under a tmpfs — the conventional `<mount>/.openbot`
    # is masked whenever a state directory is there — while a later placement (the server's own
    # directory, `<mount>/backend/.openbot` in the layout the README's `cd backend` snippets produce) is
    # not covered at all. Abandoning the name's remaining placements on the first covered one leaves the
    # copy the name was configured to hide readable inside the container.
    root = tmp_path / "workspace"
    backend = root / "backend"
    deep = backend / ".openbot"
    deep.mkdir(parents=True)
    (deep / "secret.key").write_text("SECOND-INSTANCE-KEY")
    (root / ".openbot").mkdir()
    (root / ".openbot" / "secret.key").write_text("FIRST")
    monkeypatch.chdir(backend)
    config = ShellDockerConfig("img:1", "1000", "1000", (".openbot",))
    plan = sc.plan_container(config, "t-1", root)
    assert f"{sc.WORKSPACE}/.openbot" in plan.masks.tmpfs        # the conventional state directory
    assert f"{sc.WORKSPACE}/backend/.openbot" in plan.masks.tmpfs, \
        "a placement already covered by a tmpfs abandoned the name's other placements"
    assert plan.masks.unplaced == ()


def test_a_mount_that_is_the_state_directory_is_refused(tmp_path):
    # If the thread's own working directory *is* the state directory, masking it wholesale would
    # leave nothing to run the command in, and masking part of it would leak the rest. Fail closed.
    root = tmp_path / "workspace"
    root.mkdir()
    config = ShellDockerConfig("img:1", "1000", "1000", (), state_dir=str(root))
    with pytest.raises(sc.ShellContainerError, match="state directory"):
        sc.plan_container(config, "t-1", root)


def test_an_absent_hidden_file_is_not_masked_and_not_created(tmp_path):
    # A mask at an absent path makes Docker *create* it on the host (a mode-000 file, parents and
    # all), leaving a stray file in the operator's workspace. Nothing there means nothing to hide.
    ws = tmp_path / "workspace"
    ws.mkdir()
    plan = sc.plan_container(ShellDockerConfig("img:1", "1000", "1000", ("absent.key",)), "t-1", ws)
    assert plan.masks == sc.ContainerMasks((), (), ())
    assert not (ws / "absent.key").exists(), "building the plan created the file on the host"


def test_a_hidden_name_that_resolves_to_no_path_is_refused(tmp_path):
    # The fail-closed half of the masking rule. A configured name that cannot be turned into a host
    # path at all would hide nothing while the operator believes the file is masked. Starting a
    # container that quietly ignores a request to hide a secret is the bug; refusing it is loud and
    # reversible (correct the name, or drop it).
    #
    # `container_masks` reaches this state only when *no* base resolves the name. An embedded NUL is
    # the shortest real example (`Path.resolve` rejects it), which is why the config is built here
    # directly: the `OPENBOT_SHELL_DOCKER_HIDDEN_FILES` environment variable cannot carry a NUL, and
    # `validation_alias` makes it the only source `Settings` accepts a name from. What is under test
    # is `plan_container`'s refusal, not how the name got into the config.
    ws = tmp_path / "workspace"
    ws.mkdir()
    with pytest.raises(sc.ShellContainerError, match="could not be resolved"):
        sc.plan_container(ShellDockerConfig("img:1", "1000", "1000", ("bad\0name",)), "t-1", ws)
    # And the masks really do carry the name, so the refusal is not passing by accident.
    assert sc.container_masks(ShellDockerConfig("img:1", "1000", "1000", ("bad\0name",)), ws) == \
        sc.ContainerMasks((), (), ("bad\0name",))


def test_a_hidden_name_outside_the_mount_is_not_an_error(tmp_path):
    # The other side of the same boundary, so the refusal above is not over-broad: a name that *does*
    # resolve, but sits outside the mount, is not an error — nothing there is reachable from inside, so
    # there is nothing to hide and the plan is built without a mask for it.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "elsewhere.key").write_text("k")
    ws = tmp_path / "workspace"
    ws.mkdir()
    config = ShellDockerConfig("img:1", "1000", "1000", (str(outside / "elsewhere.key"),))
    plan = sc.plan_container(config, "t-1", ws)
    assert plan.masks == sc.ContainerMasks((), (), ())
    assert plan.masks.unplaced == ()


def test_the_servers_own_key_file_is_masked_where_it_lands_in_the_mount(tmp_path, monkeypatch):
    """The reviewer's repro, in the *default* layout: no root directory, so the state directory is
    `<cwd>/.openbot` (derived from the default database URL) while `secret_key_file` defaults to
    `<cwd>/secret.key` — beside it, not inside it. A thread whose working directory is `<cwd>` then
    has the key inside the mount, where the state-directory tmpfs does not cover it.

    `hidden_files` is cleared here on purpose: the default hidden names would cover `secret.key`
    anyway, which hid the defect. The server's own key must be masked as a property of the *server*,
    not of how the operator configured a workspace-mask list — otherwise customising (or clearing)
    `OPENBOT_SHELL_DOCKER_HIDDEN_FILES` silently exposes it. Driven through `Settings`, so the
    `shell_docker_config` wiring is covered too, not just a hand-fed dataclass."""
    server = tmp_path / "myproject"
    server.mkdir()
    (server / ".openbot").mkdir()
    (server / "secret.key").write_text("PROD-SECRET-KEY")
    monkeypatch.chdir(server)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", "")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.hidden_files == ()
    plan = sc.plan_container(config, "t-1", server)
    assert f"{sc.WORKSPACE}/secret.key" in plan.masks.files, \
        "the server's own key file was not masked beside the state directory"
    assert plan.masks.tmpfs == (f"{sc.WORKSPACE}/.openbot",)


def test_an_absent_secret_key_file_is_not_masked(tmp_path):
    # Same rule as any other mask: masking a path that does not exist would make Docker create it on
    # the host, which would also stop the server from ever generating its key there.
    server = tmp_path / "myproject"
    server.mkdir()
    config = ShellDockerConfig("img:1", "1000", "1000", (),
                               secret_files=(str(server / "secret.key"),))
    plan = sc.plan_container(config, "t-1", server)
    assert plan.masks == sc.ContainerMasks((), (), ())
    assert not (server / "secret.key").exists(), "building the plan created the key on the host"


def test_an_absolute_secret_key_file_nested_in_the_mount_is_masked(tmp_path, monkeypatch):
    """The reviewer's exact blocker-1 shape: `SECRET_KEY_FILE` set to an *absolute* path one level
    down inside the mount (`<mount>/keys/fernet.key`), which no relative hidden name can reach. The
    key is the server's own, resolved by the server, so it must be masked regardless of what
    `hidden_files` happens to list."""
    mount = tmp_path / "mount"
    proj = mount / "myproject"
    (proj / "keys").mkdir(parents=True)
    (proj / ".openbot").mkdir()
    key = proj / "keys" / "fernet.key"
    key.write_text("PROD-FERNET-KEY")
    monkeypatch.chdir(proj)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HIDDEN_FILES", "")   # nothing else may account for it
    monkeypatch.setenv("SECRET_KEY_FILE", str(key))
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert str(key.resolve()) in [str(Path(p).resolve()) for p in config.secret_files], \
        "the absolute SECRET_KEY_FILE was not resolved into secret_files"
    plan = sc.plan_container(config, "t-1", mount)
    assert f"{sc.WORKSPACE}/myproject/keys/fernet.key" in plan.masks.files, \
        "a nested absolute key file was readable inside the container"
    assert f"/dev/null:{sc.WORKSPACE}/myproject/keys/fernet.key" in plan.argv, "no file mask was planned"


def test_a_secret_file_already_hidden_by_the_state_dir_is_not_masked_twice(tmp_path):
    # With a root directory the key lives *inside* the state directory, which the tmpfs already
    # replaces wholesale; a second file mount there would be redundant (and is not emitted).
    root = tmp_path / "workspace"
    state = root / ".openbot"
    state.mkdir(parents=True)
    key = state / "secret.key"
    key.write_text("K")
    config = ShellDockerConfig("img:1", "1000", "1000", (), state_dir=str(state),
                               secret_files=(str(key),))
    plan = sc.plan_container(config, "t-1", root)
    assert plan.masks.tmpfs == (f"{sc.WORKSPACE}/.openbot",)
    assert plan.masks.files == ()


def test_a_relative_hidden_name_is_resolved_against_the_servers_working_directory(tmp_path, monkeypatch):
    # The reviewer's `~/src` mount over a backend in `~/src/myproject`: the server reads `.env` from
    # its own working directory, which is *inside* the mount, so the relative default must be looked
    # for there too — resolving only against the mount root and WORKSPACE_ROOT missed it.
    app = tmp_path / "src" / "myproject"
    app.mkdir(parents=True)
    (app / ".env").write_text("OPENAI_API_KEY=sk-live")
    monkeypatch.chdir(app)
    mount = tmp_path / "src"
    plan = sc.plan_container(ShellDockerConfig("img:1", "1000", "1000", (".env",)), "t-1", mount)
    assert f"{sc.WORKSPACE}/myproject/.env" in plan.masks.files, \
        "a relative hidden name was not resolved against the server's working directory"
    assert f"/dev/null:{sc.WORKSPACE}/myproject/.env" in plan.argv, "no file mask was planned"
    assert plan.masks.unplaced == ()


def test_readiness_checks_for_bash_and_setsid(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    argv = sc.plan_container(ShellDockerConfig("img:1", "1000", "1000", ()), "t-1", ws).argv
    assert argv[-5:-3] == ["--entrypoint", "sh"]
    assert argv[-3] == "img:1"
    assert "command -v bash" in argv[-1] and "command -v setsid" in argv[-1]


# --- running a command ---------------------------------------------------------------------------------

async def test_run_runs_the_command_in_the_container(tmp_path, monkeypatch, calls):
    seen, _ = calls
    proc = FakeProc(b"hello\n", b"", 0)

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        return proc

    monkeypatch.setattr(sc, "_spawn", fake_spawn)
    ws = tmp_path / "workspace"
    mgr = manager()
    result = await mgr.run(thread_id="t-1", workspace_root=ws, command="echo hello", timeout=5)
    assert (result.exit_code, result.stdout, result.stderr) == (0, b"hello\n", b"")
    argv = seen["spawned"][0]
    assert argv[0] == "exec"
    assert argv[argv.index("--user") + 1] == "1000:1000"
    assert argv[argv.index("--workdir") + 1] == sc.WORKSPACE
    # The command is the last argument, and it is run through setsid so it leads its own group.
    assert argv[-1] == "echo hello"
    assert "setsid" in argv and "--wait" in argv
    # The server's own environment is never handed to the command.
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-e"] == \
        ["HOME=/tmp", "USER=openbot", "LOGNAME=openbot", "LANG=C.UTF-8", f"PATH={sc.CONTAINER_PATH}"]


async def test_run_uses_the_threads_cwd_inside_the_workspace(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    (ws / "sub").mkdir(parents=True)
    await manager().run(thread_id="t-1", workspace_root=ws, command="pwd", timeout=5,
                        cwd=ws / "sub")
    assert seen["spawned"][0][seen["spawned"][0].index("--workdir") + 1] == f"{sc.WORKSPACE}/sub"


async def _ok(seen, argv):
    seen["spawned"].append(argv)
    return FakeProc(b"", b"", 0)


async def test_container_is_reused_across_commands(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    for _ in range(3):
        await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert len([c for c in seen["docker"] if c[0] == "run"]) == 1


async def test_a_key_file_that_appears_later_replaces_the_container(tmp_path, monkeypatch, calls):
    """Blocker 1's fix, without a daemon: the masks of a container are fixed when it is created, but
    the server writes `secret.key` lazily — on the first secret it stores. A command run before the key
    existed must therefore *not* reuse that container once the key is there, or the key is readable
    inside a running container while the plan says it is hidden."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    ws.mkdir()
    key = ws / "secret.key"
    mgr = sc.ShellContainerManager(ShellDockerConfig(image="img:1", uid="1000", gid="1000",
                                                      hidden_files=(), secret_files=(str(key),)))
    # First command: no key yet, so the plan has nothing to mask and the container is made that way.
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    first_argv = next(c for c in seen["docker"] if c[0] == "run")
    assert not [a for a in first_argv if a.startswith("/dev/null:")], \
        "a mask was created for a key file that does not exist yet (Docker would create it on the host)"
    assert not key.exists(), "building the plan created the key file on the host"
    # The server stores its first secret; the key file now exists inside the mount.
    key.write_text("PROD-SECRET-KEY")
    seen["docker"].clear()
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    runs = [c for c in seen["docker"] if c[0] == "run"]
    assert len(runs) == 1, "the stale container was reused instead of being replaced"
    assert f"/dev/null:{sc.WORKSPACE}/secret.key" in runs[0], "the new key file was not masked"
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]], \
        "the container that predates the key file was not removed"
    assert key.read_text() == "PROD-SECRET-KEY", "the real key file on the host was changed"


async def test_a_container_whose_masks_still_match_is_reused(tmp_path, monkeypatch, calls):
    # The other half: re-planning on every command must not make every command recreate the container.
    # Nothing about the mount changed between these two commands, so the second reuses the first.
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "secret.key").write_text("k")
    mgr = sc.ShellContainerManager(ShellDockerConfig(image="img:1", uid="1000", gid="1000",
                                                      hidden_files=(),
                                                      secret_files=(str(ws / "secret.key"),)))
    for _ in range(3):
        await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert len([c for c in seen["docker"] if c[0] == "run"]) == 1
    assert not [c for c in seen["docker"] if c[0] == "rm" and c[1] == "-f"]


async def test_two_threads_get_two_containers(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    await mgr.run(thread_id="t-2", workspace_root=ws, command="true", timeout=5)
    runs = [c for c in seen["docker"] if c[0] == "run"]
    assert sorted(c[c.index("--name") + 1] for c in runs) == ["openbot-shell-t-1", "openbot-shell-t-2"]


async def test_a_dead_container_is_recreated(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    seen["docker"].clear()                                   # the container disappears while idle
    monkeypatch.setattr(sc, "_docker", _inspect_says_dead(seen))
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert [c[0] for c in seen["docker"] if c[0] == "run"] == ["run"]


def _inspect_says_dead(seen):
    """The cached container is gone (`inspect` fails); the replacement inspects as running."""
    state = {"recreated": False}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "inspect":
            if state["recreated"]:
                return sc._Done(0, "true\n", "")
            return sc._Done(1, "", "Error: No such container")
        if args[0] == "run":
            state["recreated"] = True
            return sc._Done(0, "newid\n", "")
        return sc._Done(0, "", "")
    return fake_docker


# --- fails closed (criterion 4) ------------------------------------------------------------------------

async def test_missing_docker_binary_fails_closed(tmp_path, monkeypatch):
    """A host with no `docker` at all is an error result, not a host run. Exercises the real
    conversion in `_docker`, so removing it (letting FileNotFoundError escape) fails this test."""
    async def no_binary(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_binary)
    with pytest.raises(sc.ShellContainerError, match="docker is not available"):
        await manager().run(thread_id="t-1", workspace_root=tmp_path, command="true", timeout=5)


async def test_bad_image_fails_closed(tmp_path, monkeypatch, calls):
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(125, "", "Unable to find image 'nope:1' locally")
        if args[0] == "inspect":
            return sc._Done(1, "", "Error: No such container")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)

    async def no_spawn(*args):
        raise AssertionError("the command must not be started when the container will not start")
    monkeypatch.setattr(sc, "_spawn", no_spawn)
    with pytest.raises(sc.ShellContainerError, match="Unable to find image"):
        await manager("nope:1").run(thread_id="t-1", workspace_root=tmp_path, command="true", timeout=5)


async def test_image_that_cannot_run_our_command_fails_closed(tmp_path, monkeypatch, calls):
    seen, _ = calls
    state = {"inspections": 0}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            state["inspections"] += 1
            return sc._Done(0, "false\n", "")      # the readiness check exited at once
        if args[0] == "logs":
            return sc._Done(0, "", "openbot: this image needs bash and setsid\n")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    with pytest.raises(sc.ShellContainerError, match="needs bash and setsid"):
        await manager("busybox").run(thread_id="t-1", workspace_root=tmp_path, command="true", timeout=5)
    # The half-started container is not left behind, and the command never ran.
    assert ["rm", "-f", "cid"] in [list(c) for c in seen["docker"]]


async def test_a_path_docker_cannot_share_fails_closed(tmp_path, monkeypatch, calls):
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(125, "", "docker: Error response from daemon: Mounts denied: "
                                     "The path /usr/share/doc is not shared from the host")
        return sc._Done(1, "", "Error: No such container")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    with pytest.raises(sc.ShellContainerError, match="Mounts denied"):
        await manager().run(thread_id="t-1", workspace_root=tmp_path, command="true", timeout=5)


async def test_run_shell_returns_an_error_and_never_runs_on_the_host(tmp_path, monkeypatch):
    """The whole point of the mode: a container that will not start is an error, not a fallback."""
    host_calls = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        host_calls.append(args)
        return await real(*args, **kwargs)

    async def no_docker(*args, **kwargs):
        raise sc.ShellContainerError("docker is not available")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    monkeypatch.setattr(sc, "_docker", no_docker)
    r = rt(tmp_path, shell_containers=manager())
    out = await run_shell.ainvoke({"command": "touch ran", "runtime": r})
    assert out.startswith("error:") and "docker is not available" in out
    assert not (tmp_path / "ran").exists()
    assert not [c for c in host_calls if c[0] in ("bash", "sh")]


async def test_run_shell_without_the_mode_still_runs_on_the_host(tmp_path, monkeypatch):
    from openbot.tools.builtin.workspace import cap
    monkeypatch.setattr(shell_mod, "cap", cap)
    out = await run_shell.ainvoke({"command": "echo host", "runtime": rt(tmp_path)})
    assert "exit code: 0" in out and "host" in out


async def test_run_shell_reports_the_container_output_in_the_host_format(tmp_path, monkeypatch, calls):
    seen, _ = calls

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        return FakeProc(b"out\n", b"err\n", 3)
    monkeypatch.setattr(sc, "_spawn", fake_spawn)
    out = await run_shell.ainvoke({"command": "false", "runtime": rt(tmp_path, shell_containers=manager())})
    assert out.startswith("exit code: 3")
    assert "stdout:\nout" in out and "stderr:\nerr" in out


# --- timeout and cancel stop the tree (criterion 5) ----------------------------------------------------

async def test_timeout_kills_the_process_group_inside_the_container(tmp_path, monkeypatch, calls):
    seen, _ = calls
    proc = FakeProc(hang=True)

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        return proc
    monkeypatch.setattr(sc, "_spawn", fake_spawn)
    pgid_file = ""

    async def fake_docker(*args, **kwargs):
        nonlocal pgid_file
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        if args[:2] == ("exec", "cid") and args[2] == "cat":
            pgid_file = args[3]
            return sc._Done(0, "4321\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    # The wrapper writes its pgid into the file the exec argv names, so record that path too.
    result = await manager().run(thread_id="t-1", workspace_root=tmp_path, command="sleep 300",
                                 timeout=0.05)
    assert result.timed_out is True
    assert result.exit_code == -1
    assert [list(c) for c in seen["docker"] if c[:2] == ("exec", "cid")] == \
        [["exec", "cid", "cat", pgid_file],
         ["exec", "cid", "sh", "-c", "kill -s KILL -- -4321"],
         ["exec", "cid", "sh", "-c", "kill -s 0 -- -4321"]]
    assert pgid_file.startswith("/tmp/openbot-exec-")


async def test_timeout_removes_the_container_when_the_group_cannot_be_killed(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _hang(seen, a))

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        if args[:2] == ("exec", "cid") and args[2] == "cat":
            return sc._Done(0, "4321\n", "")
        if args[2:4] == ["sh", "-c"] and "kill -s KILL" in args[4]:
            return sc._Done(1, "", "sh: kill: No such process")   # the tree is already gone
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    await manager().run(thread_id="t-1", workspace_root=tmp_path, command="sleep 300", timeout=0.05)
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]


async def _hang(seen, argv):
    seen["spawned"].append(argv)
    return FakeProc(hang=True)


async def test_an_unreadable_pgid_removes_the_container(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _hang(seen, a))

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        if args[:2] == ("exec", "cid") and args[2] == "cat":
            return sc._Done(1, "", "cat: /tmp/x.pgid: No such file or directory")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    await manager().run(thread_id="t-1", workspace_root=tmp_path, command="sleep 300", timeout=0.05)
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]


async def test_cancel_stops_the_tree_and_propagates(tmp_path, monkeypatch, calls):
    seen, _ = calls
    started = asyncio.Event()

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        proc = FakeProc(hang=True)

        async def communicate(_input=None):
            started.set()
            await asyncio.Event().wait()
        proc.communicate = communicate
        return proc
    monkeypatch.setattr(sc, "_spawn", fake_spawn)

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        if args[:2] == ("exec", "cid") and args[2] == "cat":
            return sc._Done(0, "4321\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)

    task = asyncio.create_task(manager().run(thread_id="t-1", workspace_root=tmp_path,
                                             command="sleep 300", timeout=60))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ["exec", "cid", "sh", "-c", "kill -s KILL -- -4321"] in [list(c) for c in seen["docker"]]


async def test_run_shell_reports_a_timeout_as_an_error(tmp_path, monkeypatch, calls):
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _hang(seen, a))

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        if args[:2] == ("exec", "cid") and args[2] == "cat":
            return sc._Done(0, "4321\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    out = await run_shell.ainvoke({"command": "sleep 300", "timeout": 1,
                                   "runtime": rt(tmp_path, shell_containers=manager())})
    assert out == "error: command timed out after 1s"


# --- lifecycle: reclaim and thread delete --------------------------------------------------------------

class FakeServices:
    def __init__(self, services, manager_):
        self._services = services
        self.shell_containers = manager_

    def __getattr__(self, name):
        return getattr(self._services, name)


async def test_reclaim_adopts_live_threads_and_removes_orphans(services, monkeypatch, calls):
    seen, _ = calls
    from openbot.db.models import Thread
    async with services.session_factory() as session:
        session.add(Thread(id="live-thread", kind="chat", title="t", default_bot_actor_id=None))
        await session.commit()

    mgr = manager()
    # What a container of this config hiding this mount records in its `MASK_LABEL` label. The fake
    # answers the mask-label probe (`_masks_of`, which asks for that label *alone*) with exactly that,
    # so the adoption is judged the way the real one is.
    signature = sc.plan_signature(mgr.config, sc.plan_masks(mgr.config, services.settings.workspace_root))

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, f"aaa|live-thread|{OWNER}\nbbb|gone-thread|{OWNER}\n", "")
        if args[0] == "inspect":
            if any(sc.MASK_LABEL in a for a in args):
                return sc._Done(0, f"{signature}\n", "")
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    services.shell_containers = mgr
    await sc.reclaim(services)
    assert mgr._ids == {"live-thread": "aaa"}
    assert ["rm", "-f", "bbb"] in [list(c) for c in seen["docker"]]
    # The adopted container is reused, not recreated, by the thread's next command.
    seen["docker"].clear()
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    await mgr.run(thread_id="live-thread", workspace_root=services.settings.workspace_root,
                  command="true", timeout=5)
    assert not [c for c in seen["docker"] if c[0] == "run"]


async def test_reclaim_removes_a_container_that_records_no_masks(services, monkeypatch, calls):
    """A container from before the mask record existed — or one whose label cannot be read — cannot be
    shown to hide what the plan asks for, and what the filesystem holds may have changed while the
    server was down (the key file, again). It is replaced rather than adopted."""
    seen, _ = calls
    from openbot.db.models import Thread
    async with services.session_factory() as session:
        session.add(Thread(id="live-thread", kind="chat", title="t", default_bot_actor_id=None))
        await session.commit()

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, f"aaa|live-thread|{OWNER}\n", "")
        if args[0] == "inspect":
            if any(sc.MASK_LABEL in a for a in args):
                return sc._Done(0, "\n", "")                # no recorded masks
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    mgr = manager()
    services.shell_containers = mgr
    await sc.reclaim(services)
    assert mgr._ids == {}, "a container with no mask record was adopted instead of replaced"
    assert ["rm", "-f", "aaa"] in [list(c) for c in seen["docker"]]


async def test_reclaim_is_a_no_op_without_the_mode(services, monkeypatch):
    calls = []
    monkeypatch.setattr(sc, "_docker", lambda *a, **k: calls.append(a))
    services.shell_containers = None
    await sc.reclaim(services)
    await sc.remove_thread(services, "t-1")
    assert calls == []


async def test_deleting_a_thread_removes_its_container(services, monkeypatch, calls):
    seen, _ = calls
    mgr = manager()
    services.shell_containers = mgr
    mgr.adopt("t-1", "cid")
    await sc.remove_thread(services, "t-1")
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]
    assert mgr._ids == {}


async def test_a_container_that_is_not_ours_is_replaced(tmp_path, monkeypatch, calls):
    seen, _ = calls
    state = {"inspected": False, "removed": False}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run" and not state["removed"]:
            return sc._Done(125, "", "Conflict. The container name is already in use")
        if args[0] == "inspect":
            state["inspected"] = True
            # The name-conflict probe asks for the label; the liveness probe for State.Running only.
            if any("Labels" in a for a in args):
                # Someone else's container has our name; the thread label does not match.
                return sc._Done(0, "true|some-other-thread\n", "")
            return sc._Done(0, "true\n", "")
        if args[0] == "rm":
            state["removed"] = True
            return sc._Done(0, "", "")
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    running = await manager()._ensure("t-1", tmp_path)
    assert running == "cid"
    trace = [list(c) for c in seen["docker"]]
    assert ["rm", "-f", "openbot-shell-t-1"] in trace
    # The stranger was removed and then our container was started in its place.
    assert trace.index(["rm", "-f", "openbot-shell-t-1"]) < \
        len(trace) - 1 - trace[::-1].index([c for c in trace if c[0] == "run"][-1])


def _adopting_fake(seen, recorded: str):
    """A `_docker` where the first `docker run` loses the name to a leftover container of *our* thread
    (so it is adopted), the container records `recorded` in its mask label, and the run after a
    removal succeeds. `calls`' own fake handles the rest.

    Modelled on the real path: `_create` sees `run` fail, `_adopt_named` inspects the name and finds
    our own thread label with the container running, and `_masks_of` reads the label back."""
    state = {"run": 0}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            state["run"] += 1
            if state["run"] == 1:
                return sc._Done(125, "", "Conflict. The container name is already in use")
            return sc._Done(0, "remade\n", "")
        if args[0] == "inspect":
            if any(sc.MASK_LABEL in a for a in args):
                return sc._Done(0, f"{recorded}\n", "") if recorded else sc._Done(0, "\n", "")
            if any("Labels" in a for a in args):
                return sc._Done(0, "true|t-1\n", "")       # our own thread: adopt, do not remove here
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    return fake_docker


async def test_an_adopted_container_with_stale_masks_is_remade_before_the_first_command(
        tmp_path, monkeypatch, calls):
    """Blocker B, without a daemon. A container left behind by an earlier process (or one a crash left
    between `docker run` and the startup `reclaim`) is adopted when the name is taken — but the manager
    holds no record for it, so the in-process check cannot judge it. Its *own* mask record must be
    compared with this command's plan before it is used: it may have been made before a key file
    existed, and then this first command would run where the plan says the key is hidden while the key
    is there. `reclaim` already refuses to adopt on the strength of an unreadable record; the first
    command must not be a weaker judge than startup."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_docker", _adopting_fake(seen, recorded="stale-signature"))
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = manager()
    assert mgr._signatures == {}, "a fresh manager must hold no record for this thread"
    container_id = await mgr._ensure("t-1", ws)
    assert container_id != "openbot-shell-t-1", \
        "the first command ran in the stale container that was adopted by name"
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]], \
        "the adopted container that records other masks was not removed"
    assert len([c for c in seen["docker"] if c[0] == "run"]) == 2, \
        "the container was not made again from this command's plan"
    # And the record kept is the plan the replacement was really made from, not the stale one.
    assert mgr._signatures["t-1"] == sc.plan_signature(mgr.config, sc.plan_masks(mgr.config, ws))


async def test_an_adopted_container_that_records_no_masks_is_remade_before_the_first_command(
        tmp_path, monkeypatch, calls):
    """The label-less case: an unreadable record cannot be shown to hide what the plan asks for, which
    is exactly why `reclaim` removes such a container instead of adopting it. Trusting it here for the
    first command would make the driver stricter at startup than during a run."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_docker", _adopting_fake(seen, recorded=""))
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = manager()
    container_id = await mgr._ensure("t-1", ws)
    assert container_id != "openbot-shell-t-1", \
        "the first command ran in a container that records no masks at all"
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]
    assert mgr._signatures["t-1"] == sc.plan_signature(mgr.config, sc.plan_masks(mgr.config, ws))


# --- the network policy (#450, criteria 2-4) ----------------------------------------------------------

def egress_manager(image: str = "img:1", network: str = "egress",
                   allow_hosts: tuple[str, ...] = ("github.com", "pypi.org")) -> sc.ShellContainerManager:
    return sc.ShellContainerManager(ShellDockerConfig(image=image, uid="1000", gid="1000",
                                                      hidden_files=(), network=network,
                                                      allow_hosts=allow_hosts))


def test_the_network_mode_defaults_to_none(monkeypatch, tmp_path):
    """Criterion 1: off unless asked for. The default has to be the closed mode on every layer — the
    settings default, the resolved config, and the `docker run` args a config built with nothing set
    produces — because a container created in the wrong mode is a container that reaches the LAN."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_NETWORK", raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.network == "none"
    ws = tmp_path / "workspace"
    ws.mkdir()
    argv = sc.plan_container(config, "t-1", ws).argv
    assert argv[argv.index("--network") + 1] == "none"
    assert "http_proxy" not in " ".join(argv)


def test_the_network_mode_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_NETWORK", "egress")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_ALLOW_HOSTS", "github.com, example.org")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert config.network == "egress"
    assert config.allow_hosts == ("github.com", "example.org")


@pytest.mark.parametrize("value", ["", "none", "none ", "NONE", "off", "0", "false"])
def test_off_spellings_all_mean_no_route_out(monkeypatch, value):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_NETWORK", value)
    assert Settings(_env_file=None).shell_docker_config.network == "none"


def test_an_unusable_network_mode_is_refused_at_startup(monkeypatch):
    """A mode this version cannot enforce must not be quietly read as "none" *or* be allowed through:
    the operator would then hold a container whose reachability is not what they configured."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_NETWORK", "open")
    with pytest.raises(Exception, match="OPENBOT_SHELL_DOCKER_NETWORK"):
        Settings(_env_file=None)


def test_the_allow_hosts_default_is_applied_when_unset(monkeypatch):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_ALLOW_HOSTS", raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert "github.com" in config.allow_hosts and "pypi.org" in config.allow_hosts


def test_egress_plan_joins_the_internal_network_and_points_tools_at_the_proxy(tmp_path):
    """What the container is given in the egress mode: the internal network (not a bridge), and the
    proxy variables that make the one allowed route usable. The network is what confines; the
    variables are what let an allowed host be reached without configuring every tool."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    plan = sc.plan_container(egress_manager().config, "t-1", ws)
    argv = plan.argv
    assert argv[argv.index("--network") + 1] == "openbot-egress"
    assert "none" not in [argv[argv.index("--network") + 1]]
    env = {argv[i + 1].split("=", 1)[0]: argv[i + 1].split("=", 1)[1]
           for i, a in enumerate(argv) if a == "-e" and "=" in argv[i + 1]}
    url = f"http://{sc.PROXY_ALIAS}:{sc.EGRESS_PORT}"
    assert env["https_proxy"] == env["HTTPS_PROXY"] == url
    assert env["http_proxy"] == url and env["all_proxy"] == url
    # NO_PROXY is cleared rather than left to the image: an image that sets `NO_PROXY=*` would
    # otherwise let a command bypass the proxy entirely and go out over the (internal) network's
    # non-existent route — a confusing failure at best. It is pinned empty here.
    assert env["no_proxy"] == "" and env["NO_PROXY"] == ""


def test_the_network_mode_is_part_of_the_container_signature(tmp_path):
    """Criterion: a container made in one mode is never reused in the other. The mode is folded into
    the same digest a container records, so the existing "record and compare, remake on a mismatch"
    mechanism covers it — not a second, parallel one that could disagree with the first."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    masks = sc.plan_masks(ShellDockerConfig("img:1", "1000", "1000", ()), ws)
    off = sc.plan_signature(ShellDockerConfig("img:1", "1000", "1000", (), network="none"), masks)
    on = sc.plan_signature(egress_manager().config, masks)
    assert off != on, "a container made with the mode off would be reused with the mode on"
    # The label docker run is given is that same digest, so what a container records is the plan it
    # was really made from.
    assert f"{sc.MASK_LABEL}={on}" in sc.plan_container(egress_manager().config, "t-1", ws).argv
    # And a changed allowlist is a changed plan too: the proxy serves a different policy.
    wider = egress_manager(allow_hosts=("github.com", "pypi.org", "example.org"))
    assert sc.plan_signature(wider.config, masks) != on


async def test_switching_the_mode_on_remakes_a_container_made_with_it_off(tmp_path, monkeypatch, calls):
    """The end of that story: a thread whose first command ran with the mode off must not keep that
    container when the operator turns egress on, and vice versa."""
    seen, done = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    # The egress mode's network check and its proxy, which are not what this test is about.
    done["network inspect"] = sc._Done(0, "true\n", "")
    done["network connect"] = sc._Done(0, "", "")
    ws = tmp_path / "workspace"
    ws.mkdir()
    manager_off = sc.ShellContainerManager(ShellDockerConfig("img:1", "1000", "1000", ()))
    manager_on = egress_manager()
    await manager_off.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    # The same thread's container, judged by a manager whose plan asks for egress: the recorded
    # signature differs, so the container is replaced rather than reused.
    manager_on.adopt("t-1", "openbot-shell-t-1",
                     sc.plan_signature(manager_off.config, sc.plan_masks(manager_off.config, ws)))
    seen["docker"].clear()
    await manager_on.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    runs = [c for c in seen["docker"] if c[0] == "run" and sc.container_name("t-1") in c]
    assert len(runs) == 1, "a container made with the mode off was reused in egress mode"
    assert runs[0][list(runs[0]).index("--network") + 1] == "openbot-egress"


async def test_a_missing_egress_network_refuses_the_command(tmp_path, monkeypatch):
    """Criterion: fail closed. No network means no container, and the error names the exact command
    that fixes it — never a silent fall back to the host or to an unconfined container."""
    seen = []

    async def fake_docker(*args, **kwargs):
        seen.append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(1, "", f"Error: No such network: {args[-1]}")
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    ws = tmp_path / "workspace"
    ws.mkdir()
    with pytest.raises(sc.ShellContainerError, match="does not exist"):
        await egress_manager()._ensure("t-1", ws)
    assert not [c for c in seen if c[0] == "run"], "a container was created without the network"


async def test_a_non_internal_egress_network_refuses_the_command(tmp_path, monkeypatch):
    """The check the whole mode rests on. A network created *without* `--internal` is a route to
    everything the host can reach; a container on it would be reachable from the LAN and could reach
    `host.docker.internal` and OpenBot's own API, which is exactly what this feature exists to
    prevent. Refused, and the error says how to fix it."""
    seen = []

    async def fake_docker(*args, **kwargs):
        seen.append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "false\n", "")           # exists, but is not internal
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    ws = tmp_path / "workspace"
    ws.mkdir()
    with pytest.raises(sc.ShellContainerError, match="not internal"):
        await egress_manager()._ensure("t-1", ws)
    assert not [c for c in seen if c[0] == "run"], \
        "a container was created on a non-internal network, where the allowlist is not the only way out"


async def test_the_mode_off_never_inspects_a_network(tmp_path, monkeypatch, calls):
    """The other direction: with the mode off there is no network to check, and the manager must not
    start issuing `docker network` calls for a feature the operator did not ask for."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    await sc.ShellContainerManager(ShellDockerConfig("img:1", "1000", "1000", ())).run(
        thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert not [c for c in seen["docker"] if c[0] == "network"]


async def test_the_egress_proxy_is_started_on_the_network_with_a_route_out(tmp_path, monkeypatch):
    """The sidecar. It joins the internal network under the alias the commands' proxy variables name,
    and *also* the default bridge — the one route out that an allowed host needs. Without the second
    attachment every command looks blocked for a reason that has nothing to do with the command."""
    seen = []

    async def fake_docker(*args, **kwargs):
        seen.append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[:2] == ("network", "connect"):
            return sc._Done(0, "connected\n", "")
        if args[0] == "inspect":
            # Two probes reach an inspect: the proxy's own record (which asks for its label) and the
            # readiness/`run` ones (`{{.State.Running}}`). Only the first must look absent here.
            return sc._Done(1, "", "No such object") if "Labels" in args[2] else sc._Done(0, "true\n", "")
        if args[0] == "run":
            return sc._Done(0, "proxyid\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    await egress_manager()._ensure_network()
    runs = [c for c in seen if c[0] == "run"]
    assert len(runs) == 1
    argv = list(runs[0])
    # The last `--network` is the proxy's own: `_network_args` contributes the container's setting and
    # this one is the proxy's, so both are checked rather than the first occurrence.
    assert argv[argv.index("--network") + 1] == "openbot-egress"
    assert argv[argv.index("--network-alias") + 1] == sc.PROXY_ALIAS
    assert argv[argv.index("--entrypoint") + 1] == "python"
    # The proxy's program travels with the command, so it runs inside the configured image.
    assert "--allow" in argv and "github.com,pypi.org" == argv[argv.index("--allow") + 1]
    assert "def decide(" in argv[argv.index("-c") + 1]
    assert not [a for a in argv if a.startswith("http_proxy=")], \
        "the proxy container was given the proxy variables, which would point it at itself"
    assert ["network", "connect", "bridge", "proxyid"] in [list(c) for c in seen], \
        "the proxy was given no route off the internal network"


async def test_an_unchanged_proxy_is_reused_and_a_changed_allowlist_replaces_it(monkeypatch, calls):
    """The proxy obeys the same record-and-compare rule as the containers: a restarted server reuses
    the one already up, and a changed allowlist replaces it rather than leaving commands pointed at a
    proxy that would refuse a host the operator just added."""
    seen, _ = calls
    name = sc.proxy_name("openbot-egress")
    recorded = sc.proxy_signature(egress_manager().config)

    async def matching_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect":
            return sc._Done(0, f"true|running|{recorded}\n", "") if "Labels" in args[2] \
                else sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", matching_docker)
    await egress_manager()._ensure_network()
    assert not [c for c in seen["docker"] if c[0] == "run"], "a matching proxy was rebuilt needlessly"
    seen["docker"].clear()
    wider = egress_manager(allow_hosts=("github.com", "pypi.org", "example.org"))

    async def stale_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[:2] == ("network", "connect"):
            return sc._Done(0, "", "")
        if args[0] == "inspect":
            if "Labels" not in args[2]:
                return sc._Done(0, "true\n", "")
            return sc._Done(0, f"true|running|{recorded}\n", "")   # the old allowlist
        if args[0] == "run":
            return sc._Done(0, "proxyid\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", stale_docker)
    await wider._ensure_network()
    assert ["rm", "-f", name] in [list(c) for c in seen["docker"]], \
        "a proxy serving the old allowlist was kept"
    assert [c for c in seen["docker"] if c[0] == "run"], "no proxy was started for the new allowlist"


def note_fake(proxy_log: str, address: str = "172.20.0.5\n", seen: dict | None = None):
    """A `_docker` that answers what the block-note path asks for: the network check, the proxy's own
    record, the container's address on the egress network, and the proxy's log. Kept explicit rather
    than folded into the shared fake, whose prefix matching makes an `inspect` for the network's
    `Internal` and one for a container's address hard to tell apart."""
    async def fake_docker(*args, **kwargs):
        if seen is not None:
            seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[:2] == ("network", "connect"):
            return sc._Done(0, "", "")
        if args[0] == "inspect":
            if "NetworkSettings" in args[2]:
                return sc._Done(0, address, "")
            if sc.PROXY_LABEL in args[2]:
                return sc._Done(1, "", "No such object")
            return sc._Done(0, "true\n", "")
        if args[0] == "logs":
            return sc._Done(0, proxy_log, "")
        if args[0] == "run":
            return sc._Done(0, "cid\n", "")
        return sc._Done(0, "", "")
    return fake_docker


async def test_a_blocked_request_becomes_an_actionable_note_on_the_result(tmp_path, monkeypatch, calls):
    """Criterion 4. When the policy, not the command, is what refused something outbound, the result
    says which host was blocked and what may be reached — the message a model can act on, rather than
    a bare timeout or `Connection refused`."""
    import time as _time
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    monkeypatch.setattr(sc, "_docker", note_fake(
        "BLOCKED 172.20.0.5:41234 host 'evil.example.com' is not in the shell sandbox egress allowlist\n"
        "ALLOWED 172.20.0.5:41235 github.com:443 via 140.82.121.4\n"
        "BLOCKED 172.20.0.9:5555 host 'other.example.com' is not in the allowlist\n", seen=seen))
    ws = tmp_path / "workspace"
    ws.mkdir()
    before = int(_time.time())
    result = await egress_manager().run(thread_id="t-1", workspace_root=ws,
                                        command="curl evil.example.com", timeout=5)
    assert b"evil.example.com" in result.blocked
    assert b"172.20.0.9" not in result.blocked, "another thread's block leaked into this result"
    assert b"other.example.com" not in result.blocked, "another thread's block leaked into this result"
    logs = next(c for c in seen["docker"] if c[0] == "logs")
    stamp = logs[logs.index("--since") + 1]
    assert float(stamp) >= before, \
        "the proxy log was read without a timestamp, so an earlier command's blocks would be reported"
    assert "." in stamp, f"the stamp was floored to a whole second: {stamp!r}"


async def test_a_block_leaves_the_command_result_alone_when_the_proxy_says_nothing(
        tmp_path, monkeypatch, calls):
    """The note is best effort: a command that failed for its own reasons is not made to look like the
    sandbox blocked it, and a daemon that cannot answer leaves the command's own output intact."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    monkeypatch.setattr(sc, "_docker", note_fake("ALLOWED 172.20.0.5:41234 github.com:443 via 140.82.121.4\n"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    result = await egress_manager().run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert result.blocked == b""


async def test_run_shell_tells_the_model_what_the_sandbox_blocked(tmp_path, monkeypatch, calls):
    """The note has to reach the model, which is the whole point of criterion 4 — an error line the
    model never sees explains nothing."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    monkeypatch.setattr(sc, "_docker", note_fake(
        "BLOCKED 172.20.0.5:41234 host 'evil.example.com' is not in the shell sandbox egress allowlist\n"))
    out = await run_shell.ainvoke({"command": "curl evil.example.com", "timeout": 5,
                                   "runtime": rt(tmp_path, shell_containers=egress_manager())})
    assert "evil.example.com" in out and "sandbox refused outbound traffic" in out


async def test_a_containers_address_on_another_network_is_not_read(monkeypatch):
    """The peer filter is what keeps the note about *this* thread: two threads share the egress
    network, so without the address check one thread's block would be reported to the other. Here the
    container's address cannot be read at all (it is not on the egress network), so nothing is claimed
    rather than guessing."""
    monkeypatch.setattr(sc, "_docker", note_fake("BLOCKED 172.20.0.9:5555 host 'other.example.com'\n",
                                                 address="\n"))
    note = await egress_manager()._egress_note("cid", 0)
    assert note == b"", "the note was built without knowing this container's address"


async def test_a_sibling_address_that_shares_a_prefix_is_not_matched(monkeypatch):
    """The peer filter matches the whole `BLOCKED <addr>:<port>` field, not a substring. Two threads on
    the network can hold addresses where one is a prefix of the other (`172.20.0.5` and `172.20.0.55`),
    and a `peer in line` test would then hand this thread its neighbour's refusals — the leak the
    reviewer reproduced (#450 review, blocker 1)."""
    monkeypatch.setattr(sc, "_docker", note_fake(
        "BLOCKED 172.20.0.55:4001 host 'theirs.example.com' is not in the allowlist\n"
        "BLOCKED 172.20.0.5:4002 host 'mine.example.com' is not in the allowlist\n",
        address="172.20.0.5\n"))
    note = await egress_manager()._egress_note("cid", 0.0)
    assert b"mine.example.com" in note
    assert b"theirs.example.com" not in note, "a sibling address that shares a prefix leaked in"


async def test_the_since_stamp_keeps_its_fraction(monkeypatch, calls):
    """`docker logs --since` is given the fractional stamp. A whole-second floor (`str(int(since))`)
    reaches *back* up to a second, so the command that starts right after another one reads that
    command's refusals as its own — and Docker hands a recreated container an address a sibling just
    held, which is how the reviewer reproduced it live (#450 review, blocker 1)."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_docker", note_fake("", seen=seen))
    await egress_manager()._egress_note("cid", 1_700_000_000.25)
    logs = next(c for c in seen["docker"] if c[0] == "logs")
    stamp = logs[logs.index("--since") + 1]
    assert stamp == "1700000000.250000", f"the fraction was dropped: {stamp!r}"
    assert float(stamp) == 1_700_000_000.25


async def test_the_note_dedupes_repeated_refusals_of_the_same_host(monkeypatch):
    """One line per reason: a command that makes eight refused requests to one host should not produce
    eight identical lines for the model to read."""
    monkeypatch.setattr(sc, "_docker", note_fake(
        "BLOCKED 172.20.0.5:4001 host 'evil.example.com' is not in the allowlist\n"
        "BLOCKED 172.20.0.5:4002 host 'evil.example.com' is not in the allowlist\n",
        address="172.20.0.5\n"))
    note = await egress_manager()._egress_note("cid", 0.0)
    assert note.count(b"evil.example.com") == 1, note


async def test_concurrent_first_commands_start_one_proxy(tmp_path, monkeypatch, calls):
    """Four threads' first commands arriving together must produce one proxy and four containers.
    Without a lock the `docker run`s race on the proxy's name: all but one fail with `Conflict. The
    container name ... is already in use` and the command is refused, which is what the reviewer
    reproduced 3 times out of 4 (#450 review, blocker 2)."""
    seen = []
    state = {"proxy": None}

    async def fake_docker(*args, **kwargs):
        seen.append(args)
        # A real `_docker` awaits a subprocess, so control passes to the other tasks between these
        # calls. Without the yield nothing interleaves and the race this test exists for never happens
        # (verified: with no yield the test passed against a deliberately lock-less `_ensure_proxy`).
        await asyncio.sleep(0)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[:2] == ("network", "connect"):
            return sc._Done(0, "connected\n", "")
        if args[0] == "inspect":
            if sc.PROXY_LABEL in args[2]:
                # The proxy's own record: absent until one is started, then whatever was started.
                return sc._Done(1, "", "No such object") if state["proxy"] is None \
                    else sc._Done(0, f"true|running|{state['proxy']}\n", "")
            return sc._Done(0, "true\n", "")
        if args[0] == "run":
            if sc.PROXY_LABEL in " ".join(args):
                if state["proxy"] is not None:
                    return sc._Done(125, "", "docker: Error response from daemon: Conflict. The "
                                             "container name is already in use\n"
                                             "Run 'docker run --help' for more information")
                state["proxy"] = needed
                return sc._Done(0, "proxyid\n", "")
            return sc._Done(0, f"cid-{len(seen)}\n", "")
        return sc._Done(0, "", "")
    needed = sc.proxy_signature(egress_manager().config)
    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    # One manager, four threads: what a server has. The per-thread locks cannot serialise this, because
    # `_ensure_network` runs before any of them is taken.
    manager = egress_manager()
    roots = []
    for i in range(4):
        root = tmp_path / f"w{i}"
        root.mkdir()
        roots.append(root)
    results = await asyncio.gather(*[
        manager._ensure(f"t-{i}", roots[i]) for i in range(4)])
    assert all(results), "a concurrent first command was refused instead of serialised"
    runs = [c for c in seen if c[0] == "run"]
    proxy_runs = [c for c in runs if sc.PROXY_LABEL in " ".join(c)]
    # One attempt, not one survivor: the lock is what stops the other three from ever issuing a
    # conflicting `docker run` (and leaving the churn the reviewer saw). Adopt-on-conflict alone would
    # keep the commands working but only *after* three losing runs.
    assert len(proxy_runs) == 1, f"the proxy was run {len(proxy_runs)} times, not once"
    assert len(runs) - len(proxy_runs) == 4, "not every thread got a container"


async def test_a_proxy_another_server_won_the_race_for_is_adopted(monkeypatch, calls):
    """The lock covers this process only. A second server on the same daemon has its own lock and can
    take the proxy's name between our inspect and our `run` — and at that moment its container is in the
    `create`→`start` window, which the daemon reports as `created`, not `true`. One `.State.Running`
    sample cannot tell that window from a dead proxy, so the old code removed the winner's container
    mid-start; the winner then reported its own death as a broken image (`... needs python3`) while this
    command started a second proxy in its place (#450 review, blockers A and B). What holds the name
    with *this* plan is waited for instead."""
    seen, _ = calls
    needed = sc.proxy_signature(egress_manager().config)
    manager = egress_manager()
    # A state machine rather than a call counter, because the call *count* differs between the fixed and
    # the unfixed code: the winner's container is `created` from the moment our `run` loses the name, and
    # it becomes running only once it has been polled a few times (which is exactly what waiting does).
    state = {"run_failed": False, "polls": 0}

    async def racing_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[:2] == ("network", "connect"):
            return sc._Done(0, "connected\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            if not state["run_failed"]:
                return sc._Done(1, "", "No such object")            # free: we will `docker run`
            state["polls"] += 1
            sample = "true|running" if state["polls"] > 2 else "false|created"
            return sc._Done(0, f"{sample}|{needed}\n", "")          # the winner, still in its start window
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            state["run_failed"] = True
            return sc._Done(125, "", "docker: Error response from daemon: Conflict. The container "
                                     "name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", racing_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    await manager._ensure_proxy()          # must not raise: the other server's proxy is used
    runs = [list(c) for c in seen["docker"] if c[0] == "run"]
    assert not [c for c in seen["docker"] if c[0] == "rm"], \
        "the winner's container was removed mid-start instead of waited for"
    assert len(runs) == 1, f"expected only our own lost `run`, saw {len(runs)}: {runs}"


async def test_a_run_that_lost_the_name_waits_out_a_transiently_invisible_container(
        monkeypatch, calls):
    """Blocker A' (#450 review). The daemon can answer "no such object" for a name it has *just* handed
    out, so the loser's first `inspect` after its own `run` failed on `Conflict` can come back empty even
    though the winner's container is there and about to run. Reading that one sample as "nothing took the
    name" made the loser report the daemon's `Conflict ... already in use` hint — refusing a command whose
    proxy was up, as the review measured on the PR's own guard (8 of 20 runs). The probe here answers
    empty for the first two polls and then shows *this* plan running, which is the shape that must be
    waited out. Without the wait this test fails with the raw `Conflict`; with it the proxy is adopted."""
    seen, _ = calls
    needed = sc.proxy_signature(egress_manager().config)
    manager = egress_manager()
    state = {"run_failed": False, "polls": 0}

    async def flaky_inspect_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            if not state["run_failed"]:
                return sc._Done(1, "", "No such object")            # free: we will `docker run`
            state["polls"] += 1
            if state["polls"] <= 2:
                return sc._Done(1, "", "No such object")            # just taken: the daemon has no record yet
            return sc._Done(0, f"true|running|{needed}\n", "")      # ...and now it is plainly up
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            state["run_failed"] = True
            return sc._Done(125, "", "docker: Error response from daemon: Conflict. The container "
                                     "name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", flaky_inspect_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    await manager._ensure_proxy()          # must not raise: the name was taken and its proxy is used
    assert state["polls"] >= 3, "the loser gave up on the first empty sample instead of waiting"
    runs = [list(c) for c in seen["docker"] if c[0] == "run"]
    assert len(runs) == 1, f"expected only our own lost `run`, saw {len(runs)}: {runs}"
    assert not [c for c in seen["docker"] if c[0] == "rm"], \
        "the winner's proxy was removed rather than adopted"


async def test_a_run_that_loses_the_name_to_a_dead_proxy_reports_the_cause(monkeypatch, calls):
    """The other half of A': once the name has been waited for and no proxy of this plan stands under it,
    the command must still fail — and fail with the daemon's *cause*, not the `docker run` usage hint."""
    seen, _ = calls
    manager = egress_manager()

    async def dead_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            return sc._Done(1, "", "No such object")               # never comes back
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            return sc._Done(125, "", "docker: Error response from daemon: Conflict. The container "
                                     "name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", dead_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    monkeypatch.setattr(sc, "READY_TIMEOUT", 0.05)         # the bounded wait, kept short for the test
    with pytest.raises(sc.ShellContainerError, match="Conflict"):
        await manager._ensure_proxy()


async def test_a_proxy_the_daemon_itself_refuses_is_not_retried(monkeypatch, calls):
    """The other side of `_lost_the_name`: a `docker run` the *daemon* refused — an image it cannot use,
    a mount it denies — did not lose a race, and another `run` would fail identically. It must be
    reported straight away, with the daemon's own cause, not treated as a name conflict and re-run."""
    seen, _ = calls
    manager = egress_manager()

    async def no_image_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            return sc._Done(1, "", "No such object")
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            return sc._Done(125, "", "Unable to find image 'nope:1' locally")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", no_image_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    with pytest.raises(sc.ShellContainerError, match="Unable to find image"):
        await manager._ensure_proxy()
    runs = [c for c in seen["docker"] if c[0] == "run" and sc.PROXY_LABEL in " ".join(c)]
    assert len(runs) == 1, f"a refusal the daemon itself made was run {len(runs)} times, not once"


async def test_a_container_still_being_created_by_another_plan_is_left_alone(monkeypatch, calls):
    """The `created` half of blocker A's rule, and the half CI can see: a container that is only
    *created* is another server's `docker run` in flight, and `.State.Running` is `false` for it. Read on
    that sample alone it looks dead, so the old code removed it — killing a container the other server
    was about to start, which is what made its owner report `... needs python3`. One that records
    another plan is refused rather than removed, and nothing here may `rm` it."""
    seen, _ = calls
    other_plan = sc.proxy_signature(egress_manager(allow_hosts=("example.org",)).config)
    manager = egress_manager()

    async def mid_create_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            return sc._Done(0, f"false|created|{other_plan}\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", mid_create_docker)
    with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
        await manager._ensure_proxy()
    assert not [c for c in seen["docker"] if c[0] == "rm"], \
        "the other server's container was removed while it was still being created"


async def test_a_run_that_keeps_losing_the_name_names_the_other_plan(monkeypatch, calls):
    """The `docker run` hint is the last thing an operator should see when the real cause is a second
    server: the daemon prints "Conflict. The container name is already in use" and the failure was
    reported as a broken image (`... needs python3`) — the same misdiagnosis as blocker B. Once our own
    `run` has lost the name, what holds it is inspected: serving another plan, it is refused with both
    plans named rather than reported as a broken image or a usage error (#450 review, blockers B and A')."""
    seen, _ = calls
    other_plan = sc.proxy_signature(egress_manager(allow_hosts=("example.org",)).config)
    manager = egress_manager()
    # Scripted: the name is free when we first look (so our own `run` goes out and loses it), and it
    # serves the other server's proxy from the moment that `run` comes back — the shape the loser meets
    # right after a cross-server race.
    scripted = ["absent", "created"]

    async def scripted_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            state = scripted.pop(0)
            if state == "absent":
                return sc._Done(1, "", "No such object")
            return sc._Done(0, f"false|created|{other_plan}\n", "")
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            return sc._Done(125, "", "docker: Error response from daemon: Conflict. The container "
                                     "name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", scripted_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
        await manager._ensure_proxy()
    assert not scripted, f"the fake was not driven to the end; left: {scripted}"


async def test_a_proxy_serving_another_plan_is_refused_rather_than_removed(monkeypatch, calls):
    """Two servers on one daemon may be configured differently, and the proxy's name is derived from the
    network alone. Losing the name to a server with *another* plan must fail this command closed: the
    old adopt-on-conflict removed the winner's proxy, the winner started it again, and each removed the
    other's — the churn the review measured (16/24, 13/24, 16/20 rounds clean, #450 review, blocker A).
    The error names both plans, so an operator with mismatched settings can see why."""
    seen, _ = calls
    other_plan = sc.proxy_signature(egress_manager(allow_hosts=("example.org",)).config)
    assert other_plan != sc.proxy_signature(egress_manager().config)
    manager = egress_manager()
    looks = {"n": 0}

    async def contested_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect" and sc.PROXY_LABEL in args[2]:
            looks["n"] += 1
            if looks["n"] == 1:
                return sc._Done(1, "", "No such object")                    # free: we will `docker run`
            return sc._Done(0, f"true|running|{other_plan}\n", "")          # the other server's proxy
        if args[0] == "run" and sc.PROXY_LABEL in " ".join(args):
            return sc._Done(125, "", "docker: Error response from daemon: Conflict. The container "
                                     "name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", contested_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
        await manager._ensure_proxy()
    assert not [c for c in seen["docker"] if c[0] == "rm"], \
        "the other server's proxy was removed rather than left alone"


def test_a_failed_run_reports_the_cause_not_the_usage_hint():
    """`_why` picks the line that says what went wrong. Docker prints the conflict *and then*
    `Run 'docker run --help' for more information`; the last line is the hint, which is why blocker 2
    read as a usage error rather than a name conflict (#450 review)."""
    done = sc._Done(125, "", "docker: Error response from daemon: Conflict. The container name "
                             '"/openbot-shell-proxy" is already in use.\n'
                             "Run 'docker run --help' for more information\n")
    assert "already in use" in sc._why(done)
    assert "--help" not in sc._why(done)


def test_an_unobtainable_default_image_explains_how_to_proceed():
    """#452 review, blocker 3. The shipped default is published by the `shell-image` workflow on a push
    to main, and a new GHCR container package is private by default, so a fresh install's first command
    meets `Head ".../manifests/latest": denied` — the real string, captured from this host. That line
    names no remedy, so the error has to carry one. Removing `_image_note` from `_ensure` reddens this."""
    real = sc._Done(1, "", 'Error response from daemon: Head '
                           '"https://ghcr.io/v2/regnull/openbot-shell/manifests/latest": denied\n')
    note = sc._image_note(DEFAULT_SHELL_DOCKER_IMAGE, real)
    assert "make shell-image" in note                                     # build it here
    assert "OPENBOT_SHELL_DOCKER_IMAGE" in note                           # or point elsewhere
    assert "private" in note and "public" in note                         # or publish it visibly
    # It says the operator's next step, and it does not pretend to know which cause it was: GHCR
    # answers `denied` identically for a package that is private and one that does not exist yet.
    assert "could not be obtained" in note and "denied" not in note


def test_the_image_note_is_only_added_for_image_access_failures():
    """The note is about obtaining an image, so it must not be tacked onto the failures that merely
    share a word with it. Mounts denied and a name conflict both say "denied"/"in use"; neither is
    fixed by building an image, and a remedy that does not fit its error is worse than no remedy."""
    for unrelated in (("docker: Error response from daemon: Mounts denied: \n"
                       "The path /x is not shared from the host and is not known to Docker.\n"),
                      ('docker: Error response from daemon: Conflict. The container name '
                       '"/openbot-shell-x" is already in use.\n')):
        assert sc._image_note(DEFAULT_SHELL_DOCKER_IMAGE, sc._Done(1, "", unrelated)) == ""
    # ...and an image that cannot run our command is not an access failure either: it pulled fine.
    assert sc._image_note("busybox", sc._Done(0, "", "openbot: this image needs bash and setsid\n")) == ""


async def test_a_container_that_will_not_start_reports_the_image_remedy(tmp_path, monkeypatch):
    """End to end through the same seam the sandbox uses: the note reaches the caller's error, which is
    the only place a model or an operator will see it."""
    async def fake_docker(*args, **kwargs):
        if args[0] == "run":
            return sc._Done(1, "", 'Error response from daemon: Head '
                                   '"https://ghcr.io/v2/regnull/openbot-shell/manifests/latest": denied\n')
        if args[0] == "inspect":
            return sc._Done(1, "", "Error: No such container")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    with pytest.raises(sc.ShellContainerError) as caught:
        await manager(DEFAULT_SHELL_DOCKER_IMAGE).run(
            thread_id="t-1", workspace_root=tmp_path, command="true", timeout=5)
    assert "make shell-image" in str(caught.value)


def test_the_network_boundary_is_not_runtime_editable():
    """Like `shell_docker` itself: the settings API must not be able to widen the sandbox's
    reachability, so none of the new keys may be settable through it."""
    from openbot.runtime.app_settings import TUNABLES
    assert not [k for k in TUNABLES if k.startswith("shell_docker")]
    for key in ("OPENBOT_SHELL_DOCKER_NETWORK", "OPENBOT_SHELL_DOCKER_EGRESS_NETWORK",
                "OPENBOT_SHELL_DOCKER_ALLOW_HOSTS"):
        assert key.lower().removeprefix("openbot_") not in TUNABLES


async def test_reclaim_refreshes_the_proxy_for_the_current_plan(services, monkeypatch, calls):
    """A proxy left by an earlier process is judged by what it records, exactly as a container is, so
    a restarted server does not keep serving an allowlist the config has moved on from."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, "", "")
        if args[:2] == ("network", "inspect"):
            return sc._Done(0, "true\n", "")
        if args[0] == "inspect":
            return sc._Done(1, "", "No such object")
        if args[0] == "run":
            return sc._Done(0, "proxyid\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    services.shell_containers = egress_manager()
    await sc.reclaim(services)
    assert ["network", "connect", "bridge", "proxyid"] in [list(c) for c in seen["docker"]]


async def test_reclaim_stays_quiet_when_the_egress_network_is_unusable(services, monkeypatch, calls):
    """A misconfigured egress mode must not stop the server from starting: the commands that need the
    sandbox then fail with the actionable error, and every other feature keeps working."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, "", "")
        if args[:2] == ("network", "inspect"):
            return sc._Done(1, "", "Error: No such network")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    services.shell_containers = egress_manager()
    await sc.reclaim(services)          # must not raise

# --- resource limits and the container's user (criteria 4, 5 and 6) -----------------------------------

def test_a_container_is_created_with_the_limits_the_config_asks_for(tmp_path):
    """Criterion 4: the ceilings go on `docker run`, where they cannot be left off by accident."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(),
                               cpus=3.0, memory="3g", pids_limit=256)
    argv = sc.plan_container(config, "t-1", ws).argv
    assert argv[argv.index("--cpus") + 1] == "3"
    assert argv[argv.index("--memory") + 1] == "3g"
    assert argv[argv.index("--pids-limit") + 1] == "256"


def test_a_container_runs_as_the_operator_and_holds_no_capabilities(tmp_path):
    """Criterion 6, at the argument level. The measured effect on the real daemon is the live test's
    job; what is pinned here is that the arguments are on the command at all, in the first place, and
    that `DAC_OVERRIDE` — the one capability that would undo the file masks — is not among the adds."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    config = ShellDockerConfig(image="img:1", uid="1234", gid="5678", hidden_files=())
    argv = sc.plan_container(config, "t-1", ws).argv
    assert argv[argv.index("--user") + 1] == "1234:5678"
    dropped = argv[argv.index("--cap-drop") + 1]
    assert dropped == "ALL", "the default capability set is a host set, not a sandbox one"
    added = [argv[i + 1] for i, a in enumerate(argv) if a == "--cap-add"]
    assert added and "DAC_OVERRIDE" not in added, \
        "DAC_OVERRIDE lets the container read a file the mask made unreadable for it"
    assert argv[argv.index("--security-opt") + 1] == "no-new-privileges"


def test_the_limits_user_and_capabilities_are_part_of_what_a_container_records():
    """A `docker run` fixes all of these for the container's whole life, so the plan digest has to
    notice a change to any of them — otherwise a container made when the limits were 2 cpus keeps
    serving after the operator raised them. `idle_timeout` and `owner` are deliberately *not* in it:
    they decide when a container goes and who may judge it, never how it is built."""
    base = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=())
    masks = sc.ContainerMasks((), ())

    def digest(**kw) -> str:
        return sc.plan_signature(replace(base, **kw), masks)

    assert digest() != digest(cpus=4.0)
    assert digest() != digest(memory="4g")
    assert digest() != digest(pids_limit=1024)
    assert digest() != digest(uid="0")
    assert digest() != digest(gid="0")
    assert digest() == digest(idle_timeout=1.0), "the idle timeout decides when, not how"
    assert digest() == digest(owner="another-server")


async def test_a_raised_limit_replaces_the_container_rather_than_reusing_it(tmp_path, monkeypatch, calls):
    """Criterion 4, from the other direction: the operator changes the limit and the *next* command
    must run under it. `docker run` froze the old ceiling, so the only correct behaviour is to drop the
    container and make another. Driven through the real `run`, so the digest comparison is exercised
    rather than described."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert len([c for c in seen["docker"] if c[0] == "run"]) == 1
    mgr.config = replace(mgr.config, memory="8g")
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    trace = [list(c) for c in seen["docker"]]
    assert ["rm", "-f", "openbot-shell-t-1"] in trace
    assert len([c for c in trace if c[0] == "run"]) == 2


async def test_an_oom_kill_is_reported_as_the_memory_limit(monkeypatch):
    """Criterion 5. The exit code cannot carry this on its own: the kernel's OOM killer stops the
    process with SIGKILL, exactly as a person's `kill -9` does, so both report 137. The cgroup's own
    counter is what tells them apart (measured on a real daemon: a plain `kill -9` leaves `oom_kill` at
    0 while exceeding `--memory` takes it to 1)."""
    async def fake_docker(*args, **kwargs):
        assert args == ("exec", "cid", "cat", sc.MEMORY_EVENTS), args
        return sc._Done(0, "low 0\nhigh 0\nmax 873\noom 1\noom_kill 1\noom_group_kill 0\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    note = await sc._limit_note("cid", 137, b"Killed\n")
    assert b"memory limit" in note
    assert b"OPENBOT_SHELL_DOCKER_MEMORY" in note, "the note must name the setting that bounds it"


async def test_a_plain_sigkill_is_not_reported_as_a_limit(monkeypatch):
    """The same 137, the other cause. Reporting a memory limit here would send the bot off to free
    memory it does not hold — the false explanation is worse than none."""
    async def fake_docker(*args, **kwargs):
        return sc._Done(0, "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    assert await sc._limit_note("cid", 137, b"") == b""


async def test_the_process_limit_is_reported_from_the_refused_fork(monkeypatch):
    """Criteria 4 and 5 for `--pids-limit`. Measured: a container at its process limit exits 2 and
    prints `sh: 0: Cannot fork`; the cgroup's own `pids.events` counter is *unreadable* in that state
    (starting `cat` needs a process too), so the shell's line is the evidence that survives."""
    async def unreachable_docker(*args, **kwargs):
        raise AssertionError(f"the process limit must not be read from the cgroup: {args}")
    monkeypatch.setattr(sc, "_docker", unreachable_docker)
    note = await sc._limit_note("cid", 2, b"sh: 0: Cannot fork\n")
    assert b"process limit" in note and b"OPENBOT_SHELL_DOCKER_PIDS_LIMIT" in note


async def test_the_process_limit_is_recognised_in_bashs_wording(monkeypatch):
    monkeypatch.setattr(sc, "_docker", lambda *a, **k: sc._Done(0, "", ""))
    note = await sc._limit_note("cid", 254, b"bash: fork: retry: Resource temporarily unavailable\n")
    assert b"process limit" in note


async def test_an_unrelated_failure_is_not_mistaken_for_a_limit(monkeypatch):
    """`Resource temporarily unavailable` is EAGAIN, which any network call can produce. The match is
    narrowed to the fork wordings so a failed connection is not blamed on the process limit."""
    async def unreachable_docker(*args, **kwargs):
        raise AssertionError(f"nothing should have been read from the daemon: {args}")
    monkeypatch.setattr(sc, "_docker", unreachable_docker)
    assert await sc._limit_note("cid", 1, b"curl: (7) connection error: Resource temporarily "
                                          b"unavailable\n") == b""
    assert await sc._limit_note("cid", 0, b"") == b""


def test_the_cgroup_reader_says_it_cannot_tell_rather_than_guessing():
    """`0` is the answer that means "not a limit hit", so it must never be the answer to "I could not
    read the file" — cgroup v1 has no `*.events` at all and an old kernel has no such field."""
    assert sc._event_count("low 0\nhigh 0\nmax 873\noom 1\noom_kill 3\n", "oom_kill") == 3
    assert sc._event_count("low 0\nhigh 0\n", "oom_kill") is None
    assert sc._event_count("", "oom_kill") is None
    assert sc._event_count("oom_kill not-a-number\n", "oom_kill") is None


# --- the idle sweeper (criterion 2) --------------------------------------------------------------------

def idle_manager(idle_timeout: float = 900.0) -> sc.ShellContainerManager:
    return sc.ShellContainerManager(ShellDockerConfig(image="test/image:1", uid="1000", gid="1000",
                                                      hidden_files=(), owner=OWNER,
                                                      idle_timeout=idle_timeout))


async def test_a_container_that_has_gone_quiet_is_removed(monkeypatch, calls):
    seen, _ = calls
    mgr = idle_manager()
    mgr.adopt("t-1", "cid")
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 100
    assert await mgr.sweep(timeout=60) == ["t-1"]
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]
    assert mgr._ids == {} and "t-1" not in mgr._used, \
        "the manager still believes the container it just removed is there"


async def test_a_container_that_was_just_used_is_kept(monkeypatch, calls):
    """The clock starts at the last *use*, not at creation: a conversation full of commands must not
    have its container removed half way through because it is old."""
    mgr = idle_manager()
    mgr.adopt("t-1", "cid")          # adopt stamps the clock
    assert await mgr.sweep(timeout=60) == []
    assert mgr._ids == {"t-1": "cid"}


async def test_a_command_restamps_the_idle_clock(tmp_path, monkeypatch, calls):
    """The clock starts at the last *use*, so a busy thread's container must not be reaped however long
    it has existed. Driven through the real `run`, so the stamp is the manager's own and not one a test
    wrote into `_used`."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    # Age the clock artificially, then run again: a second command must reset it.
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 10_000
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert await mgr.sweep(timeout=60) == [], "the container was reaped just after it was used"


async def test_a_non_positive_idle_timeout_turns_the_sweep_off(monkeypatch, calls):
    mgr = idle_manager(idle_timeout=0)
    mgr.adopt("t-1", "cid")
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 10_000
    assert await mgr.sweep() == []
    assert mgr._ids == {"t-1": "cid"}


async def test_the_sweep_never_removes_a_container_a_command_is_running_in(tmp_path, monkeypatch, calls):
    """The one thing the sweeper must never do. A build or a test suite runs longer than any sane idle
    timeout, so "quiet" cannot be read off the clock alone — a command in flight is what makes the
    clock stale. Driven through the real `run` (not by poking `_active`), so the claim it takes and
    releases is the manager's own."""
    seen, _ = calls
    holder: dict[str, FakeProc] = {}

    async def slow_spawn(*argv):
        seen["spawned"].append(argv)
        holder["proc"] = FakeProc(hang=True)
        return holder["proc"]

    monkeypatch.setattr(sc, "_spawn", slow_spawn)
    mgr = manager()
    ws = tmp_path / "workspace"
    task = asyncio.create_task(mgr.run(thread_id="t-1", workspace_root=ws, command="sleep 300",
                                       timeout=2))
    for _ in range(200):
        if "proc" in holder:
            break
        await asyncio.sleep(0.005)
    await holder["proc"].started.wait()
    # As far as the clock is concerned the container has been idle for ages — which is exactly the
    # state a long command produces.
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 100
    assert await mgr.sweep(timeout=60) == []
    assert mgr._ids == {"t-1": "containerid"}
    result = await task
    assert result.timed_out
    # And once it *is* over the claim is released, so the next sweep sees a container it may remove.
    assert mgr._active == {}
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 100
    assert await mgr.sweep(timeout=60) == ["t-1"]


async def test_a_sweep_during_an_ensure_does_not_remove_the_container_the_command_is_heading_for(
        tmp_path, monkeypatch, calls):
    """Round-2 blocker 1. `_ensure` awaits, and in that window it can `rm -f` a container whose mask plan
    no longer fits and make a new one — on a real daemon that is the whole `docker run`, readiness poll
    included. The claim used to be taken *after* `_ensure`, so a sweep landing in that window read the
    clock as idle and removed the very container the command was on its way to exec into; the command
    then failed with `No such container`.

    Driven through the real `run`, and the sweep fires from inside the real `_ensure` (wrapped, not
    replaced) — so the claim being tested is the manager's own, taken at the point the fix moved it to.
    """
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    mgr = manager()
    ws = tmp_path / "workspace"
    original = mgr._ensure
    removed: list[str] = []

    async def ensure_then_sweep(thread_id, workspace_root):
        container_id = await original(thread_id, workspace_root)
        # The sweeper firing while the command is still on its way to `docker exec`.
        mgr._used[thread_id] = asyncio.get_running_loop().time() - 10_000
        removed.extend(await mgr.sweep(timeout=60))
        return container_id

    monkeypatch.setattr(mgr, "_ensure", ensure_then_sweep)
    result = await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert removed == [], "the idle sweeper removed the container this command was starting in"
    assert result.exit_code == 0
    assert mgr._ids == {"t-1": "containerid"}


async def test_a_command_that_cannot_start_releases_its_claim(tmp_path, monkeypatch, calls):
    """Round-2 blocker 2. The claim used to sit outside both `try` blocks while a `_spawn` failure
    re-raised, so the count stuck at 1 for the life of the process: that thread's container could never
    be swept again, and the leak was silent.

    Against the *old* code the first assertion is what fails. The sweep at the end is the consequence,
    asserted rather than described — a claim that is dropped only from the success path is still a leak.
    """
    # `calls` for its `_docker` stub (the fixture), which `_ensure` needs; the trace itself is not read.

    async def no_docker(*argv):
        raise FileNotFoundError("no docker binary on this machine")

    monkeypatch.setattr(sc, "_spawn", no_docker)
    mgr = manager()
    ws = tmp_path / "workspace"
    with pytest.raises(sc.ShellContainerError, match="docker is not available"):
        await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert mgr._active == {}, "the thread stayed claimed, so its container could never be swept"
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 10_000
    assert await mgr.sweep(timeout=60) == ["t-1"], "the container was left un-sweepable"


async def test_the_sweeper_task_reaps_an_idle_container(services, monkeypatch, calls):
    """The loop, not just `sweep`: the sleeper is what makes this a lifecycle rather than a hook."""
    seen, _ = calls
    monkeypatch.setattr(sc, "SWEEP_INTERVAL", 0.01)
    mgr = idle_manager(idle_timeout=0.01)
    mgr.adopt("t-1", "cid")
    mgr._used["t-1"] = asyncio.get_running_loop().time() - 100
    services.shell_containers = mgr
    await sc.start_sweeper(services)
    for _ in range(200):
        if not mgr._ids:
            break
        await asyncio.sleep(0.01)
    await sc.stop_sweeper(services)
    assert mgr._ids == {}, "the idle container was never reaped by the sweeper task"
    assert ["rm", "-f", "openbot-shell-t-1"] in [list(c) for c in seen["docker"]]


async def test_the_sweeper_task_can_be_started_and_stopped(services):
    services.shell_containers = manager()
    await sc.start_sweeper(services)
    assert isinstance(services._shell_sweeper, asyncio.Task)
    task = services._shell_sweeper
    await sc.stop_sweeper(services)
    assert services._shell_sweeper is None and task.done()


async def test_the_sweeper_is_not_started_without_the_mode(services):
    """Off means off: no task, and stopping one that was never started is not an error."""
    services.shell_containers = None
    await sc.start_sweeper(services)
    assert getattr(services, "_shell_sweeper", None) is None
    await sc.stop_sweeper(services)
    assert getattr(services, "_shell_sweeper", None) is None


async def test_a_failing_sweep_does_not_kill_the_sweeper(services, monkeypatch):
    """The daemon going away for a moment must not turn into an unretrieved task exception; the next
    interval tries again."""
    monkeypatch.setattr(sc, "SWEEP_INTERVAL", 0.01)
    calls = {"n": 0}

    async def flaky_sweep(timeout=None):
        calls["n"] += 1
        raise sc.ShellContainerError("docker is not reachable")

    mgr = manager()
    monkeypatch.setattr(mgr, "sweep", flaky_sweep)
    services.shell_containers = mgr
    await sc.start_sweeper(services)
    for _ in range(200):
        if calls["n"] >= 3:
            break
        await asyncio.sleep(0.01)
    await sc.stop_sweeper(services)
    assert calls["n"] >= 3, "the loop stopped after the first failure"


# --- which server a container belongs to (criterion 3) -------------------------------------------------

async def test_the_startup_sweep_leaves_another_servers_containers_alone(services, monkeypatch, calls):
    """A Docker daemon is machine-wide, so a sweep that took "every container for a thread I do not
    know" would delete the other server's live work. Ours are adopted or removed; anything recording a
    different owner — or, worse, no owner at all, which cannot be attributed — is not touched."""
    seen, _ = calls
    from openbot.db.models import Thread
    async with services.session_factory() as session:
        session.add(Thread(id="live-thread", kind="chat", title="t", default_bot_actor_id=None))
        await session.commit()

    mgr = manager()
    signature = sc.plan_signature(mgr.config, sc.plan_masks(mgr.config, services.settings.workspace_root))

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, f"aaa|live-thread|{OWNER}\n"      # ours, thread still live: adopt
                               f"bbb|gone-thread|{OWNER}\n"      # ours, thread gone: the crash leftover
                               f"ccc|other-thread|other-server\n"
                               f"ddd|other-thread-2|\n", "")     # no owner at all: unattributable
        if args[0] == "inspect":
            if any(sc.MASK_LABEL in a for a in args):
                return sc._Done(0, f"{signature}\n", "")
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    services.shell_containers = mgr
    await sc.reclaim(services)

    assert mgr._ids == {"live-thread": "aaa"}, "our own live container was not adopted"
    touched = [a for c in seen["docker"] for a in c]
    assert "bbb" in touched, "our own crash leftover was not removed"
    assert "ccc" not in touched and "ddd" not in touched, \
        "the sweep touched a container it cannot attribute to this server"


async def test_the_startup_sweep_sweeps_nothing_when_the_server_has_no_identity(services, monkeypatch,
                                                                                calls):
    """An empty owner is *not* a wildcard. A container that cannot be attributed is one that must not
    be removed, and "I cannot tell whose this is" reads as "not mine"."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "ps":
            return sc._Done(0, "aaa|some-thread|\nbbb|another-thread|\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    mgr = manager(owner="")
    services.shell_containers = mgr
    await sc.reclaim(services)
    assert mgr._ids == {}
    assert not [c for c in seen["docker"] if c[0] in ("rm", "run")]


async def test_a_container_of_another_server_holding_our_name_fails_the_command(tmp_path, monkeypatch,
                                                                                calls):
    """The narrow case the owner label exists for, inside a single server: the name is ours by
    construction, so a container under it that records *another* server cannot be ours to keep and
    cannot be ours to remove either. Fail closed, and say why."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(125, "", "Conflict. The container name is already in use")
        if args[0] == "inspect":
            return sc._Done(0, "true|t-1|other-server-owner\n", "")
        return sc._Done(0, "", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    with pytest.raises(sc.ShellContainerError, match="another OpenBot server"):
        await manager()._ensure("t-1", tmp_path)
    assert not [c for c in seen["docker"] if c[0] == "rm"], \
        "another server's container was removed rather than left alone"


def test_the_container_records_which_server_owns_it(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(), owner="abc123")
    argv = sc.plan_container(config, "t-1", ws).argv
    assert f"{sc.OWNER_LABEL}=abc123" in argv


def test_an_owner_that_is_not_label_safe_is_neutralised():
    """A label is one line; an operator's state path could in principle carry a newline or an `=`,
    either of which would truncate the label or split it into two. An empty result reads as "not
    mine", which is the safe direction."""
    assert sc._label_value("abc123") == "abc123"
    assert sc._label_value("a\nb=c d") == "abcd"
    assert sc._label_value("\n") == ""


# --- what the bot is told (criterion 5, at the tool's edge) --------------------------------------------

async def test_run_shell_shows_the_limit_note_alongside_the_commands_output(tmp_path, monkeypatch, calls):
    """Criterion 5 end to end: an OOM kill reaches the caller with *no stderr at all* (SIGKILL leaves
    the command no chance to print), so the bare `exit code: 137` is all the model would see without
    this note. Driven through the real `run` and the real `_limit_note`, so nothing about the
    classification is stubbed out here."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        if args[0] == "exec" and sc.MEMORY_EVENTS in args:
            return sc._Done(0, "oom_kill 1\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)

    async def oom_spawn(*argv):
        seen["spawned"].append(argv)
        return FakeProc(b"", b"", 137)
    monkeypatch.setattr(sc, "_spawn", oom_spawn)

    out = await run_shell.ainvoke({"command": "python -c 'x = bytearray(10 ** 9)'", "timeout": 5,
                                   "runtime": rt(tmp_path, shell_containers=manager())})
    assert "exit code: 137" in out
    assert "memory limit" in out and "OPENBOT_SHELL_DOCKER_MEMORY" in out


async def test_run_shell_says_nothing_extra_when_no_limit_was_hit(tmp_path, monkeypatch, calls):
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        return sc._Done(0, "true\n", "")
    monkeypatch.setattr(sc, "_docker", fake_docker)

    async def failing_spawn(*argv):
        seen["spawned"].append(argv)
        return FakeProc(b"", b"boom\n", 1)
    monkeypatch.setattr(sc, "_spawn", failing_spawn)

    out = await run_shell.ainvoke({"command": "false", "timeout": 5,
                                   "runtime": rt(tmp_path, shell_containers=manager())})
    assert "exit code: 1" in out and "boom" in out
    assert "limit" not in out


# --- the settings that carry all of the above (criteria 2, 3, 4) --------------------------------------

def test_the_shipped_defaults_are_the_ones_the_documentation_names(monkeypatch):
    """Criterion 4's other half: "with defaults that can run this repository's test suite". The
    numbers are the ones the README and the manual publish, so a change here is a docs change too."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    for key in ("OPENBOT_SHELL_DOCKER_CPUS", "OPENBOT_SHELL_DOCKER_MEMORY",
                "OPENBOT_SHELL_DOCKER_PIDS_LIMIT", "OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert (config.cpus, config.memory, config.pids_limit, config.idle_timeout) == \
        (2.0, "2g", 512, 900.0)


def test_an_empty_limit_means_the_default_not_an_unlimited_container(monkeypatch):
    """An operator uncommenting a line in `.env.example` and leaving it blank gets the default, not an
    unparseable value and not "no ceiling" — removing the ceiling is the change #451 exists to make."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    for key in ("OPENBOT_SHELL_DOCKER_CPUS", "OPENBOT_SHELL_DOCKER_MEMORY",
                "OPENBOT_SHELL_DOCKER_PIDS_LIMIT", "OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT"):
        monkeypatch.setenv(key, "")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert (config.cpus, config.memory, config.pids_limit, config.idle_timeout) == \
        (2.0, "2g", 512, 900.0)


@pytest.mark.parametrize("field", ["CPUS", "PIDS_LIMIT"])
def test_a_resource_limit_of_zero_is_refused_at_startup(monkeypatch, field):
    """Docker reads `--cpus 0` and `--pids-limit 0` as *no* ceiling, so accepting them would hand the
    container the whole host — silently, and in the opposite direction to the setting's purpose."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv(f"OPENBOT_SHELL_DOCKER_{field}", "0")
    with pytest.raises(ValidationError, match=f"OPENBOT_SHELL_DOCKER_{field}"):
        Settings(_env_file=None)


def test_an_idle_timeout_of_zero_is_kept_as_zero(monkeypatch):
    """Unlike the resource limits, 0 is meaningful here: it turns the sweeper off. Falling back to the
    default would silently ignore the setting."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT", "0")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.idle_timeout == 0


def test_two_servers_with_different_state_do_not_share_an_identity(tmp_path, monkeypatch):
    """Either half of the material is enough to tell two servers apart. The database is *held equal*
    here, so only the state directory can account for the difference — otherwise a version that read
    the database alone would still pass, which is the point of splitting this from the test below."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com/openbot")
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path / "one"))
    one = Settings(_env_file=None).shell_docker_owner
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path / "two"))
    two = Settings(_env_file=None).shell_docker_owner
    assert one and two and one != two


def test_one_server_keeps_one_identity_and_it_is_not_its_path(tmp_path, monkeypatch):
    """A label is visible to anything that can talk to the daemon, and a host path says more than it
    needs to."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path / "state"))
    first = Settings(_env_file=None).shell_docker_owner
    second = Settings(_env_file=None).shell_docker_owner
    assert first == second
    assert "/" not in first and str(tmp_path) not in first


def test_a_server_that_cannot_say_where_it_is_has_no_identity(monkeypatch):
    """An empty owner is the fail-safe direction, and it needs *both* halves to be missing: a server
    with an external database still names itself by whatever state it keeps, and a server with no root
    directory still names itself by its own database URL. The sweep then runs for the containers that
    carry that value and nothing is swept when there is genuinely nothing to compare against."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com/openbot")
    owner = Settings(_env_file=None).shell_docker_owner
    assert owner, "a server with a database URL still has an identity to record"
    # And its own identity, distinct from any other server's, which is the property the sweep needs.
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com/other")
    assert Settings(_env_file=None).shell_docker_owner != owner


def test_the_new_settings_are_not_runtime_editable():
    """Criterion 4's boundary, the same shape as `shell_docker` itself: a limit a bot can raise through
    the settings API is not a limit. Env-only, deliberately."""
    from openbot.runtime.app_settings import TUNABLES
    for field in ("shell_docker_cpus", "shell_docker_memory", "shell_docker_pids_limit",
                  "shell_docker_idle_timeout"):
        assert field not in TUNABLES
        assert field.removeprefix("shell_docker_") not in TUNABLES


# --- the wiring the settings travel through (criteria 2, 4) -------------------------------------------


def test_the_settings_reach_the_container_the_sandbox_starts(tmp_path, monkeypatch):
    """The wiring, not just the formatter. `_limit_args` is unit-tested against a config built by hand,
    so a bug in `Settings.shell_docker_config` — a field left at its default, or an argument passed to
    the wrong key — would keep every one of those tests green while the real container got the wrong
    ceiling. This drives env → `Settings` → the `docker run` argv."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_CPUS", "4")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_MEMORY", "4g")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_PIDS_LIMIT", "256")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT", "60")
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path / "state"))
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    ws = tmp_path / "workspace"
    ws.mkdir()
    argv = sc.plan_container(config, "t-1", ws).argv
    assert argv[argv.index("--cpus") + 1] == "4"
    assert argv[argv.index("--memory") + 1] == "4g"
    assert argv[argv.index("--pids-limit") + 1] == "256"
    assert config.idle_timeout == 60, "the sweeper's clock did not come from the setting"


async def test_startup_and_shutdown_wire_the_sweeper(settings, monkeypatch):
    """Criterion 2's wiring, at the only place that can get it wrong: `start_sweeper`/`stop_sweeper`
    are unit-tested above, but a helper nobody calls reaps nothing. Driven through the real lifespan —
    `start_background` and `stop_background` — so a dropped call fails here.

    `reclaim` is stubbed for the same reason `test_logging` stubs it: the real one queries the daemon
    and removes every `openbot.shell=1` container it does not recognise, which is the machine of
    whoever is validating this. The `_docker` tripwire is the guard on that stub."""
    from asgi_lifespan import LifespanManager

    from openbot.main import create_app

    async def no_reclaim(_services):  # records nothing; the point is only that the daemon is not hit
        pass

    async def no_docker(*args, **kwargs):
        raise AssertionError(f"the unit suite reached the real Docker daemon: docker {args[0]}")

    monkeypatch.setattr(sc, "reclaim", no_reclaim)
    monkeypatch.setattr(sc, "_docker", no_docker)
    monkeypatch.setattr(settings, "shell_docker", True)
    monkeypatch.setattr(settings, "shell_docker_image", "python:3.14-bookworm")
    app = create_app(settings)
    async with LifespanManager(app):
        task = getattr(app.state.services, "_shell_sweeper", None)
        assert isinstance(task, asyncio.Task), "startup did not start the idle sweeper"
    assert task.done(), "shutdown did not stop the idle sweeper"


# --- the sandbox's own environment: credential and git identity (#452) ---------------------------------
#
# Criterion 4 (a GitHub credential limited to chosen repositories), criterion 5 (it does not end up in
# logs, run events or the workspace) and criterion 6 (the README demo works in the sandbox, which for a
# commit needs an author). Everything here runs without Docker: the daemon is a seam, so the decisions
# — what the argv contains, what the delivered bytes are, what a rotation does — are all checkable.

def credential_manager(token: str = "ghp_TOKEN_abc", **kw) -> sc.ShellContainerManager:
    return sc.ShellContainerManager(replace(manager().config, github_token=token, **kw))


async def test_a_github_credential_reaches_the_command_without_touching_any_argv(tmp_path, monkeypatch):
    """Criterion 5's mechanics, at the level the leak would happen.

    A token handed over as `docker run -e` would sit in the container's `Config.Env` for anyone who can
    `docker inspect`; as `docker exec -e` it would sit in the host `docker` client's argv where `ps`
    shows it. So the only acceptable place for the value is the stdin of a write whose command line
    names a *path*. This asserts all three: the bytes arrive, the argv has no token, and the container's
    own plan label has no token either (it is printed in log lines)."""
    seen = {"docker": [], "stdin": [], "spawned": []}

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        seen["stdin"].append(kwargs.get("input"))
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")

    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    out = await credential_manager().run(thread_id="t-1", workspace_root=ws, command="gh auth status",
                                         timeout=5)
    assert out.exit_code == 0
    token = "ghp_TOKEN_abc"
    # It was really handed over, exactly once, on a pipe: the delivery is not vacuous.
    writes = [s for s in seen["stdin"] if s is not None]
    assert len(writes) == 1 and token.encode() in writes[0]
    # ...and nowhere a command line could show it. Every argv the daemon and the command client saw.
    for argv in seen["docker"] + seen["spawned"]:
        assert not [a for a in argv if token in a], f"the token reached an argv: {argv}"
    # The plan record goes on a label and into log lines, so it must not carry the value either.
    runs = [c for c in seen["docker"] if c[0] == "run"]
    label = next(a for a in runs[0] if a.startswith(f"{sc.MASK_LABEL}="))
    assert token not in label, "the token was folded into the record that is put on a label and logged"


def test_the_credential_tmpfs_and_wrapper_follow_whether_there_is_anything_to_deliver(tmp_path):
    """A container can only be handed the credential if it was built with somewhere to put it, so the
    *presence* of the credential is part of the plan: the tmpfs and the sourcing wrapper appear
    together, and a sandbox with neither credential nor identity has neither."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    plain = ShellDockerConfig("img:1", "1000", "1000", ())
    plan = sc.plan_container(plain, "t-1", ws).argv
    assert not [a for a in plan if sc.SANDBOX_ENV_DIR in a]

    with_cred = replace(plain, github_token="ghp_x", git_identity="")
    plan = sc.plan_container(with_cred, "t-1", ws).argv
    tmpfs = [plan[i + 1] for i, a in enumerate(plan) if a == "--tmpfs"]
    assert tmpfs == [f"{sc.SANDBOX_ENV_DIR}:rw,mode=700,uid=1000,gid=1000"], \
        "the credential had nowhere to live, so `_serve_sandbox_env` would write nowhere"
    # It is a *tmpfs*, not a bind mount: nothing written into it can reach the host's disk, and no
    # host path is involved at all. The workspace stays the one and only bind mount.
    assert [plan[i + 1] for i, a in enumerate(plan) if a == "-v"] == [f"{ws.resolve()}:{sc.WORKSPACE}"]


def test_the_sourcing_wrapper_is_used_iff_there_is_something_to_deliver():
    """`_exec_wrapper` decides what the command's shell does before it `exec`s: the sourcing wrapper when
    there is a file to source, the plain one when there is not. The "not" case needs *both* the token and
    the identity emptied — the shipped identity default means an unconfigured sandbox does source a file."""
    assert credential_manager(token="", git_identity="")._exec_wrapper() == sc.EXEC_WRAPPER
    assert credential_manager(token="ghp_x")._exec_wrapper() == sc.EXEC_WRAPPER_WITH_ENV
    # The identity alone is enough to make the file real, which is why the default sandbox sources one.
    assert credential_manager(token="", git_identity="Bot <b@e.invalid>")._exec_wrapper() == \
        sc.EXEC_WRAPPER_WITH_ENV
    assert sc.EXEC_WRAPPER_WITH_ENV.startswith("echo $$ >")
    # The file path is compiled in from a constant: the argv the wrapper comes from carries no value.
    assert sc.SANDBOX_ENV_FILE in sc.EXEC_WRAPPER_WITH_ENV


def test_rotating_the_token_reuses_the_container_but_turning_it_on_remakes_it(tmp_path):
    """The line between a *value* and a *shape*. A new token is the same container (it is delivered per
    command), so rotating one costs nothing; going from no credential to a credential is a different
    container, because the boolean in the plan it records changed and the plan is what a container is
    compared against. (With the identity emptied as well there is no tmpfs at all, which is the
    stronger version of the same reason — see
    `test_the_shipped_default_configuration_delivers_the_identity_file_and_its_wrapper`.)

    The equality below is the *only* thing standing between the credential and the label it would leak
    through: a digest that folded in the token, or a hash of it, would be a stable fingerprint of a
    secret on every container, in `docker inspect`, and in the startup log line. So the record is
    asserted to be exactly the booleans, for any value at all."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    def sig(config: ShellDockerConfig) -> str:
        return sc.plan_signature(config, sc.plan_masks(config, ws))

    base = ShellDockerConfig("img:1", "1000", "1000", ())
    one = replace(base, github_token="ghp_one")
    # The record names the *shape*, and nothing derived from the value — not even a hash of it.
    assert sc.sandbox_env_pool_entry(one) == "git_credential=1 git_identity=0"
    assert sc.sandbox_env_pool_entry(replace(base, github_token="ghp_two")) == \
        sc.sandbox_env_pool_entry(one)
    assert sig(base) != sig(one), \
        "a container built without the tmpfs would be reused for a credential it cannot hold"
    assert sig(one) == sig(replace(base, github_token="ghp_two")), \
        "rotating the token would needlessly replace a running container"
    assert sig(base) != sig(replace(base, git_identity="A <a@b.c>")), \
        "the identity arrives through the same file, so it is a changed plan too"


async def test_a_token_that_cannot_be_a_shell_word_is_refused(tmp_path, monkeypatch, calls):
    """A value with a newline is not expressible in the file that is *sourced*, and a file whose meaning
    is not the token it was given is worse than no file: the command would fail with `bad credentials`
    while the operator believes a good token is configured. So it is refused, before any command runs."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    for bad in ("ghp_ok\nrm -rf /workspace", "ghp_ok\r", "ghp_ok\0"):
        mgr = credential_manager(token=bad)
        with pytest.raises(sc.ShellContainerError, match="newline or NUL"):
            await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    assert not [c for c in seen["docker"] if c[0] == "run"], "a refused credential still started a container"


def test_the_sandbox_env_file_quotes_every_value_so_a_token_cannot_break_out():
    """The file is shell code, so a token containing a quote, a space or a `$` must stay a literal."""
    text = sc.sandbox_env(token="gh'p $HOME `id`", identity='A "Bot" <a@b.c>')
    # The hostile token appears exactly as a single-quoted word: `'` -> `'\''`.
    assert "export GH_TOKEN='gh'\\''p $HOME `id`'" in text
    assert "export GH_TOKEN='gh'p $HOME `id`'" not in text, "the quote was not escaped"
    # Sourcing it in a real shell yields the token byte for byte, and evaluates nothing.
    assert 'export GIT_AUTHOR_NAME=\'A "Bot"\'' in text
    assert "export GIT_AUTHOR_EMAIL='a@b.c'" in text
    # The git side is configured through the environment, so no config file is written anywhere.
    assert "GIT_CONFIG_VALUE_0='!gh auth git-credential'" in text
    assert "export GIT_CONFIG_GLOBAL=/dev/null" in text


def test_no_sandbox_env_is_delivered_when_the_identity_and_credential_are_both_empty():
    """The empty case, spelled out: with *nothing* configured — no token and no usable identity — the
    sandbox gets no file, no tmpfs and no wrapper step, so there is no credential mechanism to leak in
    the first place.

    Note that this is **not** the shipped default. `DEFAULT_SHELL_GIT_IDENTITY` is non-empty, so a
    default sandbox does get the file and the tmpfs (carrying the identity, no `GH_TOKEN`); this test
    constructs the config with an empty identity because that is the case that produces no file. The
    off-by-default claim belongs to the *token*, and `test_the_credential_tmpfs_and_wrapper_follow_
    whether_there_is_anything_to_deliver` plus `test_the_shipped_default_configuration_delivers_the_
    identity_file_and_its_wrapper` below pin both directions."""
    empty = ShellDockerConfig("img:1", "1000", "1000", ())
    assert sc.sandbox_env_material(empty) is None
    assert sc.sandbox_env_pool_entry(empty) == "git_credential=0 git_identity=0"
    # An identity that names nothing usable is not delivered either: a half-parse would write an empty
    # e-mail, which fails a commit with the very error the setting exists to prevent.
    assert sc.sandbox_env_material(replace(empty, git_identity="Nobody")) is None
    assert sc.sandbox_env_material(replace(empty, git_identity="Bot <bot@example.invalid>")) is not None


def test_the_shipped_default_configuration_delivers_the_identity_file_and_its_wrapper(tmp_path, monkeypatch):
    """The claim that was wrong on four surfaces, pinned in both directions: the *shipped default* is
    not the empty config. `OPENBOT_SHELL_DOCKER=1` with no credential and no identity override resolves
    the non-empty `DEFAULT_SHELL_GIT_IDENTITY`, so the default sandbox gets the environment file, the
    tmpfs that holds it and the sourcing wrapper — carrying the identity and **no** `GH_TOKEN`.

    Built through `Settings`, not a hand-made dataclass, because the bug was precisely that a dataclass
    with an empty identity is *not* what an unconfigured install produces."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_GIT_IDENTITY", raising=False)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert config.github_token == "", "the token is the part that is off by default"
    assert config.git_identity == DEFAULT_SHELL_GIT_IDENTITY != ""

    material = sc.sandbox_env_material(config)
    assert material is not None, "the shipped default delivers a file; only an emptied identity does not"
    assert "GH_TOKEN" not in material, "the default file must carry no credential"
    assert "export GIT_AUTHOR_EMAIL='openbot-shell@users.noreply.github.com'" in material

    ws = tmp_path / "workspace"
    ws.mkdir()
    # ...and the container built for it really carries somewhere to put that file.
    plan = sc.plan_container(config, "t-default", ws).argv
    tmpfs = [plan[i + 1] for i, a in enumerate(plan) if a == "--tmpfs"]
    assert [t for t in tmpfs if t.startswith(sc.SANDBOX_ENV_DIR)] , \
        "the default plan has no environment tmpfs, so the identity's file could not be delivered"
    assert sc.sandbox_env_pool_entry(config) == "git_credential=0 git_identity=1"
    assert sc.ShellContainerManager(config)._exec_wrapper() == sc.EXEC_WRAPPER_WITH_ENV, \
        "the default sandbox does not source the file it is given"


async def test_a_failed_delivery_is_logged_without_the_credential(tmp_path, monkeypatch, calls, caplog):
    """The delivery can fail (a container that vanished under the plan), and the command still runs —
    reporting the credential it lacks rather than being refused. What must never happen is that the
    token reaches a log record while saying so."""
    seen, _ = calls

    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        if args[0] == "exec" and "-i" in args:
            return sc._Done(1, "", "Error: No such container: containerid")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")

    monkeypatch.setattr(sc, "_docker", fake_docker)
    monkeypatch.setattr(sc, "READY_POLL", 0.0)
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    token = "ghp_LEAK_ME_9f2"
    ws = tmp_path / "workspace"
    with caplog.at_level("DEBUG", logger="openbot"):
        result = await credential_manager(token=token).run(thread_id="t-1", workspace_root=ws,
                                                           command="true", timeout=5)
    assert result.exit_code == 0, "a failed delivery must not fail the command"
    assert any("could not place" in r.getMessage() for r in caplog.records), \
        "a failed delivery was silent"
    assert not [r for r in caplog.records if token in r.getMessage()], "the token reached a log record"


async def test_a_failed_delivery_still_fails_the_command_when_it_cannot_start_a_container(
        tmp_path, monkeypatch, calls):
    """The counterpart: the credential not arriving is *not* an error, but the container not existing
    still is. A `_spawn` failure is the container's, not the credential's."""
    seen, _ = calls

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        raise OSError("no such container")

    monkeypatch.setattr(sc, "_spawn", fake_spawn)
    r = rt(tmp_path, shell_containers=credential_manager())
    out = await run_shell.ainvoke({"command": "true", "runtime": r})
    assert out.startswith("error:") and "no such container" in out


# --- the credential and identity come from the environment, and the token is never printed (#452) -----

def test_the_github_token_and_identity_come_from_the_environment_only(monkeypatch):
    """The same boundary as the rest of the group: env only, so a bot cannot hand itself the operator's
    access through `PATCH /settings`, and unset means the sandbox has none — not an empty credential."""
    for var in ("OPENBOT_SHELL_DOCKER_GITHUB_TOKEN", "OPENBOT_SHELL_DOCKER_GIT_IDENTITY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.github_token == ""
    assert config.git_identity, "the shipped default identity would leave a commit impossible"
    assert "OpenBot" in config.git_identity and "@" in config.git_identity

    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_GITHUB_TOKEN", "ghp_from_env")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_GIT_IDENTITY", "Operator <op@example.org>")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert config.github_token == "ghp_from_env"
    assert config.git_identity == "Operator <op@example.org>"
    from openbot.runtime.app_settings import TUNABLES
    assert not [k for k in TUNABLES if "github_token" in k or "git_identity" in k]


def test_the_token_is_a_secret_to_pydantic_but_the_identity_is_not(monkeypatch):
    """`SecretStr` is the second line of defence: an accidental `repr`, a traceback, or a
    `model_dump` of the settings must print `**********`. It is not the *first* line — nothing in the
    sandbox path logs the value — but it does not depend on that discipline holding."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_GITHUB_TOKEN", "ghp_SECRET_4b1")
    settings = Settings(_env_file=None)
    assert "ghp_SECRET_4b1" not in repr(settings)
    assert "ghp_SECRET_4b1" not in str(settings.shell_docker_github_token)
    assert settings.shell_docker_github_token is not None
    assert settings.shell_docker_github_token.get_secret_value() == "ghp_SECRET_4b1"
    # The identity is documentation, not a credential, and belongs plainly readable.
    assert "***" not in settings.shell_docker_git_identity


# --- `patch_file` in the same container (#456) --------------------------------------------------------


class _PatchProc:
    """A command client that records the stdin it was given, so a test can prove the *diff* travelled
    on the pipe rather than in an argument (visible in `ps` on the host)."""

    def __init__(self, out: bytes = b"patching file hello.txt\n", err: bytes = b"", rc: int = 0,
                 hang: bool = False) -> None:
        self._out, self._err, self._rc, self._hang = out, err, rc, hang
        self.got: bytes | None = None
        self.killed = False
        self.returncode: int | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        self.got = input
        if self._hang:
            await asyncio.Event().wait()          # never returns; the caller's timeout fires
        self.returncode = self._rc
        return self._out, self._err

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


DIFF_456 = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-World\n+Universe\n"


def patch_tool(runtime: ToolRuntime, **kwargs: object) -> object:
    return {"path": "hello.txt", "diff_input": DIFF_456, "runtime": runtime, **kwargs}


def container_runtime(root: Path, manager) -> ToolRuntime:
    root.mkdir(parents=True, exist_ok=True)
    ctx = RunContext("b", "bot", "Bot", "t-1", "r", root, None, shell_containers=manager)
    return ToolRuntime(context=ctx, store=None, state={}, tool_call_id="c", config={},
                       stream_writer=lambda *_: None)


def _spy_host_exec(monkeypatch) -> list:
    """Fail the test if anything runs `patch(1)` on the host: the whole point of #456 is that it does
    not. Returns the (empty) call list for an explicit assertion."""
    seen: list = []

    async def no_host(*argv, **kwargs):
        seen.append(argv)
        raise AssertionError(f"the host path ran: {argv}")

    monkeypatch.setattr(files_mod.asyncio, "create_subprocess_exec", no_host)
    return seen


async def test_patch_execs_patch_inside_the_container_with_the_diff_on_stdin(tmp_path, monkeypatch,
                                                                            calls):
    """#456 criterion 1: the patch is applied by the container's own `patch(1)`, and the diff travels
    on stdin — not in `docker exec`'s argv, where `ps` on the host would show it."""
    seen, _ = calls
    proc = _PatchProc()

    async def fake_spawn(*argv):
        seen["spawned"].append(argv)
        return proc

    monkeypatch.setattr(sc, "_spawn", fake_spawn)
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "hello.txt"
    target.write_text("World\n")
    result = await patch_file.ainvoke(patch_tool(container_runtime(ws, manager())))
    assert result == "patching file hello.txt"
    argv = seen["spawned"][0]
    assert argv[0] == "exec" and "-i" in argv, "the diff has nowhere to travel without `-i`"
    assert argv[argv.index("--workdir") + 1] == sc.WORKSPACE
    # The command is the container's `patch`, with the in-container path of the target file.
    assert argv[-1] == f"patch -p1 --posix {sc.WORKSPACE}/hello.txt"
    assert DIFF_456 not in " ".join(argv), "the diff was passed as an argument"
    assert proc.got == DIFF_456.encode(), "the diff did not arrive on the pipe"


async def test_patch_runs_in_the_same_container_run_shell_made(tmp_path, monkeypatch, calls):
    """#456 criterion 1: one container per thread — the patch reuses the container `run_shell` made
    rather than starting its own, and the `rm`/re-plan rules apply to it unchanged."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = manager()
    await mgr.run(thread_id="t-1", workspace_root=ws, command="true", timeout=5)
    await mgr.patch(thread_id="t-1", workspace_root=ws, path=ws / "hello.txt",
                    patch_content=DIFF_456, dry_run=False, backup=False, strip_level=1)
    assert len([c for c in seen["docker"] if c[0] == "run"]) == 1, \
        "the patch started a second container instead of joining the thread's"
    assert not [c for c in seen["docker"] if c[0] == "rm"]


async def test_the_claim_is_given_back_when_the_patch_fails(tmp_path, monkeypatch, calls):
    """The lifecycle `run` and `patch` share: a claim taken by `prepare` is released by `finish` even
    when the command cannot start, or the thread's container could never be swept again."""
    _, _ = calls

    async def no_spawn(*argv):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(sc, "_spawn", no_spawn)
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = manager()
    with pytest.raises(sc.ShellContainerError):
        await mgr.patch(thread_id="t-1", workspace_root=ws, path=ws / "f", patch_content=DIFF_456,
                        dry_run=False, backup=False, strip_level=1)
    assert mgr._active == {}, "the failed patch left the thread claimed for the life of the process"


async def test_a_timed_out_patch_stops_the_tree_and_reports_it(tmp_path, monkeypatch, calls):
    seen, _ = calls
    proc = _PatchProc(hang=True)
    monkeypatch.setattr(sc, "_spawn", lambda *a: _as_proc(proc))
    monkeypatch.setattr(sc, "_docker", _kill_works(seen))
    ws = tmp_path / "workspace"
    ws.mkdir()
    result = await manager().patch(thread_id="t-1", workspace_root=ws, path=ws / "f",
                                   patch_content=DIFF_456, dry_run=False, backup=False,
                                   strip_level=1, timeout=0.05)
    assert result.timed_out and result.exit_code == -1
    assert any(c[0] == "exec" and "kill" in " ".join(c) for c in seen["docker"]), \
        "the patch tree inside the container was not stopped"


async def _as_proc(proc):
    return proc


def _kill_works(seen):
    async def fake_docker(*args, **kwargs):
        seen["docker"].append(args)
        joined = " ".join(args)
        if args[:1] == ("exec",) and "cat" in args:
            return sc._Done(0, "7\n", "")
        if "kill -s KILL" in joined:
            return sc._Done(0, "", "")
        if "kill -s 0" in joined:
            return sc._Done(1, "", "")            # the group is gone: the kill in place worked
        if args[:1] == ("exec",):
            return sc._Done(0, "", "")
        if args[0] == "run":
            return sc._Done(0, "containerid\n", "")
        if args[0] == "inspect":
            return sc._Done(0, "true\n", "")
        return sc._Done(0, "", "")
    return fake_docker


async def test_patch_file_reports_a_failed_patch_the_host_way(tmp_path, monkeypatch, calls):
    """The result contract is the host's, so a bot that handles `patch_file` today handles it in the
    sandbox unchanged: non-zero exit becomes `error: patch failed (exit N): ...`."""
    _, _ = calls
    proc = _PatchProc(out=b"", err=b"Hunk #1 FAILED at 1.\n", rc=1)
    monkeypatch.setattr(sc, "_spawn", lambda *a: _as_proc(proc))
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.txt").write_text("World\n")
    result = await patch_file.ainvoke(patch_tool(container_runtime(ws, manager())))
    assert result.startswith("error: patch failed (exit 1):")
    assert "Hunk #1 FAILED" in result


async def test_patch_file_never_patches_on_the_host_when_the_container_is_unavailable(tmp_path,
                                                                                     monkeypatch):
    """#456 criterion 2, at the tool's edge: a container that cannot start is an error result. The
    host `patch(1)` is not reached — this test fails if it is."""
    seen_host = _spy_host_exec(monkeypatch)

    async def no_docker(*args, **kwargs):
        raise sc.ShellContainerError("docker is not available (FileNotFoundError: docker)")

    monkeypatch.setattr(sc, "_docker", no_docker)
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "hello.txt"
    target.write_text("World\n")
    mgr = sc.ShellContainerManager(ShellDockerConfig(image="img:1", uid="1000", gid="1000",
                                                     hidden_files=()))
    result = await patch_file.ainvoke(patch_tool(container_runtime(ws, mgr)))
    assert result.startswith("error:")
    assert "docker is not available" in result
    assert seen_host == [], "the host `patch(1)` was reached"
    assert target.read_text() == "World\n", "the patch was applied on the host anyway"


async def test_patch_file_on_the_host_keeps_its_behaviour_when_the_mode_is_off(tmp_path,
                                                                             monkeypatch):
    """#456 criterion 3: with the container mode off — the default, and what every inline `RunContext`
    gets — the tool runs the host `patch(1)` exactly as before and never consults the container."""
    async def host_patch(*argv, **kwargs):
        class _P:
            returncode = 0

            async def communicate(self, input=None):
                return b"patching file hello.txt\n", b""
        return _P()

    monkeypatch.setattr(files_mod.asyncio, "create_subprocess_exec", host_patch)
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.txt").write_text("World\n")
    ctx = RunContext("b", "bot", "Bot", "t-1", "r", ws, None, shell_containers=None)
    rt = ToolRuntime(context=ctx, store=None, state={}, tool_call_id="c", config={},
                     stream_writer=lambda *_: None)
    result = await patch_file.ainvoke(patch_tool(rt))
    assert result == "patching file hello.txt"


def test_an_in_container_path_outside_the_workspace_is_a_bug_not_a_fallback():
    """`_in_container` translates only within the mount; a path outside it is already refused by
    `resolve_in_workspace` at the tool's edge, so reaching here with one raises rather than quietly
    patching somewhere else."""
    with pytest.raises(ValueError):
        sc.ShellContainerManager._in_container(Path("/tmp/workspace"), Path("/etc/passwd"))


async def test_the_command_client_is_given_a_stdin_pipe_so_a_patch_can_travel(monkeypatch):
    """The seam the *live* suite broke on (#456), which no faked `_spawn` could see.

    `_exec` hands the diff to `communicate(input)`, and `communicate` writes **nothing at all** when
    the client has no stdin of its own: no error, the bytes never leave the host, and the container's
    `patch` reads an empty diff and exits 0 — a "successful" patch that changed no file. Every unit
    test faked `_spawn` and so recorded the `input` it was handed regardless, which is exactly why the
    real daemon was needed to find it. This pins the property at the seam.

    A real `cat` stands in for `docker`, spawned with the very kwargs `_spawn` chose, so the test
    proves the bytes arrive rather than merely that a keyword was passed."""
    kwargs_seen: dict = {}
    real = asyncio.create_subprocess_exec

    async def spawn_cat(*argv, **kwargs):
        kwargs_seen.update(kwargs)
        return await real("cat", **kwargs)

    monkeypatch.setattr(sc.asyncio, "create_subprocess_exec", spawn_cat)
    proc = await sc._spawn("exec", "-i", "cid", "cat")
    out, _ = await proc.communicate(b"the diff\n")
    assert kwargs_seen.get("stdin") is asyncio.subprocess.PIPE, \
        "without a stdin pipe of its own, `communicate(input)` silently writes nothing"
    assert out == b"the diff\n", "the diff never reached the command"


async def test_run_shell_still_hands_the_command_no_stdin(tmp_path, monkeypatch, calls):
    """The other half of the seam: a `run_shell` command does not read a diff, so its exec carries no
    `-i` — the container's process sees stdin as it did before #456, even though the *client* now
    always holds a pipe."""
    seen, _ = calls
    monkeypatch.setattr(sc, "_spawn", lambda *a: _ok(seen, a))
    ws = tmp_path / "workspace"
    ws.mkdir()
    await manager().run(thread_id="t-1", workspace_root=ws, command="echo hi", timeout=5)
    assert "-i" not in seen["spawned"][0], "`run_shell` was given a stdin it never had"
    await manager().patch(thread_id="t-1", workspace_root=ws, path=ws / "f",
                          patch_content=DIFF_456, dry_run=False, backup=False, strip_level=1)
    assert "-i" in seen["spawned"][-1], "the patch got no stdin to travel on"


# --- the host-path map, for a backend in a container with the host's socket (#145, design section 6) --

HOST_MAP = (("/workspace", "/srv/openbot/workspace"),)


def test_to_host_without_a_map_is_the_identity(tmp_path):
    """The host case, which is what every other test here builds: with no mapping configured there is
    nothing to translate, and a path must reach `docker run` exactly as before."""
    ws = tmp_path / "workspace"
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=())
    assert sc.to_host(ws, config) == ws


def test_to_host_translates_the_workspace_root_and_what_lies_under_it():
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(),
                               host_paths=HOST_MAP)
    assert sc.to_host(Path("/workspace"), config) == Path("/srv/openbot/workspace")
    assert sc.to_host(Path("/workspace/threads/one"), config) == \
        Path("/srv/openbot/workspace/threads/one")


def test_to_host_refuses_a_path_no_mapping_covers():
    """With a map configured, "this path is on the host too" is not this server's assumption to make:
    guessing would mount the operator's own directory — or, for a path that merely *starts* with a
    mapped one (`/workspace-other` is a different directory from `/workspace`), mount the wrong file.
    So it refuses, and the command fails closed."""
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(),
                               host_paths=HOST_MAP)
    for uncovered in ("/workspace-other", "/workspace-other/sub", "/somewhere/else"):
        with pytest.raises(sc.ShellContainerError, match=uncovered):
            sc.to_host(Path(uncovered), config)


def test_to_host_prefers_the_longest_matching_prefix():
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(),
                               host_paths=(("/workspace", "/srv/ws"), ("/workspace/root", "/data/root")))
    assert sc.to_host(Path("/workspace/root/.openbot"), config) == Path("/data/root/.openbot")
    assert sc.to_host(Path("/workspace/threads"), config) == Path("/srv/ws/threads")


def test_the_plan_mounts_the_translated_host_path():
    """The whole point of the map: the source handed to the daemon is the *host* path, because that is
    the filesystem `dockerd` resolves it against."""
    config = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=(),
                               host_paths=HOST_MAP)
    plan = sc.plan_container(config, "t-1", Path("/workspace"))
    mounts = [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-v"]
    assert f"/srv/openbot/workspace:{sc.WORKSPACE}" in mounts
    assert f"/workspace:{sc.WORKSPACE}" not in mounts, \
        "the mount source was not translated, so the daemon would mount its own /workspace"


def test_the_host_map_is_part_of_the_plan_so_a_change_remakes_the_container(tmp_path):
    """A container's mount source is fixed by `docker run`. Changing the map must therefore change the
    recorded signature, or a command would keep running against the old host path while the operator
    believes the new one applies."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    plain = ShellDockerConfig(image="img:1", uid="1000", gid="1000", hidden_files=())
    mapped = replace(plain, host_paths=HOST_MAP)
    assert sc.plan_signature(plain, sc.plan_masks(plain, ws)) != \
        sc.plan_signature(mapped, sc.plan_masks(plain, ws))
    assert sc.plan_signature(mapped, sc.plan_masks(mapped, ws)) != \
        sc.plan_signature(replace(mapped, host_paths=(("/workspace", "/other"),)),
                          sc.plan_masks(mapped, ws))


def test_shell_docker_host_paths_comes_from_the_environment_as_pairs(monkeypatch):
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HOST_PATHS",
                       "/workspace=/srv/openbot/workspace, /data=/srv/openbot/data")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None
    assert config.host_paths == (("/workspace", "/srv/openbot/workspace"),
                                 ("/data", "/srv/openbot/data"))
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", "")
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.host_paths == ()


def test_a_relative_host_path_mapping_is_refused(monkeypatch):
    """Docker resolves a relative mount source against *its own* working directory, so a relative
    mapping translates into something the config cannot predict. Refused at startup."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", "workspace=./host-workspace")
    with pytest.raises(ValidationError, match="absolute paths"):
        Settings(_env_file=None)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", "/workspace")
    with pytest.raises(ValidationError, match="OPENBOT_SHELL_DOCKER_HOST_PATHS"):
        Settings(_env_file=None)


def test_a_containerised_backend_with_a_socket_and_no_map_is_refused(monkeypatch):
    """Design section 6: the socket alone would make the daemon mount the *host's* /workspace. With no
    mapping there is nothing that says how the two line up, so the server refuses to start rather than
    run every command somewhere the operator did not choose."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", raising=False)
    monkeypatch.setattr("openbot.config.in_container", lambda: True)
    monkeypatch.setattr("openbot.config.docker_endpoint_reachable", lambda: True)
    with pytest.raises(ValidationError, match="OPENBOT_SHELL_DOCKER_HOST_PATHS is empty"):
        Settings(_env_file=None)


def test_the_refusal_needs_both_a_container_and_a_reachable_daemon(monkeypatch):
    """Neither half alone is a problem: a host backend resolves the paths itself, and a container with
    no daemon simply has the mode fail closed per command (as it did before this feature)."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", raising=False)
    monkeypatch.setattr("openbot.config.in_container", lambda: False)
    monkeypatch.setattr("openbot.config.docker_endpoint_reachable", lambda: True)
    assert Settings(_env_file=None).shell_docker_config is not None      # host backend: fine
    monkeypatch.setattr("openbot.config.in_container", lambda: True)
    monkeypatch.setattr("openbot.config.docker_endpoint_reachable", lambda: False)
    assert Settings(_env_file=None).shell_docker_config is not None      # no daemon to reach: fine


def test_a_map_lifts_the_refusal(monkeypatch):
    """And the way out the error names: saying how the paths map makes the containerised setup valid."""
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER_HOST_PATHS", "/workspace=/srv/openbot/workspace")
    monkeypatch.setattr("openbot.config.in_container", lambda: True)
    monkeypatch.setattr("openbot.config.docker_endpoint_reachable", lambda: True)
    config = Settings(_env_file=None).shell_docker_config
    assert config is not None and config.host_paths == HOST_MAP


def test_the_refusal_does_not_apply_when_the_mode_is_off(monkeypatch):
    monkeypatch.delenv("OPENBOT_SHELL_DOCKER", raising=False)
    monkeypatch.setattr("openbot.config.in_container", lambda: True)
    monkeypatch.setattr("openbot.config.docker_endpoint_reachable", lambda: True)
    assert Settings(_env_file=None).shell_docker_config is None


def test_docker_endpoint_reachable_honours_docker_host(tmp_path, monkeypatch):
    """The endpoint the mode will really use decides, and `DOCKER_HOST` names it: a unix socket is
    reachable when it exists, a TCP endpoint is a remote daemon and needs no local file, and with
    nothing set the check is the default socket the override mounts."""
    from openbot.config import DOCKER_SOCKET_PATH, docker_endpoint_reachable

    sock = tmp_path / "docker.sock"
    monkeypatch.setenv("DOCKER_HOST", f"unix://{sock}")
    assert not docker_endpoint_reachable()
    sock.touch()
    assert docker_endpoint_reachable()
    monkeypatch.setenv("DOCKER_HOST", "tcp://daemon.example:2375")
    assert docker_endpoint_reachable()
    monkeypatch.delenv("DOCKER_HOST")
    assert docker_endpoint_reachable() == Path(DOCKER_SOCKET_PATH).exists()

