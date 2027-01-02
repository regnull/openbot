import hashlib
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

# PUBLIC_URL's local default; a value equal to it is treated as unset (see the validators below).
LOCAL_PUBLIC_URL = "http://127.0.0.1:8000"
# The image a thread's shell container runs in (#452). Built from `docker/shell-sandbox.Dockerfile`
# and published multi-arch (linux/amd64, linux/arm64) as this tag, which is what makes the default
# work on both architectures without a per-architecture setting. It carries exactly the tools a
# seeded bot's commands call — bash, setsid, git, gh, curl, Python, patch, ripgrep — and measured
# 284 MB on arm64, against about 1.9 GB for the backend image from #230 (see the README's
# shell-sandbox section for the measurement and the list).
DEFAULT_SHELL_DOCKER_IMAGE = "ghcr.io/regnull/openbot-shell:latest"
# Hosts the shell container's egress proxy may reach (#450), when the network mode is "egress". What a
# checkout needs: GitHub (clone, push, gh, releases), PyPI, and the Debian and npm mirrors a container
# installs from. A name matches a host exactly or as a parent domain, so `github.com` allows
# `api.github.com`. Anything not listed is refused, and so is any host that resolves to a non-public
# address — the proxy will not reach the host, the LAN, the router or OpenBot's own API.
DEFAULT_SHELL_ALLOW_HOSTS = (
    "github.com", "api.github.com", "codeload.github.com", "objects.githubusercontent.com",
    "raw.githubusercontent.com", "pypi.org", "files.pythonhosted.org", "registry.npmjs.org",
    "deb.debian.org", "security.debian.org",
)
# Resource limits for a thread's shell container (#451). These are the *defaults* the sandbox ships
# with, and the promise they carry is that the limits are on from the start yet wide enough for the
# ordinary work a bot does in a thread: a `git clone`, a dependency install, this repository's own
# test suite (2 cpus / 2 GiB heap / 512 processes — measured, see the README's shell-sandbox
# section). A limit is never off: an unbounded container is what #451 exists to remove, so these are
# the floor for an unconfigured install, not a fallback the operator has to opt into.
DEFAULT_SHELL_IDLE_TIMEOUT = 900.0     # seconds a thread's container may sit unused before it is reaped
DEFAULT_SHELL_CPUS = 2.0               # CPUs the container's commands may use between them
DEFAULT_SHELL_MEMORY = "2g"            # memory ceiling, in Docker's format (2g, 1536m, ...)
DEFAULT_SHELL_PIDS_LIMIT = 512         # processes and threads in the container, `sleep infinity` included
# Who a commit made inside the sandbox is attributed to (#452, criterion 6). Git refuses to commit
# without an author, and the sandbox deliberately has none of the operator's git config, so this is
# what an `OpenBot`-made commit carries unless the operator names themselves. Not a secret, and not
# read from the host's `~/.gitconfig`: deriving it from there would put the operator's name and
# e-mail (and only those) into every bot command's environment.
DEFAULT_SHELL_GIT_IDENTITY = "OpenBot Shell <openbot-shell@users.noreply.github.com>"


@dataclass(frozen=True)
class ShellDockerConfig:
    """Everything `tools/builtin/shell_container.py` needs, resolved from Settings. Only built when
    the mode is on (`Settings.shell_docker_config` returns None otherwise)."""

    image: str
    uid: str                      # the uid commands run as inside the container
    gid: str
    hidden_files: tuple[str, ...]  # files to mask, as configured (absolute or relative names)
    # The directory a relative hidden name is documented to be relative to (WORKSPACE_ROOT). The
    # container mounts the *thread's* directory instead, which may be any absolute or `~/` path, so a
    # relative name is masked under either base — see `container_masks`.
    workspace_root: str | None = None
    # Where this server keeps its state (the database, secret.key), resolved — not assumed to be
    # `<workspace>/.openbot`, because the mount is the thread's directory and `OPENBOT_ROOT_DIRECTORY`
    # may put the state anywhere. None when there is no local state to locate.
    state_dir: str | None = None
    # The encryption key files this server itself reads its key from (`secret_key_file`, and the older
    # `mcp_token_key_file`), resolved to absolute paths. They default to `./secret.key` and
    # `./mcp_token.key` — i.e. *beside* the state directory, not inside it — so the state-directory
    # mask does not cover them, and the relative names in `hidden_files` only reach the workspace the
    # command sees. Masking the resolved path wherever it lands inside the mount is what keeps the
    # server's own key out of a container. Absent paths are still listed; `container_masks` masks only
    # the ones that exist (masking an absent path makes Docker create it on the host). Because the
    # server writes the key lazily, a file that appears after the container was made is covered by
    # re-planning on every command and remaking the container — see
    # `ShellContainerManager._ensure`.
    secret_files: tuple[str, ...] = ()

    # Network policy (#450), one of "none" or "egress". "none" gives the container `--network none`:
    # no route out at all. "egress" attaches it to the *internal* Docker network `egress_network`, so
    # the kernel gives it no route to the host, the LAN, the router or OpenBot's own API, and its only
    # way out is the allowlisting proxy this module runs on that network — which may reach
    # `allow_hosts` and nothing else. The mode is part of the plan a container records, so a container
    # made in one mode is never reused in the other.
    network: str = "none"
    egress_network: str = "openbot-egress"
    allow_hosts: tuple[str, ...] = ()

    # Resource limits (#451), applied at `docker run` as `--cpus`/`--memory`/`--pids-limit`. They are
    # part of the plan a container records, so changing one replaces the container rather than leaving
    # a command running under limits the operator has since moved. The defaults here are the shipped
    # ones (`DEFAULT_SHELL_*` above); a caller that builds this dataclass directly gets them too,
    # because a boundary whose absence only shows up in production is not a boundary.
    cpus: float = DEFAULT_SHELL_CPUS
    memory: str = DEFAULT_SHELL_MEMORY
    pids_limit: int = DEFAULT_SHELL_PIDS_LIMIT
    # How long a thread's container may sit unused before the sweeper removes it (criterion 2). Not
    # part of the plan digest: it decides *when* a container goes, never how one is built. 0 disables
    # the sweeper, which only a test asks for — the shipped default always reaps.
    idle_timeout: float = DEFAULT_SHELL_IDLE_TIMEOUT
    # This server's identity among the containers on a shared daemon (criterion 3). Two OpenBot
    # servers on one machine must not reap each other's containers, so the startup sweep is scoped to
    # the containers that carry *this* value and leaves every other one alone. Derived from where this
    # server keeps its state and its database, i.e. from what actually distinguishes it; empty means
    # "no identity recorded", and then nothing is swept (see `reclaim`).
    owner: str = ""

    # A GitHub credential for the sandbox (#452, criterion 4), or None for a sandbox with no GitHub
    # access of its own. The *value* is carried here for the backend to hand to a container and is
    # never part of the plan's digest: rotating a token must not replace a running container, and an
    # empty credential must not change what a container records. Described only as a boolean in the
    # signature's `_pool` — see `credential_pool_entry`.
    github_token: str = ""
    # Who a commit made in the sandbox is attributed to (#452, criterion 6), `Name <email>`. Not a
    # secret, so it is passed as a plain `-e` variable — but still *not* part of the plan's digest,
    # because it is a value a container reads rather than something that changes how one is built.
    git_identity: str = ""

    # How this server's paths map onto the Docker host's, longest prefix first: `(path-here,
    # path-on-the-host)` pairs (#145, design note section 6). Only a backend *in a container* with the
    # host's Docker socket needs it, because the daemon resolves a bind mount's source on the host.
    # Empty means "no translation". It is part of the plan's digest (`_pool`), because it decides the
    # mount source `docker run` is given: changing the map must remake a container made under the old
    # one, or a command would run with the old mount while the operator believes the new one applies.
    host_paths: tuple[tuple[str, str], ...] = ()


def _default_uid() -> str:
    # os.getuid/os.getgid are POSIX only. On Windows there is no id to pass, so commands run as the
    # image's default user; the workspace mount is the only thing shared in either case.
    return str(os.getuid()) if hasattr(os, "getuid") else "0"


def _default_gid() -> str:
    return str(os.getgid()) if hasattr(os, "getgid") else "0"


def _network_mode(raw: str) -> str:
    """The shell container's network mode: "none" (the default) or "egress" (#450). Anything else is
    refused at startup rather than silently treated as "none": an operator who typed a mode this
    version cannot enforce should not get a container they believe is more open, or more closed, than
    it is. Off is also the safe reading of an empty value, matching the other switches."""
    mode = (raw or "").strip().lower()
    if mode in ("", "none", "off", "0", "false"):
        return "none"
    if mode == "egress":
        return "egress"
    raise ValueError(f"OPENBOT_SHELL_DOCKER_NETWORK must be 'none' or 'egress', not {raw!r}")


# Where Docker listens, and the files Docker leaves in a container's filesystem. Both only ever
# *tighten* the sandbox: they turn the mode off with a refusal when a containerised backend could
# reach this socket without knowing how its paths map onto the host (see
# `Settings._shell_docker_in_a_container_needs_a_host_path_map`).
DOCKER_SOCKET_PATH = "/var/run/docker.sock"
CONTAINER_MARKER_FILES = ("/.dockerenv", "/run/.containerenv")


def in_container() -> bool:
    """Whether this process runs inside a container, decided by the marker files Docker leaves in a
    container's filesystem rather than by an environment variable.

    The marker is what the runtime itself writes, so it cannot drift from how the server was started —
    an `OPENBOT_IN_CONTAINER=1` would be one more thing to keep in step, and the answer would be wrong
    exactly when it matters. Tests stub this, because the machine running them is not the container."""
    return any(os.path.exists(path) for path in CONTAINER_MARKER_FILES)


def docker_endpoint_reachable() -> bool:
    """Whether a Docker daemon is usable from here — the thing that makes the host path question
    (`Settings._shell_docker_in_a_container_needs_a_host_path_map`) live.

    `DOCKER_HOST` decides first when it is set: a `unix://`/`npipe://` endpoint is reachable when that
    socket exists, and a `tcp://`/`http://` one is a remote daemon, reachable by definition. Nothing
    else set means the default `/var/run/docker.sock`, which is what the socket-mounting override
    provides."""
    raw = (os.environ.get("DOCKER_HOST") or "").strip()
    for prefix in ("unix://", "npipe://"):
        if raw.startswith(prefix):
            return os.path.exists(raw[len(prefix):])
    if raw.startswith(("tcp://", "http://", "https://")):
        return True
    return os.path.exists(DOCKER_SOCKET_PATH)


def host_path_map(raw: list[str]) -> tuple[tuple[str, str], ...]:
    """Parse `OPENBOT_SHELL_DOCKER_HOST_PATHS`: `seen=on-the-host` path pairs, comma-separated.

    Each pair says "what this server sees as *seen* is *on-the-host*" — the translation from the paths
    this process names to the paths `dockerd` resolves a bind mount against. This is what a backend
    **in a container** needs before it can be given the host socket (design note section 6): the daemon
    resolves `-v <source>` on the *host*, so without it the daemon would mount the host's own
    `/workspace` rather than the workspace OpenBot serves. Empty means "no translation", i.e. this
    server is the Docker host itself, or shares the host's paths.

    Both sides must be absolute. Docker resolves a relative mount source against *its own* working
    directory, so a relative mapping would translate into something this file cannot predict — refused
    at startup (a plain `ValueError` here, raised through the pydantic validator) rather than turning
    into a mount nobody can explain."""
    pairs: list[tuple[str, str]] = []
    for entry in raw:
        seen, sep, on_host = entry.partition("=")
        seen, on_host = seen.strip(), on_host.strip()
        if not sep or not seen or not on_host:
            raise ValueError(
                "OPENBOT_SHELL_DOCKER_HOST_PATHS entries must be `path-this-server-sees="
                f"same-path-on-the-docker-host` pairs, not {entry!r}")
        if not (os.path.isabs(seen) and os.path.isabs(on_host)):
            raise ValueError(
                f"OPENBOT_SHELL_DOCKER_HOST_PATHS entry {entry!r} must give absolute paths on both "
                "sides: Docker resolves a relative mount source against its own working directory")
        pair = (str(Path(seen)), str(Path(on_host)))
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


# Shared regex for validating Telegram Bot API tokens (format: <bot_id>:<token>).
TELEGRAM_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{30,}$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", "../.env"), env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./.openbot/openbot.db"
    root_directory: Path | None = Field(default=None, validation_alias="OPENBOT_ROOT_DIRECTORY")
    openbot_api_key: str | None = None

    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    openrouter_api_key: str | None = None
    xai_api_key: str | None = None
    # Local Ollama server, e.g. http://localhost:11434. No API key; setting this enables the provider.
    ollama_base_url: str | None = None
    ollama_model: str = "llama3.1"

    bot_model: str | None = None
    openrouter_model: str | None = None
    small_model: str | None = None
    # Prefer these OpenRouter upstreams (CSV, e.g. `z-ai,fireworks`), falling back to others only when they cannot
    # serve a request. Each upstream has its own prompt cache; staying on one keeps it warm.
    openrouter_provider_order: Annotated[list[str], NoDecode] = []

    embedding_model: str = "openai:text-embedding-3-small"
    embedding_dims: int = 1536

    langsmith_tracing: bool = False
    langsmith_project: str = "openbot"

    workspace_root: Path = Path("./workspace")
    tools_dir: Path = Path("./tools")
    # MCP servers (docs/superpowers/specs/2026-09-17-mcp-design.md): Claude Code's mcpServers file; PUBLIC_URL builds
    # the OAuth redirect URI; credentials are Fernet-encrypted with MCP_TOKEN_KEY, or a key generated once into the file.
    mcp_config: Path = Path("./mcp.json")
    # PUBLIC_URL is the canonical server origin for browser redirects. OPENBOT_URL is accepted as
    # the deployment-facing alias used by Electron/hosted environments; PUBLIC_URL wins when both exist.
    # The shipped local default (also in .env.example) is not a deliberate choice: when the CLI reports
    # a different listen port (OPENBOT_LISTEN_PORT), the local URL follows it.
    public_url: str = Field(
        default=LOCAL_PUBLIC_URL,
        validation_alias=AliasChoices("PUBLIC_URL", "OPENBOT_URL"),
    )
    listen_port: int | None = Field(default=None, validation_alias="OPENBOT_LISTEN_PORT")
    # The one key protecting every secret stored in the database (provider keys, MCP headers/env, OAuth
    # tokens): SECRET_KEY, or generated once into SECRET_KEY_FILE. MCP_TOKEN_KEY* are the older names.
    secret_key: str | None = None
    secret_key_file: Path = Path("./secret.key")
    mcp_token_key: str | None = None
    mcp_token_key_file: Path = Path("./mcp_token.key")

    # Bots whose provider is a coding agent CLI (runtime/cli_agents). The CLI is looked up on PATH and in
    # its usual install locations unless its *_PATH names the executable; a run is stopped after the
    # timeout (a bot can set its own in model_settings.timeout_seconds).
    claude_code_path: str | None = None
    hermes_path: str | None = None
    opencode_path: str | None = None
    cli_agent_timeout: int = 1800

    max_concurrent_runs: int = 4
    max_bot_hops: int = 20
    # Token-efficiency controls. See README "Configuration".
    prompt_caching: bool = True          # add Anthropic cache breakpoints to every model call
    include_llm_call_details: bool = Field(default=True, validation_alias="OPENBOT_INCLUDE_LLM_CALL_DETAILS")  # expose per-call token details in activity events; launchers opt out explicitly
    direct_anthropic: bool = True        # send OpenRouter `anthropic/...` models to Anthropic directly when a key exists
    defer_mcp_tools: bool = True         # send MCP tool definitions only after a bot loads them (runtime/tool_loading.py)
    tool_output_cap: int = 8000          # max chars of any single tool result the model sees (head + tail kept)
    shell_output_cap: int = 4000         # tighter cap for run_shell, so dumping a file through cat/git show loses to read_file ranges
    # Context triggers: None means "derive from the model's context window" (OpenCode's compaction
    # formula, see runtime/context_limits.py) for cataloged models, and fall back to the old fixed
    # defaults (40000/60000) when the window is unknown. An explicit value (env or the runtime
    # settings UI) pins the trigger for every model — user intent beats derivation.
    context_trigger_tokens: int | None = None   # clear tool results from older turns once a run's messages exceed this
    context_clear_at_least: int = 10000  # ...and reclaim at least this many tokens per clearing, so clearings are rare
    summary_trigger_tokens: int | None = None   # summarize older history into one message once a run's messages exceed this
    summary_keep_messages: int = 24      # ...keeping this many recent messages verbatim (two turns of ~10 tool calls)
    max_model_calls_per_run: int = 60    # model turns per run before the agent is stopped (bots can lower it)
    max_repeated_tool_failures: int = 3  # identical failed tool calls (same args, same error) before a run is stopped; 0 = off
    mcp_tool_timeout: float = 120.0      # seconds one MCP tool call may take before it returns an error; 0 = no limit
    history_token_budget: int = 24000
    history_max_messages: int = 80
    memory_reflection_delay: float = 30.0
    seed_demo_bots: bool = True
    # Model-call retries for transient upstream provider failures (see runtime/retry.py).
    model_retry_max_attempts: int = 3    # 0 or 1 turns retries off
    model_retry_base_delay: float = 2.0  # seconds before the first retry
    model_retry_backoff_cap: float = 60.0  # ceiling on any single retry delay
    # Seconds a single model call may take (connect, and between streamed chunks) before it fails as a
    # transient error the retries above handle; 0 means no limit. The SDK defaults were a 600s read
    # timeout with two silent retries, which once held a bot's worker for over half an hour.
    model_call_timeout: float = 120.0

    # NoDecode: these are plain CSV strings in .env (e.g. `CORS_ORIGINS=http://a,http://b`), not
    # JSON, so pydantic-settings must not try to json.loads() the raw env value before our
    # `_split_csv` validator runs.
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:5173"]
    frontend_dist: Path | None = Path("frontend/dist")
    log_level: str = "INFO"
    # None until resolved: <database directory>/logs/openbot.log for a SQLite file database (so each
    # instance, with its own database, keeps its own log), else logs/openbot.log. See _default_log_file.
    log_file: Path | None = None
    # Days of per-thread/per-bot activity history kept in the database (see runtime/activity.py); 0 keeps everything.
    activity_log_retention_days: int = 14
    webhook_retry_delays: Annotated[list[float], NoDecode] = [5.0, 30.0, 120.0]

    # Telegram channel
    telegram_bot_token: str | None = None
    telegram_webhook_url: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_transport: str = "long_polling"  # "long_polling" or "webhook"

    # Discord channel (gateway websocket; see channels/discord.py)
    discord_bot_token: str | None = None

    # Slack channel (Socket Mode by default; see channels/slack.py). The bot token (xoxb-) posts and
    # reads DMs; the app-level token (xapp-, connections:write scope) opens Socket Mode.
    slack_bot_token: str | None = None
    slack_app_token: str | None = None
    slack_signing_secret: str | None = None  # only for the webhook/Events API transport
    slack_transport: str = "socket_mode"     # "socket_mode" or "webhook"

    # Run run_shell commands as this user (name or uid), with a minimal environment instead of the
    # server's. Meant for the Docker setup (compose.yaml), where the backend runs as root and its
    # keys, database and secret.key stay out of the shell's reach. Env only on purpose, so a bot
    # can't switch it off through the settings API.
    shell_user: str | None = None

    # Run run_shell commands in a Docker container per thread instead of on the host (#449; design
    # note docs/superpowers/specs/2026-12-31-shell-container-design.md). Off unless this is set, and
    # env only for the same reason as shell_user: it is a security boundary, so the settings API
    # must not be able to turn it off. The image, the uid commands run as and the files to mask are
    # the companion variables below.
    shell_docker: bool = Field(default=False, validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER"))
    shell_docker_image: str = Field(default=DEFAULT_SHELL_DOCKER_IMAGE,
                                    validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_IMAGE"))
    shell_docker_uid: str | None = Field(default=None,
                                          validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_UID"))
    shell_docker_gid: str | None = Field(default=None,
                                         validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_GID"))
    # Files inside the workspace to make unreadable from the container, in addition to the
    # automatically masked state directory. Absolute paths, or paths relative to WORKSPACE_ROOT.
    # The defaults cover the files this repository keeps next to the workspace when WORKSPACE_ROOT
    # is the checkout itself.
    shell_docker_hidden_files: Annotated[list[str], NoDecode] = Field(
        default=["secret.key", "mcp_token.key", ".env"],
        validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_HIDDEN_FILES"))
    # How this server's paths map onto the Docker host's, as `path-here=path-on-the-host` pairs
    # (comma-separated). Only a backend **in a container** that has been given the host's Docker socket
    # needs it: the daemon resolves a bind mount's source on the *host*, so without a mapping it would
    # mount the host's own `/workspace` — not the directory this server serves — and would be handed a
    # path the operator never meant to expose. With it, the workspace mount is translated before
    # `docker run` sees it. Empty means "no translation": this server is the Docker host, or shares its
    # paths. Env only, like the rest of this group, and it can only ever *tighten* the mode: a
    # containerised server that can reach a Docker socket with no mapping is refused at startup
    # (see the `_shell_docker_in_a_container_needs_a_host_path_map` validator), never silently mounted
    # wrong.
    shell_docker_host_paths: Annotated[list[str], NoDecode] = Field(
        default=[], validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_HOST_PATHS"))
    # What the sandboxed commands may reach (#450). Empty or "none" (the default) is `--network none`:
    # no route out. "egress" attaches the container to an *internal* Docker network the operator
    # creates, so the kernel gives it no route to the host, the LAN, the router or OpenBot's own API,
    # and runs an allowlisting proxy on that network. The proxy is the only way *off* the network, but
    # not its only other member: every egress-mode thread's container is on it too, so threads can
    # reach each other's container address directly (a per-thread network is a named follow-up). Env
    # only, like the rest of this group: it is a security boundary, so the settings API must not be
    # able to widen it.
    shell_docker_network: str = Field(default="none",
                                      validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_NETWORK"))
    shell_docker_egress_network: str = Field(
        default="openbot-egress",
        validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_EGRESS_NETWORK"))
    # The hosts the egress proxy may reach, comma-separated. Empty means the development defaults
    # (GitHub, PyPI, the Debian and npm mirrors).
    shell_docker_allow_hosts: Annotated[list[str], NoDecode] = Field(
        default=[], validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_ALLOW_HOSTS"))
    # Resource limits for the containers (#451), applied as `docker run --cpus/--memory/--pids-limit`.
    # The defaults are the shipped ones and are wide enough for this repository's own test suite; see
    # the README's shell-sandbox section for the measurement. Env only, like the rest of this group:
    # these cap what a bot can spend, so the settings API must not be able to widen them — a bot that
    # could raise its own pids limit could exhaust the host, which is the thing being prevented.
    shell_docker_cpus: float = Field(default=DEFAULT_SHELL_CPUS,
                                     validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_CPUS"))
    shell_docker_memory: str = Field(default=DEFAULT_SHELL_MEMORY,
                                     validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_MEMORY"))
    shell_docker_pids_limit: int = Field(default=DEFAULT_SHELL_PIDS_LIMIT,
                                         validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_PIDS_LIMIT"))
    # How long a thread's container may sit idle before the sweeper removes it (criterion 2). 0 turns
    # the sweeper off, which is a diagnostic, not a supported steady state: containers then live until
    # the thread is deleted or the server restarts.
    shell_docker_idle_timeout: float = Field(
        default=DEFAULT_SHELL_IDLE_TIMEOUT,
        validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_IDLE_TIMEOUT"))
    # A GitHub credential for the sandbox to use, limited to the repositories that credential is
    # itself limited to (#452, criterion 4): a fine-grained token, or a `gh auth token` from an
    # account whose access is already scoped. Passed *into* the container, never mounted from the
    # host, and never the host's `~/.ssh`, `~/.gitconfig` or `~/.config/gh` — those are refused by
    # the mount rules above and are not read here. SecretStr so an accidental repr/log shows
    # `**********` rather than the token; the sandbox path deliberately never logs or records the
    # value (see `shell_container.py`'s credential note). Env only, like the rest of this group:
    # a bot that could set its own credential through the settings API could hand itself the
    # operator's access.
    shell_docker_github_token: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_GITHUB_TOKEN"))
    # Who a commit made in the sandbox is attributed to (#452, criterion 6), as `Name <email>`. Git
    # will not commit without an author and the sandbox has none of the operator's config, so a
    # default is shipped rather than a failure — set this to your own name and e-mail so a PR a bot
    # opens carries you. Not a secret, but delivered through the same stdin file as the credential
    # (see `shell_container.py`): the container's `-e` set is pinned exactly, so the identity travels
    # as `GIT_AUTHOR_*`/`GIT_COMMITTER_*` in that file rather than as another `docker run -e`.
    shell_docker_git_identity: str = Field(
        default=DEFAULT_SHELL_GIT_IDENTITY,
        validation_alias=AliasChoices("OPENBOT_SHELL_DOCKER_GIT_IDENTITY"))

    @property
    def shell_docker_config(self) -> ShellDockerConfig | None:
        """The resolved container settings, or None when the mode is off (the caller then leaves
        run_shell on the host, or, with shell_user, on setpriv)."""
        if not self.shell_docker:
            return None
        return ShellDockerConfig(image=self.shell_docker_image,
                                 uid=self.shell_docker_uid or _default_uid(),
                                 gid=self.shell_docker_gid or _default_gid(),
                                 hidden_files=tuple(raw.strip() for raw in self.shell_docker_hidden_files
                                                    if raw.strip()),
                                 workspace_root=str(Path(self.workspace_root).expanduser().resolve()),
                                 state_dir=self._resolved_state_dir(),
                                 secret_files=self._resolved_secret_files(),
                                 network=_network_mode(self.shell_docker_network),
                                 egress_network=self.shell_docker_egress_network.strip() or "openbot-egress",
                                 allow_hosts=tuple(raw.strip() for raw in self.shell_docker_allow_hosts
                                                   if raw.strip()) or DEFAULT_SHELL_ALLOW_HOSTS,
                                 cpus=self.shell_docker_cpus,
                                 memory=self.shell_docker_memory,
                                 pids_limit=self.shell_docker_pids_limit,
                                 idle_timeout=self.shell_docker_idle_timeout,
                                 owner=self.shell_docker_owner,
                                 github_token=(self.shell_docker_github_token.get_secret_value()
                                               if self.shell_docker_github_token is not None else ""),
                                 git_identity=self.shell_docker_git_identity.strip(),
                                 host_paths=host_path_map(self.shell_docker_host_paths))

    @property
    def shell_docker_owner(self) -> str:
        """This server's identity among the containers on a shared Docker daemon (criterion 3).

        Derived from what actually distinguishes one OpenBot server from another on the same machine:
        where it keeps its state and which database it uses. Two servers sharing both are — for this
        purpose — the same server, and sharing their containers is correct; two servers with different
        state directories or databases must not reap each other's containers, which is exactly what
        the label this value goes into is for. A digest, not a path, because a label is visible to
        anything that can talk to the daemon and a host path says more than it needs to.

        Empty only when this server has *nothing* to be identified by — no state directory and no
        database URL at all — and an empty owner is *not* a wildcard: `reclaim` then sweeps nothing
        rather than guessing, because a container it cannot attribute is one it must not remove. (In
        practice the default configuration is always identifiable: the default database is a file
        under the state directory, so either half of the material is present.)
        """
        material = f"{self._resolved_state_dir() or ''}|{self.database_url or ''}"
        if material == "|":
            return ""
        return hashlib.sha256(material.encode()).hexdigest()[:12]

    def _resolved_state_dir(self) -> str | None:
        """This server's state directory as an absolute path, for the shell container to mask. With a
        root directory that is `<root>/.openbot`; otherwise it is wherever a file database puts its
        files (the default `./.openbot/openbot.db`). None when there is no local state to point at
        (an external database and no root directory) — the container then masks only the
        conventional `<workspace>/.openbot`."""
        state = self.state_dir
        if state is None and self.database_url.startswith("sqlite"):
            database = make_url(self.database_url).database
            if database and database != ":memory:":
                state = Path(database).parent
        if state is None:
            return None
        return str(Path(state).expanduser().resolve())

    def _resolved_secret_files(self) -> tuple[str, ...]:
        """The key files this server reads its own key from, as absolute paths. Both default to a
        relative `./…`, i.e. relative to the server's working directory — which is *also* where the
        default database's state directory lands, but the key file itself sits beside that directory,
        not inside it. Resolved here so the container can mask it wherever the mount happens to be."""
        candidates = (self.secret_key_file, self.mcp_token_key_file)
        resolved: list[str] = []
        for raw in candidates:
            if not str(raw or ""):
                continue
            path = Path(raw).expanduser()
            try:
                path = path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if str(path) not in resolved:
                resolved.append(str(path))
        return tuple(resolved)

    @field_validator("shell_docker", mode="before")
    @classmethod
    def _empty_shell_docker_means_off(cls, v):
        if v == "":
            return False
        if isinstance(v, str) and v.strip().lower() in ("0", "false", "no", "off"):
            return False
        return v

    @field_validator("shell_docker_image", mode="before")
    @classmethod
    def _empty_shell_docker_image_means_default(cls, v):
        return cls.model_fields["shell_docker_image"].default if v == "" else v

    @field_validator("shell_docker_uid", "shell_docker_gid", mode="before")
    @classmethod
    def _empty_shell_docker_id_means_default(cls, v):
        return None if v == "" else v

    @field_validator("shell_docker_network", mode="before")
    @classmethod
    def _validate_shell_docker_network(cls, v):
        """Refuse an unenforceable mode at startup, not under a running command (#450)."""
        return _network_mode(v if isinstance(v, str) else "")

    @field_validator("shell_docker_hidden_files", "shell_docker_allow_hosts", mode="before")
    @classmethod
    def _split_shell_docker_hidden_files(cls, v):
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    @field_validator("shell_docker_host_paths", mode="before")
    @classmethod
    def _split_shell_docker_host_paths(cls, v):
        """`OPENBOT_SHELL_DOCKER_HOST_PATHS` arrives as a CSV string in `.env`, like the other list
        settings in this group. The pairs are parsed (and their absoluteness enforced) in
        `host_path_map`, so the same rules apply whether the value came from the environment or a test
        built the tuple by hand."""
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    @model_validator(mode="after")
    def _shell_docker_in_a_container_needs_a_host_path_map(self):
        """Refuse to start when this server runs in a container, can reach a Docker socket, and has no
        host-path mapping (design note section 6).

        The socket is what this check is about — exactly what the `compose.shell-optin.yaml` override
        adds — and Docker resolves a bind mount's source on the *host*: with the socket mounted the
        daemon would run the mount against its own `/workspace`, i.e. whatever the *host's* `/workspace`
        happens to hold, while every agent believes the workspace is the one OpenBot serves. Every
        subsequent `run_shell` would then read a path the operator never exposed, and the state files
        this server masks would be masked at container paths that need not exist on the host at all.

        Failing closed here — rather than at the first command — is what keeps the promise the rest of
        the mode makes: a misconfiguration refuses, it never quietly runs somewhere else. The fix is
        either to run the backend on the host (the recommended setup), or to say how the paths map
        (`OPENBOT_SHELL_DOCKER_HOST_PATHS`, given by the override)."""
        if not self.shell_docker:
            return self
        if host_path_map(self.shell_docker_host_paths):
            return self
        if in_container() and docker_endpoint_reachable():
            raise ValueError(
                "OPENBOT_SHELL_DOCKER is on, this server is running in a container and a Docker "
                "daemon is reachable from it, but OPENBOT_SHELL_DOCKER_HOST_PATHS is empty: the daemon "
                "resolves a bind mount's source on the *host*, so shell commands would run in the "
                "host's paths instead of this server's. Either run the backend on the host, or set "
                "OPENBOT_SHELL_DOCKER_HOST_PATHS to `path-this-server-sees=path-on-the-host` pairs "
                "(compose.shell-optin.yaml does this for you).")
        return self

    @field_validator("shell_docker_memory", mode="before")
    @classmethod
    def _empty_shell_docker_memory_means_default(cls, v):
        """An empty `OPENBOT_SHELL_DOCKER_MEMORY` — what an operator gets by uncommenting a line and
        leaving it blank — must mean the default, not an unparseable value or an unlimited one.
        Removing the ceiling is exactly the change #451 exists to prevent."""
        return cls.model_fields["shell_docker_memory"].default if v in ("", None) else v

    @field_validator("shell_docker_cpus", "shell_docker_pids_limit", "shell_docker_idle_timeout",
                     mode="before")
    @classmethod
    def _empty_shell_docker_limit_means_default(cls, v, info):
        """The same rule for the numeric limits. Only an empty value falls back to the default: an
        explicit `0` is meaningful for the idle timeout (sweeper off) and is refused for the other two
        below, so it must not be swallowed here."""
        if v in ("", None):
            return cls.model_fields[info.field_name].default
        return v

    @field_validator("shell_docker_cpus", "shell_docker_pids_limit")
    @classmethod
    def _a_resource_limit_must_be_positive(cls, v, info):
        """A limit of zero or less is not a limit: Docker reads `--cpus 0` as "no ceiling" and
        `--pids-limit 0` as "unlimited", so accepting them would silently hand the container the
        whole host — the opposite of what this group of settings is for. Refused at startup."""
        if v <= 0:
            raise ValueError(
                f"OPENBOT_SHELL_DOCKER_{info.field_name.removeprefix('shell_docker_').upper()} must be "
                f"greater than zero (it caps the shell sandbox containers); set a value, or leave it "
                f"empty for the default")
        return v

    @model_validator(mode="after")
    def _local_public_url_follows_listen_port(self):
        if self.listen_port and self.public_url.rstrip("/") == LOCAL_PUBLIC_URL:
            self.public_url = f"http://127.0.0.1:{self.listen_port}"
        return self

    @model_validator(mode="after")
    def _apply_root_directory_defaults(self):
        """Use a caller-supplied root for defaults without overriding explicit settings."""
        if self.root_directory is None:
            return self
        root = Path(self.root_directory)
        if "workspace_root" not in self.model_fields_set:
            self.workspace_root = root
        if "database_url" not in self.model_fields_set:
            self.database_url = f"sqlite+aiosqlite:///{root / '.openbot' / 'openbot.db'}"
        if "secret_key_file" not in self.model_fields_set:
            # With the database it protects, and inside the state directory tools may not touch.
            self.secret_key_file = root / ".openbot" / "secret.key"
        return self

    @property
    def state_dir(self) -> Path | None:
        """OpenBot's own state directory: skills shipped with the app live in `<root>/.openbot/skills`,
        where workspace tools refuse to go but skill loading deliberately reads."""
        if self.root_directory is None:
            return None
        return Path(self.root_directory) / ".openbot"

    @model_validator(mode="after")
    def _default_log_file(self):
        """Without an explicit LOG_FILE, log beside the database (after the root-directory defaults, which
        may have moved it): two instances with different databases then never share, or rotate, one file."""
        if self.log_file is None:
            database = make_url(self.database_url).database if self.database_url.startswith("sqlite") else None
            if database and database != ":memory:":
                self.log_file = Path(database).parent / "logs" / "openbot.log"
            else:
                self.log_file = Path("logs/openbot.log")
        return self


    @model_validator(mode="before")
    @classmethod
    def _prefer_deployment_url_over_local_default(cls, values):
        """Do not let a copied local .env mask the URL of a hosted/Electron deployment."""
        if isinstance(values, dict):
            public = values.get("PUBLIC_URL", values.get("public_url"))
            deployment = values.get("OPENBOT_URL")
            if deployment and (public is None or public == LOCAL_PUBLIC_URL):
                values = dict(values)
                values["PUBLIC_URL"] = deployment
        return values

    @field_validator("cors_origins", "webhook_retry_delays", "openrouter_provider_order", mode="before")
    @classmethod
    def _split_csv(cls, v):
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    @field_validator("bot_model", "openrouter_model", "ollama_base_url", mode="before")
    @classmethod
    def _empty_model_env_means_default(cls, v):
        if v == "":
            return None
        return v

    @field_validator("ollama_model", mode="before")
    @classmethod
    def _empty_ollama_model_means_default(cls, v):
        if v == "":
            return cls.model_fields["ollama_model"].default
        return v

    @field_validator("log_level", mode="before")
    @classmethod
    def _empty_log_level_means_default(cls, v):
        if v == "":
            return cls.model_fields["log_level"].default
        return v

    @field_validator("log_file", mode="before")
    @classmethod
    def _empty_log_file_means_default(cls, v):
        if v == "":
            return None
        return v

    @field_validator("frontend_dist", mode="before")
    @classmethod
    def _empty_frontend_dist_means_default(cls, v):
        # An empty FRONTEND_DIST=  in .env must mean "use the default", not Path("") == Path(".")
        # (the repo root, which always exists and would otherwise get mounted as static files).
        if v == "":
            return cls.model_fields["frontend_dist"].default
        return v

    @field_validator("telegram_bot_token", mode="before")
    @classmethod
    def _validate_telegram_bot_token(cls, v):
        if v == "":
            return None
        if v is not None and not TELEGRAM_TOKEN_RE.match(str(v)):
            raise ValueError(
                "Invalid Telegram bot token format. Expected '{bot_id}:{token}' (e.g. 123456:ABC-DEF...)."
            )
        return v

    @field_validator("discord_bot_token", "slack_bot_token", "slack_app_token", "slack_signing_secret", mode="before")
    @classmethod
    def _empty_channel_token_means_unset(cls, v):
        return None if v == "" else v

    @field_validator("slack_transport", mode="before")
    @classmethod
    def _validate_slack_transport(cls, v):
        if isinstance(v, str):
            v = v.strip().lower()
        if v not in ("socket_mode", "webhook"):
            raise ValueError("SLACK_TRANSPORT must be 'socket_mode' or 'webhook'.")
        return v

    @field_validator("shell_user", mode="before")
    @classmethod
    def _empty_shell_user_means_unset(cls, v):
        return None if v == "" else v

    @model_validator(mode="after")
    def _shell_user_needs_api_key(self):
        # The shell user shares the backend's localhost, so without an API key it could call the
        # settings API and undo what the separate user is for.
        if self.shell_user and not self.openbot_api_key:
            raise ValueError("SHELL_USER needs OPENBOT_API_KEY: without it shell commands can call the API on localhost.")
        return self

    @field_validator("telegram_transport", mode="before")
    @classmethod
    def _validate_telegram_transport(cls, v):
        if isinstance(v, str):
            v = v.strip().lower()
        if v not in ("long_polling", "webhook"):
            raise ValueError("TELEGRAM_TRANSPORT must be 'long_polling' or 'webhook'.")
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
