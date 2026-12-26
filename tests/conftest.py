import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

from app.infrastructure.db.uow import Database

os.environ["PYTHON_DOTENV_DISABLED"] = "1"


@pytest.fixture(autouse=True)
def disable_live_zenmoney_sync(monkeypatch, tmp_path):
    monkeypatch.setenv("ZENMONEY_AUTH_DIR", str(tmp_path / "unused"))
    for key in list(os.environ):
        if key.startswith(("BUDGET_", "TELEGRAM_", "LLM_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("ZENMONEY_MCP_TRANSPORT", "http")
    monkeypatch.delenv("ZENMONEY_MCP_BEARER_TOKEN", raising=False)


@pytest.fixture(scope="session")
def postgres_url():
    with PostgresContainer("postgres:16-alpine", driver="asyncpg").with_tmpfs_mount(
        "/var/lib/postgresql/data", "size=512m"
    ) as container:
        yield make_url(container.get_connection_url())


def _migration_config(connection: Connection) -> Config:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["connection"] = connection
    return config


@pytest.fixture
def migration_config():
    return _migration_config


@pytest.fixture
async def database(postgres_url):
    uid = f"test_{uuid4().hex}"
    admin = Database(postgres_url)
    db = Database(postgres_url.set(database=uid))
    try:
        async with admin.engine.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(text(f"CREATE DATABASE {uid}"))
        async with db.engine.begin() as connection:
            await connection.run_sync(lambda sync: command.upgrade(_migration_config(sync), "head"))
        yield db
    finally:
        await db.dispose()
        try:
            async with admin.engine.connect() as connection:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                await connection.execute(text(f"DROP DATABASE IF EXISTS {uid} WITH (FORCE)"))
        finally:
            await admin.dispose()
