"""Diagnostic logging: a detailed, timestamped log file so that "the bot cannot see my files" style
problems can be traced after the fact (which workspace root was resolved, which directory each run
used, what every tool call asked for and returned)."""
import logging
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager

import openbot.tools.builtin.shell_container as sc
from openbot.config import DEFAULT_SHELL_DOCKER_IMAGE, Settings
from openbot.logsetup import configure_logging
from openbot.main import create_app


def _file_handlers(logger: logging.Logger) -> list[logging.Handler]:
    return [h for h in logger.handlers if isinstance(h, logging.FileHandler)]


def test_configure_logging_writes_debug_detail_to_file_and_honours_console_level(settings):
    settings.log_level = "WARNING"
    configure_logging(settings)
    log = logging.getLogger("openbot.test_logging")
    log.debug("debug-detail-line")
    log.warning("warning-line")
    for h in logging.getLogger("openbot").handlers:
        h.flush()
    text = Path(settings.log_file).read_text()
    assert "debug-detail-line" in text and "warning-line" in text
    # timestamped and named, so lines from different components can be correlated
    assert "openbot.test_logging" in text
    console = [h for h in logging.getLogger("openbot").handlers if not isinstance(h, logging.FileHandler)]
    assert console and all(h.level == logging.WARNING for h in console)


def test_configure_logging_twice_does_not_stack_handlers(settings):
    configure_logging(settings)
    configure_logging(settings)
    root = logging.getLogger("openbot")
    assert len(_file_handlers(root)) == 1
    assert len([h for h in root.handlers if not isinstance(h, logging.FileHandler)]) == 1


def test_configure_logging_creates_parent_directory(settings, tmp_path):
    settings.log_file = tmp_path / "nested" / "dir" / "openbot.log"
    configure_logging(settings)
    assert settings.log_file.exists()


@pytest.mark.parametrize("access_propagates", [True, False])
def test_uvicorn_lines_are_mirrored_to_file_exactly_once(settings, access_propagates, monkeypatch):
    # Under uvicorn, uvicorn.access has its own handler and propagate=False; outside it, it propagates
    # to the parent like any logger. Both must land in the file exactly once.
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "propagate", access_propagates)
    configure_logging(settings)
    # uvicorn sets these levels itself when it owns the process; outside it they are NOTSET.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.INFO)
    logging.getLogger("uvicorn.error").info("uvicorn-error-line")
    logging.getLogger("uvicorn.access").info("uvicorn-access-line")
    for name in ("openbot", "uvicorn", "uvicorn.access"):
        for h in logging.getLogger(name).handlers:
            h.flush()
    text = Path(settings.log_file).read_text()
    assert text.count("uvicorn-error-line") == 1
    assert text.count("uvicorn-access-line") == 1


def test_empty_log_file_env_uses_default(monkeypatch):
    monkeypatch.setenv("LOG_FILE", "")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY", raising=False)
    s = Settings(_env_file=None)
    assert s.log_file == Path(".openbot/logs/openbot.log")
    assert s.log_level == "INFO"


def test_log_file_defaults_beside_the_database(monkeypatch, tmp_path):
    monkeypatch.delenv("LOG_FILE", raising=False)
    s = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'db' / 'openbot.db'}")
    assert s.log_file == tmp_path / "db" / "logs" / "openbot.log"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("OPENBOT_ROOT_DIRECTORY", str(tmp_path))
    rooted = Settings(_env_file=None)
    monkeypatch.delenv("OPENBOT_ROOT_DIRECTORY")
    assert rooted.log_file == tmp_path / ".openbot" / "logs" / "openbot.log"
    assert Settings(_env_file=None, database_url="sqlite+aiosqlite://").log_file == Path("logs/openbot.log")
    assert Settings(_env_file=None, database_url="postgresql+asyncpg://h/db").log_file == Path("logs/openbot.log")


def test_explicit_log_file_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "mine.log"))
    s = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'openbot.db'}")
    assert s.log_file == tmp_path / "mine.log"


async def test_startup_logs_resolved_configuration(settings, caplog, monkeypatch):
    # Pin the mode off rather than rely on the environment: `create_app` calls load_dotenv(), so a
    # developer with OPENBOT_SHELL_DOCKER=1 exported — or in a repo-root .env, which README tells an
    # operator to write — would otherwise flip the line this test reads, and CI (no .env) could not
    # see it. The other direction is covered by test_startup_logs_the_container_mode below.
    monkeypatch.setattr(settings, "shell_docker", False)
    caplog.set_level(logging.INFO, logger="openbot")
    app = create_app(settings)
    async with LifespanManager(app):
        pass
    startup = [r.getMessage() for r in caplog.records if r.getMessage().startswith("startup:")]
    assert len(startup) == 1
    line = startup[0]
    assert f"workspace_root={settings.workspace_root.resolve()}" in line
    assert f"tools_dir={settings.tools_dir.resolve()}" in line
    assert "cwd=" in line and "database_url=" in line and "log_file=" in line
    # Whether the container mode is in force is the one answer the log must not leave to inference:
    # an operator debugging "where did this command run" needs it, and the tool result does not say.
    assert "shell_docker=off" in line


async def test_startup_logs_the_container_mode(settings, caplog, monkeypatch):
    """The mode is on, so the log must say which image. `build_services` then really builds a
    `ShellContainerManager` and `start_background` really calls `reclaim()` (main.py:154-158) — which
    queries the daemon and `rm -f`s every `openbot.shell=1` container whose thread is not in this
    test's throwaway database. That is the machine of whoever is validating this PR: Docker up, the
    mode on, possibly a command running under test. The unit suite must not reach the real daemon, so
    `reclaim` is stubbed; the `_docker` tripwire is the guard on that stub, and it holds in CI (no
    daemon needed) — drop the stub and the real `reclaim` calls `_docker`, which raises. Without the
    tripwire this test would pass anyway on a machine without Docker, since an unreachable daemon is
    only a warning. What `reclaim` does to containers is covered by test_shell_container.py's reclaim
    tests and by test_shell_container_live.py."""
    reclaimed: list[object] = []

    async def no_reclaim(services):  # records instead of reaching the developer's daemon
        reclaimed.append(services)

    async def no_docker(*args, **kwargs):  # the stub above must mean no control command at all
        raise AssertionError(f"the unit suite reached the real Docker daemon: docker {args[0]}")

    monkeypatch.setattr(sc, "reclaim", no_reclaim)
    monkeypatch.setattr(sc, "_docker", no_docker)
    monkeypatch.setenv("OPENBOT_SHELL_DOCKER", "1")
    monkeypatch.setattr(settings, "shell_docker", True)
    monkeypatch.setattr(settings, "shell_docker_image", DEFAULT_SHELL_DOCKER_IMAGE)
    caplog.set_level(logging.INFO, logger="openbot")
    app = create_app(settings)
    async with LifespanManager(app):
        pass
    assert reclaimed, "the startup hook was not called, so the stub proves nothing"
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("startup:"))
    assert f"shell_docker={DEFAULT_SHELL_DOCKER_IMAGE}" in line, "the log did not say the sandbox was on"
