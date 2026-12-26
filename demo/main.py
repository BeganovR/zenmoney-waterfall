import asyncio
import os
from datetime import date, timedelta

import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.application.ledger_store import audit, ensure_states, write_postings
from app.domain.ledger import Posting
from app.domain.weekly import month_key
from app.infrastructure.db.models import accounts, envelopes, one_off_goals
from app.infrastructure.db.seed import seed_configuration
from app.infrastructure.db.uow import Database

URL = "postgresql+asyncpg://postgres@/postgres?host=/var/run/postgresql"


class DemoUser:
    async def authorize(self, request: Request) -> int:
        request.state.telegram_user_name = "Демо"
        return 1


async def populate(db: Database, today: date):
    async with db.transaction() as repo:
        if await repo.session.scalar(select(accounts.c.id).limit(1)):
            return
        for key, name, balance in (
            ("DAILY", "Карта", 22000),
            ("GATEWAY", "Счета и фонды", 27000),
            ("SAVINGS", "Сбережения", 50000),
        ):
            row = await repo.insert(
                accounts,
                title=name,
                zenmoney_account_id=f"demo-{key}",
                current_balance_minor=balance * 100,
                opening_balance_minor=balance * 100,
            )
            os.environ[f"BUDGET_{key}_ID"] = str(row["id"])
    await seed_configuration(db)
    async with db.transaction() as repo:
        await ensure_states(repo, [month_key(today)])
        goal = await repo.insert(
            one_off_goals,
            slug="weekend",
            name="Поездка за город",
            target_month=month_key(today + timedelta(days=65)),
            target_amount_minor=2400000,
            priority=10,
            funding_mode="asap",
            status="active",
        )
        amounts = {
            "groceries": 12000,
            "cafes": 3000,
            "lunch": 3000,
            "household": 2000,
            "leisure": 1500,
            "taxi_carshare": 500,
            "travel": 4000,
            "jkh": 5000,
            "health_fixed": 6000,
            "subscriptions": 1000,
            "tech_big": 3000,
        }
        postings = [
            Posting("allocation", amounts[row["slug"]] * 100, row["id"])
            for row in await repo.rows(envelopes)
            if row["slug"] in amounts
        ]
        postings.append(Posting("allocation", 800000, goal_id=goal["id"]))
        audit_id = await audit(
            repo, actor="user", entity_type="demo", entity_id=1, action="initialize"
        )
        await write_postings(repo, postings, day=today, audit_id=audit_id)


async def run():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.application.timezone import configured_timezone
    from app.interfaces.api.main import create_app

    db = Database(URL)
    try:
        await populate(db, datetime.now(ZoneInfo(configured_timezone())).date())
        app = create_app(database=db, auth=DemoUser(), require_budget_version=True)

        @app.middleware("http")
        async def local_snapshot(request: Request, call_next):
            if request.method == "POST" and request.url.path == "/api/plan/sync":
                return JSONResponse({"synced": False, "demo": True})
            return await call_next(request)

        await uvicorn.Server(
            uvicorn.Config(app, host="0.0.0.0", port=8000, access_log=False)
        ).serve()
    finally:
        await db.dispose()


if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["DATABASE_URL"] = URL
    os.environ["ZENMONEY_MCP_TRANSPORT"] = "disabled"
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(run())
