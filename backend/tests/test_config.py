"""Regression tests for the FRONTEND_DIST default-fallback and CSV env-var parsing fixes.

Both bugs were invisible to the rest of the suite because conftest.py's `settings` fixture builds
`Settings` from Python literals directly (bypassing env-var parsing) and passes `_env_file=None`.
These tests instead go through the real env-var / .env parsing path pydantic-settings uses at
startup, which is exactly where both bugs surfaced.
"""
import os
from pathlib import Path

from openbot.cli import _apply_detail_setting, _apply_listen_port, _parse_args, _uvicorn_options
from openbot.config import Settings
from openbot.runtime.secrets import resolve_secret_key


def test_cli_defaults_to_environment_behavior(monkeypatch):
    monkeypatch.delenv("OPENBOT_INCLUDE_LLM_CALL_DETAILS", raising=False)
    args, uvicorn_args = _parse_args(["--port", "8000"])
    _apply_detail_setting(args)
    assert uvicorn_args == ["--port", "8000"]
    assert "OPENBOT_INCLUDE_LLM_CALL_DETAILS" not in os.environ


def test_cli_detail_flags_override_environment(monkeypatch):
    monkeypatch.setenv("OPENBOT_INCLUDE_LLM_CALL_DETAILS", "false")
    args, _ = _parse_args(["--include-llm-call-details"])
    _apply_detail_setting(args)
    assert os.environ["OPENBOT_INCLUDE_LLM_CALL_DETAILS"] == "true"
    args, _ = _parse_args(["--exclude-llm-call-details"])
    _apply_detail_setting(args)
    assert os.environ["OPENBOT_INCLUDE_LLM_CALL_DETAILS"] == "false"


def test_llm_call_details_default_is_enabled_for_browser_and_make_run(monkeypatch):
    monkeypatch.delenv("OPENBOT_INCLUDE_LLM_CALL_DETAILS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.include_llm_call_details is True


def test_llm_call_details_env_override(monkeypatch):
    monkeypatch.setenv("OPENBOT_INCLUDE_LLM_CALL_DETAILS", "false")
    settings = Settings(_env_file=None)
    assert settings.include_llm_call_details is False


def test_empty_frontend_dist_env_uses_default_not_repo_root(monkeypatch):
    # Path("") normalizes to Path(".") -- the repo root, which always exists -- so without the
    # fallback validator this would make main.py mount the entire repo as static files.
    monkeypatch.setenv("FRONTEND_DIST", "")
    settings = Settings(_env_file=None)
    assert settings.frontend_dist == Path("frontend/dist")
    assert settings.frontend_dist != Path(".")


def test_unset_frontend_dist_also_uses_default(monkeypatch):
    monkeypatch.delenv("FRONTEND_DIST", raising=False)
    settings = Settings(_env_file=None)
    assert settings.frontend_dist == Path("frontend/dist")



def test_database_url_defaults_to_openbot_directory(monkeypatch):
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.database_url == "sqlite+aiosqlite:///./.openbot/openbot.db"


def test_database_url_override_is_preserved(monkeypatch):
    override = "sqlite+aiosqlite:////tmp/custom-openbot.db"
    monkeypatch.setenv("DATABASE_URL", override)
    settings = Settings(_env_file=None)
    assert settings.database_url == override


def test_root_directory_sets_default_workspace_and_database(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.workspace_root == tmp_path
    assert settings.database_url == f"sqlite+aiosqlite:///{tmp_path / '.openbot' / 'openbot.db'}"


def test_root_directory_preserves_explicit_workspace_and_database(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    database = tmp_path / "custom.db"
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    settings = Settings(_env_file=None)
    assert settings.workspace_root == workspace
    assert settings.database_url == f"sqlite+aiosqlite:///{database}"


def test_root_directory_preserves_explicit_workspace_equal_to_default(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ROOT", "./workspace")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.workspace_root == Path("workspace")
    assert settings.database_url == f"sqlite+aiosqlite:///{tmp_path / '.openbot' / 'openbot.db'}"


def test_root_directory_preserves_explicit_database_equal_to_default(monkeypatch, tmp_path):
    default_database = "sqlite+aiosqlite:///./.openbot/openbot.db"
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    monkeypatch.setenv("DATABASE_URL", default_database)
    settings = Settings(_env_file=None)
    assert settings.workspace_root == tmp_path
    assert settings.database_url == default_database


def test_without_root_directory_defaults_are_unchanged(monkeypatch):
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY", raising=False)
    monkeypatch.delenv("SECRET_KEY_FILE", raising=False)
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.workspace_root == Path("./workspace")
    assert settings.database_url == "sqlite+aiosqlite:///./.openbot/openbot.db"
    assert settings.secret_key_file == Path("./secret.key")


def test_root_directory_keeps_the_secret_key_with_its_database(monkeypatch, tmp_path):
    """The key belongs next to the database it protects, not in whatever directory the process
    happens to start in (for the packaged app, the install's resources, which updates replace)."""
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("SECRET_KEY_FILE", raising=False)
    assert Settings(_env_file=None).secret_key_file == tmp_path / ".openbot" / "secret.key"
    monkeypatch.setenv("SECRET_KEY_FILE", str(tmp_path / "elsewhere.key"))
    assert Settings(_env_file=None).secret_key_file == tmp_path / "elsewhere.key"



def test_public_url_accepts_hosted_openbot_url_alias(monkeypatch):
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.setenv("OPENBOT_URL", "https://openbot.example.test/workspace")
    settings = Settings(_env_file=None)
    assert settings.public_url == "https://openbot.example.test/workspace"


def test_public_url_takes_precedence_over_openbot_url_alias(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://canonical.example.test")
    monkeypatch.setenv("OPENBOT_URL", "https://fallback.example.test")
    settings = Settings(_env_file=None)
    assert settings.public_url == "https://canonical.example.test"


def test_cli_port_is_exported_as_the_listen_port(monkeypatch):
    monkeypatch.setenv("OPENBOT_LISTEN_PORT", "")  # recorded, so the value set below is undone
    _, uvicorn_args = _parse_args(["--port", "8001"])
    _apply_listen_port(_uvicorn_options(uvicorn_args))
    assert os.environ["OPENBOT_LISTEN_PORT"] == "8001"


def test_public_url_follows_listen_port_when_unset(monkeypatch):
    # `make app` runs its backend on 8001: an OAuth redirect to the default :8000 lands nowhere.
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("OPENBOT_URL", raising=False)
    monkeypatch.setenv("OPENBOT_LISTEN_PORT", "8001")
    assert Settings(_env_file=None).public_url == "http://127.0.0.1:8001"


def test_public_url_follows_listen_port_over_copied_local_default(monkeypatch, tmp_path):
    # .env.example ships PUBLIC_URL=http://127.0.0.1:8000, so a copied .env must not pin the port.
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("OPENBOT_URL", raising=False)
    monkeypatch.setenv("OPENBOT_LISTEN_PORT", "8001")
    env_file = tmp_path / ".env"
    env_file.write_text("PUBLIC_URL=http://127.0.0.1:8000\n")
    assert Settings(_env_file=env_file).public_url == "http://127.0.0.1:8001"


def test_explicit_public_url_ignores_listen_port(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://openbot.example.test")
    monkeypatch.setenv("OPENBOT_LISTEN_PORT", "8001")
    assert Settings(_env_file=None).public_url == "https://openbot.example.test"
    monkeypatch.delenv("PUBLIC_URL")
    monkeypatch.setenv("OPENBOT_URL", "https://deployed.example.test")
    assert Settings(_env_file=None).public_url == "https://deployed.example.test"



def test_sqlite_parent_is_created_for_default_and_override(tmp_path):
    from openbot.db.session import ensure_sqlite_parent

    default_path = tmp_path / ".openbot" / "openbot.db"
    override_path = tmp_path / "custom" / "openbot.db"
    ensure_sqlite_parent(f"sqlite+aiosqlite:///{default_path}")
    ensure_sqlite_parent(f"sqlite+aiosqlite:///{override_path}")
    assert default_path.parent.is_dir()
    assert override_path.parent.is_dir()


def test_empty_bot_model_env_uses_default_marker(monkeypatch):
    monkeypatch.setenv("BOT_MODEL", "")
    monkeypatch.setenv("OPENROUTER_MODEL", "")
    settings = Settings(_env_file=None)
    assert settings.bot_model is None
    assert settings.openrouter_model is None


def test_cors_origins_parses_from_csv_string(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "http://a,http://b")
    settings = Settings(_env_file=None)
    assert settings.cors_origins == ["http://a", "http://b"]


def test_webhook_retry_delays_parses_from_csv_string(monkeypatch):
    monkeypatch.setenv("WEBHOOK_RETRY_DELAYS", "1,2.5,3")
    settings = Settings(_env_file=None)
    assert settings.webhook_retry_delays == [1.0, 2.5, 3.0]


def test_cors_origins_json_list_form_is_not_supported(monkeypatch):
    # NoDecode (needed to stop pydantic-settings from json.loads()-ing the CSV string before our
    # validator runs) means a JSON-array env value is no longer parsed as JSON either -- it comes
    # through as a single, literal CSV field instead. .env.example only ever uses the CSV form, so
    # this is an accepted tradeoff, documented here rather than silently unsupported.
    monkeypatch.setenv("CORS_ORIGINS", '["http://x"]')
    settings = Settings(_env_file=None)
    assert settings.cors_origins == ['["http://x"]']


def test_real_dotenv_file_matching_env_example_parses_correctly(tmp_path, monkeypatch):
    # The actual startup path that was broken: a real .env, not synthetic env vars.
    # os.environ wins over _env_file in pydantic-settings, so an exported CORS_ORIGINS in the
    # developer's (or CI's) shell would silently make this assert the environment, not the file.
    # conftest's autouse fixture already strips these; state it here too so the test is self-contained.
    for name in ("CORS_ORIGINS", "WEBHOOK_RETRY_DELAYS", "FRONTEND_DIST", "BOT_MODEL", "OPENROUTER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "CORS_ORIGINS=http://localhost:5173\n"
        "WEBHOOK_RETRY_DELAYS=5,30,120\n"
        "FRONTEND_DIST=\n"
        "BOT_MODEL=\n"
        "OPENROUTER_MODEL=\n"
    )
    settings = Settings(_env_file=env_file)
    assert settings.cors_origins == ["http://localhost:5173"]
    assert settings.webhook_retry_delays == [5.0, 30.0, 120.0]
    assert settings.frontend_dist == Path("frontend/dist")
    assert settings.bot_model is None
    assert settings.openrouter_model is None


def test_telegram_bot_token_valid_format(monkeypatch):
    token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    settings = Settings(_env_file=None)
    assert settings.telegram_bot_token == token


def test_telegram_bot_token_empty_becomes_none(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    settings = Settings(_env_file=None)
    assert settings.telegram_bot_token is None


def test_telegram_bot_token_invalid_format_raises(monkeypatch):
    import pytest
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "invalid-token")
    with pytest.raises(Exception, match="Invalid Telegram bot token format"):
        Settings(_env_file=None)


def test_telegram_bot_token_not_set_is_none(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    settings = Settings(_env_file=None)
    assert settings.telegram_bot_token is None


def test_discord_bot_token_valid_format(monkeypatch):
    part1, part2, part3 = "testbotid1234567890", "time01", "fake_hmac_signature_value"
    token = f"{part1}.{part2}.{part3}"
    monkeypatch.setenv("DISCORD_BOT_TOKEN", token)
    settings = Settings(_env_file=None)
    assert settings.discord_bot_token == token


def test_discord_bot_token_empty_becomes_none(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "")
    settings = Settings(_env_file=None)
    assert settings.discord_bot_token is None


def test_discord_bot_token_invalid_format_raises(monkeypatch):
    import pytest
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "not-a-discord-token")
    with pytest.raises(Exception, match="Invalid Discord bot token format"):
        Settings(_env_file=None)


def test_discord_channel_settings_defaults_and_csv(monkeypatch):
    monkeypatch.delenv("DISCORD_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("DISCORD_ALLOWED_CHANNEL_IDS", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.discord_require_mention is True
    assert defaults.discord_allowed_channel_ids == []

    monkeypatch.setenv("DISCORD_REQUIRE_MENTION", "false")
    monkeypatch.setenv("DISCORD_ALLOWED_CHANNEL_IDS", "111, 222 ,333")
    custom = Settings(_env_file=None)
    assert custom.discord_require_mention is False
    assert custom.discord_allowed_channel_ids == ["111", "222", "333"]


def test_an_existing_key_in_the_old_default_location_is_carried_over(monkeypatch, tmp_path):
    """Moving the default must not mint a new key: secrets stored with the old one would be unreadable."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secret.key").write_text("old-key\n", encoding="utf-8")
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path / "bots"))
    for name in ("SECRET_KEY", "SECRET_KEY_FILE", "MCP_TOKEN_KEY", "MCP_TOKEN_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert resolve_secret_key(settings) == "old-key"
    assert (tmp_path / "bots" / ".openbot" / "secret.key").read_text(encoding="utf-8") == "old-key"
    assert (tmp_path / "secret.key").is_file()                      # copied, never removed


def test_shell_user_needs_an_api_key(monkeypatch):
    # The shell user shares the backend's localhost; without a key it could call the settings API.
    import pytest
    monkeypatch.setenv("SHELL_USER", "shell")
    monkeypatch.delenv("OPENBOT_API_KEY", raising=False)
    with pytest.raises(Exception, match="SHELL_USER needs OPENBOT_API_KEY"):
        Settings(_env_file=None)
    monkeypatch.setenv("OPENBOT_API_KEY", "k")
    assert Settings(_env_file=None).shell_user == "shell"


def test_shell_user_empty_means_unset(monkeypatch):
    monkeypatch.setenv("SHELL_USER", "")
    monkeypatch.delenv("OPENBOT_API_KEY", raising=False)
    assert Settings(_env_file=None).shell_user is None
