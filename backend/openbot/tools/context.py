from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class RunContext:
    actor_id: str
    actor_handle: str
    actor_name: str
    thread_id: str
    run_id: str
    workspace_root: Path
    services: Any
    working_directory: str | None = None
    hop: int = 0
    tool_output_cap: int = 8000
    shell_output_cap: int = 4000
    shell_user: str | None = None
    # One container per thread, shared by every run of the thread (design section 1). None — the
    # default, and what every test that builds a RunContext inline gets — means run_shell runs on the
    # host (or as shell_user), exactly as before.
    # Set only when OPENBOT_SHELL_DOCKER is on (see shell_container.py); None means run on the host.
    # Typed loosely on purpose: the concrete manager lives in a module that imports this one, so a
    # real annotation here would be a cycle. `run_shell` checks for None, that is all it needs.
    shell_containers: Any = None
