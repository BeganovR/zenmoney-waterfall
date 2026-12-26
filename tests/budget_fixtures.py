import json

from app.infrastructure.db.models import account_role_bindings, accounts, envelopes, one_off_goals

DAILY, SHARED, SAVINGS, TRANSIT, CREDIT_CARD = (
    "test-daily",
    "test-shared",
    "test-reserve",
    "test-transit",
    "test-credit",
)
BINDINGS = (
    (DAILY, "daily_card", True),
    (SHARED, "gateway", True),
    (SAVINGS, "savings", True),
    (TRANSIT, "daily_card", False),
    (CREDIT_CARD, "credit_card_pool", False),
    ("test-excluded", "ignored", False),
)


async def configure_test_budget(database, monkeypatch, seed_configuration):
    async with database.transaction() as repo:
        ids = {row["zenmoney_account_id"]: row["id"] for row in await repo.rows(accounts)}
    for key, account in (
        ("DAILY", DAILY),
        ("GATEWAY", SHARED),
        ("SAVINGS", SAVINGS),
        ("CREDIT", CREDIT_CARD),
    ):
        monkeypatch.setenv(f"BUDGET_{key}_ID", str(ids[account]))
    monkeypatch.setenv(
        "BUDGET_INCOMES",
        json.dumps(
            [
                {"slug": "stipend", "name": "Стипендия", "day": 2, "until": 4, "rub": 12000},
                {"slug": "salary_advance", "name": "Аванс", "day": 4, "rub": 35000},
                {"slug": "rent_income", "name": "Аренда", "day": 19, "rub": 40000},
                {"slug": "bonus", "name": "Доп. доход", "day": 26, "rub": 5000, "reliable": False},
                {"slug": "salary_main", "name": "Зарплата", "day": 22, "rub": 45000},
            ]
        ),
    )
    await seed_configuration(database)
    async with database.transaction() as repo:
        await repo.update(
            account_role_bindings,
            account_role_bindings.c.account_id == ids[TRANSIT],
            role="daily_card",
        )
        await repo.update(
            envelopes, envelopes.c.slug == "loans", due_day=30, monthly_plan_minor=100000
        )
        await repo.insert(
            one_off_goals,
            slug="sample_gifts",
            name="Подарки друзьям",
            target_month="2026-12",
            target_amount_minor=2000000,
            priority=20,
            funding_mode="asap",
            status="active",
        )
