import json
from argparse import Namespace
from contextlib import asynccontextmanager
from datetime import date

import pytest
from sqlalchemy import select

from app import cli
from app.application.budget_service import BudgetReadService
from app.infrastructure.db.historical_replay import run_historical_replay
from app.infrastructure.db.models import account_role_bindings, envelopes
from app.infrastructure.db.seed import seed_configuration

pytestmark = pytest.mark.integration
TODAY = date(2028, 3, 10)


class ExampleMcp:
    async def read(self, name, arguments):
        if name == "list_accounts":
            rows = [
                {
                    "id": f"a{i}",
                    "instrument": "RUB" if i != 4 else "USD",
                    "name": f"Карта {i}",
                    "type": "card",
                    "isInBalance": True,
                    "isArchived": i == 5,
                    "balance": 0,
                }
                for i in range(1, 6)
            ]
        elif name == "list_categories":
            rows = []
        else:
            assert name == "list_transactions"
            rows = [
                {"id": "income", "date": str(TODAY), "income": {"accountId": "a2", "amount": 90000}}
            ]
        return {"data": rows, "nextCursor": None}


async def test_first_run_on_empty_database(database, monkeypatch):
    @asynccontextmanager
    async def connect():
        yield ExampleMcp()

    monkeypatch.setattr(cli, "open_tool_client", connect)
    monkeypatch.setenv("DATABASE_URL", database.engine.url.render_as_string(hide_password=False))
    listing = await cli.run(Namespace(command="accounts"))
    assert len(listing["accounts"]) == 4
    assert all(set(row) == {"id", "title", "currency"} for row in listing["accounts"])
    for key, index in (("DAILY", 0), ("GATEWAY", 1), ("SAVINGS", 2)):
        monkeypatch.setenv(f"BUDGET_{key}_ID", str(listing["accounts"][index]["id"]))
    monkeypatch.setenv("BUDGET_SUBSCRIPTIONS", json.dumps({"Сервис": 500}))
    monkeypatch.setenv("BUDGET_ANNUAL_RESERVE_RUB", "200")
    monkeypatch.setenv("BUDGET_SAVINGS_TARGET_RUB", "15000")
    created = await cli.run(Namespace(command="seed"))
    assert created["goals"] == 0 and created["income_sources"] == 2
    async with database.transaction() as repo:
        service = await repo.get(envelopes, slug="subscriptions")
        assert service["monthly_plan_minor"] == 70000
        roles = await repo.rows(account_role_bindings)
        assert sum(row["is_primary"] for row in roles) == 4
        assert sum(row["role"] == "ignored" for row in roles) == 2
    with pytest.raises(ValueError, match="уже настроен"):
        await seed_configuration(database)
    result = await cli.run(
        Namespace(command="start-baseline", today=True, current_day=TODAY, as_of=None, from_tx=None)
    )
    assert result["as_of"] == str(TODAY)
    plan = await BudgetReadService(database, today=lambda: TODAY).plan()
    assert plan["savings_target_minor"] == 1500000
    assert plan["expected_reliable_income_minor"] == 9000000
    report = await run_historical_replay(database, TODAY, TODAY)
    assert report["matched_receipts"] == {"salary": 1}
    assert report["totals"]["grouped_plans"] == 1
    assert report["totals"]["income_minor"] == 9000000


async def test_no_partial_seed_without_accounts(database):
    with pytest.raises(ValueError, match="BUDGET_DAILY_ID"):
        await seed_configuration(database)
    async with database.transaction() as repo:
        assert not await repo.session.scalar(select(envelopes.c.id))
