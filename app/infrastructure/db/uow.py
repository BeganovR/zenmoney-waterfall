from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure.db.repositories import Repository


def async_database_url(url: str | URL) -> URL:
    parsed = make_url(url)
    if parsed.drivername in {"postgres", "postgresql"}:
        return parsed.set(drivername="postgresql+asyncpg")
    return parsed


class Database:
    def __init__(self, url: str | URL):
        self.engine = create_async_engine(
            async_database_url(url), pool_pre_ping=True, hide_parameters=True
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Repository]:
        async with self.sessions.begin() as session:
            yield Repository(session)

    async def dispose(self) -> None:
        await self.engine.dispose()
