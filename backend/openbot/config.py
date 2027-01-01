import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

# PUBLIC_URL's local default; a value equal to it is treated as unset (see the validators below).
LOCAL_PUBLIC_URL = "http://127.0.0.1:8000"
# The image a thread's shell container runs in. The full Python image (not -slim) has bash, setsid,
# git, curl and patch, which is what bots run commands against; see the README section.
DEFAULT_SHELL_DOCKER_IMAGE = "python:3.14-bookworm"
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
                                                   if raw.strip()) or DEFAULT_SHELL_ALLOW_HOSTS)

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
