import io

from alembic import command
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.store.memory import InMemoryStore
from langgraph.store.sqlite import AsyncSqliteStore

from openbot.config import Settings
from openbot.db.session import _alembic_config, make_engine, run_migrations
from openbot.runtime.persistence import open_langgraph_backends, sqlite_path


def test_sqlite_path():
    assert sqlite_path("sqlite+aiosqlite:///./openbot.db") == "./openbot.db"
    assert sqlite_path("sqlite+aiosqlite:///:memory:") == ":memory:"


async def test_memory_backends():
    st = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    async with open_langgraph_backends(st, None) as (saver, store):
        assert isinstance(saver, InMemorySaver) and isinstance(store, InMemoryStore)


async def test_sqlite_backends(tmp_path):
    st = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path}/app.db")
    async with open_langgraph_backends(st, None) as (saver, store):
        assert isinstance(saver, AsyncSqliteSaver) and isinstance(store, AsyncSqliteStore)
        await store.aput(("bots", "b1", "memories"), "k", {"content": "likes tests"})
        item = await store.aget(("bots", "b1", "memories"), "k")
        assert item.value["content"] == "likes tests"
    assert (tmp_path / "app.langgraph.db").exists()


async def test_a_percent_sign_in_the_database_url(tmp_path):
    """A password in a Postgres URL has its special characters percent-encoded."""
    await run_migrations(f"sqlite+aiosqlite:///{tmp_path}/p%40ss.db")
    assert (tmp_path / "p%40ss.db").exists()


def test_the_postgres_driver_is_installed():
    assert make_engine("postgresql+asyncpg://u:p@localhost/openbot").dialect.driver == "asyncpg"


def test_marking_old_threads_renamed_is_valid_on_postgres():
    """Postgres, unlike SQLite, refuses a number for a boolean column."""
    config = _alembic_config("postgresql+asyncpg://u:p@localhost/openbot")
    config.output_buffer = io.StringIO()
    command.upgrade(config, "0012:0013", sql=True)
    assert "SET auto_renamed = true" in config.output_buffer.getvalue()
