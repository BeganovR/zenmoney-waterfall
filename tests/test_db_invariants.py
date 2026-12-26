import pytest
from alembic import command
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    audit_log,
    ledger_entries,
    sync_state,
    telegram_chats,
)

pytestmark = pytest.mark.integration


async def test_alembic_head_matches_postgresql_schema(database, migration_config):
    async with database.engine.begin() as connection:
        version = await connection.scalar(text("SHOW server_version_num"))
        assert version.startswith("16")
        public_tables = await connection.scalar(
            text(
                "SELECT count(*) FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        )
        assert public_tables == 22
        await connection.run_sync(lambda sync: command.check(migration_config(sync)))


async def test_alembic_round_trip_on_disposable_database(database, migration_config):
    async with database.engine.begin() as connection:
        await connection.run_sync(lambda sync: command.downgrade(migration_config(sync), "base"))
        assert await connection.scalar(text("SELECT to_regclass('public.ledger_entries')")) is None
        await connection.run_sync(lambda sync: command.upgrade(migration_config(sync), "head"))
        await connection.run_sync(lambda sync: command.check(migration_config(sync)))


async def test_shared_chat_migration_keeps_legacy_pin(database, migration_config):
    async with database.transaction() as repo:
        await repo.lock_sync()
        await repo.update(
            sync_state, sync_state.c.id == 1, pinned_chat_id=123, pinned_message_id=21
        )
    async with database.engine.begin() as connection:
        await connection.run_sync(
            lambda sync: command.downgrade(migration_config(sync), "0006_timeline_overrides")
        )
        await connection.run_sync(lambda sync: command.upgrade(migration_config(sync), "head"))
        result = await connection.execute(select(telegram_chats))
        chat = result.mappings().one()
        assert (chat["chat_id"], chat["user_id"], chat["pinned_message_id"]) == (123, 123, 21)


async def test_one_account_can_hold_two_primary_roles(database):
    async with database.transaction() as repo:
        shared = await repo.insert(accounts, zenmoney_account_id="shared-account", title="Фонды")
        other = await repo.insert(accounts, zenmoney_account_id="other-account", title="Шлюз")
        for role in ("gateway", "sinking_funds"):
            await repo.insert(
                account_role_bindings, account_id=shared["id"], role=role, is_primary=True
            )

        with pytest.raises(IntegrityError):
            async with repo.session.begin_nested():
                await repo.insert(
                    account_role_bindings, account_id=other["id"], role="gateway", is_primary=True
                )

        await repo.insert(
            account_role_bindings, account_id=other["id"], role="gateway", is_primary=False
        )


async def test_ledger_supports_reversal_and_rejects_rewrites(database):
    async with database.transaction() as repo:
        await repo.lock_financial_state(["2026-11"])
        audit = await repo.insert(
            audit_log, actor="user", entity_type="fixture", entity_id="original", action="confirm"
        )
        entry = await repo.insert(
            ledger_entries,
            year_month="2026-11",
            entry_type="expense",
            amount_minor=1750,
            audit_log_id=audit["id"],
            idempotency_key="original",
        )
        reversal = {
            "year_month": "2026-11",
            "entry_type": "reversal",
            "projection_entry_type": "expense",
            "reverses_entry_id": entry["id"],
            "audit_log_id": audit["id"],
        }
        with pytest.raises(IntegrityError, match="reversal must offset"):
            async with repo.session.begin_nested():
                await repo.insert(
                    ledger_entries, **reversal, amount_minor=-1749, idempotency_key="invalid"
                )

        await repo.insert(
            ledger_entries, **reversal, amount_minor=-1750, idempotency_key="reversal"
        )

        for statement in (
            "UPDATE ledger_entries SET note = 'rewrite'",
            "DELETE FROM ledger_entries",
            "TRUNCATE ledger_entries",
        ):
            with pytest.raises(DBAPIError, match="append-only"):
                async with repo.session.begin_nested():
                    await repo.session.execute(text(statement))

        result = await repo.session.scalars(
            select(ledger_entries.c.amount_minor).order_by(ledger_entries.c.id)
        )
        assert result.all() == [1750, -1750]
