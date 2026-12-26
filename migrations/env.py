import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.infrastructure.db.models import metadata
from app.infrastructure.db.uow import async_database_url

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)


def database_url():
    configured = os.environ.get("DATABASE_URL") or config.get_main_option("sqlalchemy.url")
    if not configured:
        raise RuntimeError("DATABASE_URL is required")
    return async_database_url(configured)


def run_migrations(connection=None):
    if connection is None:
        context.configure(
            url=database_url(),
            target_metadata=metadata,
            literal_binds=True,
            dialect_opts={"paramstyle": "named"},
            compare_server_default=True,
        )
    else:
        context.configure(
            connection=connection, target_metadata=metadata, compare_server_default=True
        )
    with context.begin_transaction():
        context.run_migrations()


async def run_online():
    engine = create_async_engine(database_url(), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations()
elif config.attributes.get("connection") is not None:
    run_migrations(config.attributes["connection"])
else:
    asyncio.run(run_online())
