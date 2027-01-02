"""The opt-in host-socket compose override, checked as files (#145, design note section 6).

The point of `compose.shell-optin.yaml` existing at all is that a plain `docker compose up` gives the
backend **no** Docker socket: giving it the host's socket is opting in to "this backend can own your
host", and a socket a `up` picks up by itself would make that the silent default. These tests pin both
directions of that — the base file must not reach a socket, and the override must actually mount the
one the mode needs — because either alone is satisfiable by an accident: a base file that happened to
drop the socket, or an override that no longer mounts anything and so would leave the sandbox unable
to start a container at all.

They read the files, not the running daemon, so they run in the default suite; the override is also
put through the real `docker compose config` (skipped where there is no CLI) to prove the *merged*
configuration is what the YAML says it is, interpolation and all.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from openbot.config import DOCKER_SOCKET_PATH, host_path_map

REPO = Path(__file__).resolve().parents[2]
BASE = REPO / "compose.yaml"
OVERRIDE = REPO / "compose.shell-optin.yaml"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _service(doc: dict, name: str = "backend") -> dict:
    return (doc.get("services") or {})[name]


def _volume_pairs(service: dict) -> list[str]:
    """The service's `volumes:` in the short string form, whichever short or long syntax the file uses."""
    pairs = []
    for entry in service.get("volumes") or []:
        if isinstance(entry, str):
            pairs.append(entry)
        elif isinstance(entry, dict):
            pairs.append(f"{entry.get('source')}:{entry.get('target')}")
    return pairs


# --- the base file must not reach a socket ------------------------------------------------------------

def test_the_base_compose_file_reaches_no_docker_socket():
    service = _service(_load(BASE))
    assert not [v for v in _volume_pairs(service) if "docker.sock" in v], \
        "compose.yaml mounts the host Docker socket, which makes it the default rather than an opt-in"
    assert not [v for v in _volume_pairs(service) if "DOCKER_HOST" in v]


def test_the_base_compose_file_does_not_switch_the_sandbox_on():
    # The socket is the dangerous half; this is the other. A base file that enabled the mode while
    # leaving the socket out would fail closed on every command, and one that enabled both would make
    # "this backend can own your host" the default.
    env = _service(_load(BASE)).get("environment") or {}
    assert "OPENBOT_SHELL_DOCKER" not in env
    assert "OPENBOT_SHELL_DOCKER_HOST_PATHS" not in env
    assert not [v for v in _volume_pairs(_service(_load(BASE))) if "DOCKER_" in v.upper()]


def test_the_base_compose_file_names_no_override():
    # `docker compose up` reads `compose.yaml` (plus a `compose.override.yaml`, not this file), so the
    # socket is reached only by naming the override with `-f`. Pinning that the base does not pull it in
    # through `include:` keeps the opt-in explicit even if someone later finds that tempting.
    text = BASE.read_text(encoding="utf-8")
    assert "compose.shell-optin.yaml" not in text
    assert "include" not in _load(BASE)


# --- the override must actually give the mode what it needs -------------------------------------------

def test_the_override_mounts_the_socket_the_config_looks_for():
    service = _service(_load(OVERRIDE))
    assert f"{DOCKER_SOCKET_PATH}:{DOCKER_SOCKET_PATH}" in _volume_pairs(service), \
        "the opt-in override no longer mounts the host Docker socket at the path the sandbox uses"


def test_the_override_switches_the_mode_on_and_says_how_paths_map():
    env = _service(_load(OVERRIDE)).get("environment") or {}
    assert str(env.get("OPENBOT_SHELL_DOCKER")) == "1"
    # The mapping is the half that is easy to lose: with the socket mounted but no mapping, the daemon
    # would resolve the workspace bind mount against the *host's* filesystem, i.e. mount a path the
    # operator never exposed. The value is an interpolation, so this pins the *shape* the config's own
    # parser accepts, and the substitution is checked against the base file below.
    assert "/workspace=" in str(env.get("OPENBOT_SHELL_DOCKER_HOST_PATHS"))


def test_the_overrides_mapping_points_at_the_directory_the_base_file_mounts():
    # The two files have to agree: the map translates what this backend *sees* (`WORKSPACE_ROOT`, the
    # target of the base bind mount) into where that directory lives on the host. Change one and the
    # other must move with it, or every command mounts the wrong directory.
    workspace_root = str((_service(_load(BASE)).get("environment") or {})["WORKSPACE_ROOT"])
    raw = str((_service(_load(OVERRIDE)).get("environment") or {})["OPENBOT_SHELL_DOCKER_HOST_PATHS"])
    left, _, right = raw.partition("=")
    assert left.strip() == workspace_root, \
        "the override maps a path the backend does not use as its workspace root"
    assert "${OPENBOT_HOST_WORKSPACE" in right, \
        "the override must make the host side explicit, not guess it"


def test_the_overrides_environment_parses_with_the_configs_own_parser(tmp_path):
    # Not a hand-written literal: the string the override ships is fed through `host_path_map`, the
    # same function `Settings.shell_docker_config` uses, so an override whose syntax the code cannot
    # read fails here rather than at the first command. Only the compose-level interpolation is
    # resolved first (with a path in place of `${OPENBOT_HOST_WORKSPACE...}`), because that part is
    # compose's job, not this parser's.
    raw = str((_service(_load(OVERRIDE)).get("environment") or {})["OPENBOT_SHELL_DOCKER_HOST_PATHS"])
    host_workspace = str(tmp_path / "workspace")
    resolved, count = re.subn(r"\$\{OPENBOT_HOST_WORKSPACE[^}]*\}", host_workspace, raw)
    assert count == 1, "the override's mapping no longer interpolates OPENBOT_HOST_WORKSPACE"
    assert host_path_map([resolved]) == (("/workspace", host_workspace),)


# --- and the real `docker compose config` agrees ------------------------------------------------------

def _compose(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", *args], capture_output=True, text=True,
                          cwd=REPO, env=env, check=False)


needs_compose = pytest.mark.skipif(shutil.which("docker") is None,
                                   reason="the docker CLI is not installed")


@needs_compose
def test_compose_config_of_the_base_file_has_no_socket():
    proc = _compose("-f", "compose.yaml", "config", env={**os.environ, "OPENBOT_API_KEY": "k"})
    assert proc.returncode == 0, proc.stderr
    assert DOCKER_SOCKET_PATH not in proc.stdout
    assert "DOCKER_HOST" not in proc.stdout


@needs_compose
def test_compose_config_of_the_merged_files_has_the_socket_and_the_mapping():
    proc = _compose("-f", "compose.yaml", "-f", "compose.shell-optin.yaml", "config",
                    env={**os.environ, "OPENBOT_API_KEY": "k",
                         "OPENBOT_HOST_WORKSPACE": "/srv/openbot/workspace"})
    assert proc.returncode == 0, proc.stderr
    merged = yaml.safe_load(proc.stdout)
    service = _service(merged)
    assert DOCKER_SOCKET_PATH in "\n".join(_volume_pairs(service))
    assert service["environment"]["OPENBOT_SHELL_DOCKER_HOST_PATHS"] == "/workspace=/srv/openbot/workspace"
    # The host side really is a directory on the host, and the interpolation is required, not optional:
    # a missing OPENBOT_HOST_WORKSPACE must stop compose rather than mount an empty guess.
    missing = _compose("-f", "compose.yaml", "-f", "compose.shell-optin.yaml", "config",
                       env={k: v for k, v in os.environ.items() if k != "OPENBOT_HOST_WORKSPACE"}
                       | {"OPENBOT_API_KEY": "k"})
    assert missing.returncode != 0
    assert "OPENBOT_HOST_WORKSPACE" in missing.stderr
