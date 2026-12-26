from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import Table, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import budget_periods, envelope_period_state, sync_state


class Repository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, table: Table, **keys: Any) -> RowMapping | None:
        criteria = [table.c[name] == value for name, value in keys.items()]
        result = await self.session.execute(select(table).where(*criteria))
        return result.mappings().one_or_none()

    async def rows(
        self, table: Table, *conditions: Any, order_by: Sequence[Any] = ()
    ) -> list[RowMapping]:
        query = select(table).where(*conditions).order_by(*order_by)
        return list((await self.session.execute(query)).mappings())

    async def insert(self, table: Table, **values: Any) -> RowMapping:
        result = await self.session.execute(table.insert().values(**values).returning(table))
        return result.mappings().one()

    async def update(self, table: Table, *conditions: Any, **values: Any) -> list[RowMapping]:
        query = table.update().where(*conditions).values(**values).returning(table)
        return list((await self.session.execute(query)).mappings())

    async def ensure(self, table: Table, *, conflict: tuple[str, ...], **values: Any) -> RowMapping:
        statement = (
            pg_insert(table)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[table.c[name] for name in conflict])
            .returning(table)
        )
        inserted = (await self.session.execute(statement)).mappings().one_or_none()
        if inserted is not None:
            return inserted
        existing = await self.get(table, **{name: values[name] for name in conflict})
        if existing is None:
            raise RuntimeError(f"Concurrent removal from {table.name}")
        return existing

    async def lock_sync(self) -> RowMapping:
        await self.ensure(sync_state, conflict=("id",), id=1)
        query = select(sync_state).where(sync_state.c.id == 1).with_for_update()
        return (await self.session.execute(query)).mappings().one()

    async def lock_periods(self, months: Iterable[str]) -> dict[str, RowMapping]:
        locked = {}
        for month in sorted(set(months)):
            await self.ensure(budget_periods, conflict=("year_month",), year_month=month)
            query = (
                select(budget_periods).where(budget_periods.c.year_month == month).with_for_update()
            )
            locked[month] = (await self.session.execute(query)).mappings().one()
        return locked

    async def lock_financial_state(self, months: Iterable[str]) -> dict[str, RowMapping]:
        periods = await self.lock_periods(months)
        query = (
            select(envelope_period_state)
            .where(envelope_period_state.c.year_month.in_(periods))
            .order_by(envelope_period_state.c.id)
            .with_for_update()
        )
        await self.session.execute(query)
        return periods
