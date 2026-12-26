import os

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.budget_config import incomes, subscription_plan
from app.domain.models import DEFAULT_FUND_LIMITS_MINOR

from .models import (
    account_role_bindings,
    accounts,
    envelopes,
    income_sources,
    system_tx_rules,
)
from .uow import Database

MANDATORY = (
    ("health_fixed", "Здоровье", 6000, 7, "fixed", False),
    ("pass_1", "Проездной", 1500, 1, "flexible", False),
    ("gym_1", "Спортзал", 2000, 10, "fixed", False),
    ("mobile_1", "Связь", 500, 15, "fixed", False),
    ("jkh", "ЖКХ", 5000, 20, "fixed", True),
    ("loans", "Кредиты", 0, 25, "fixed", False),
)
DAILY_ENVELOPES = (
    ("groceries", "Продукты", 18000, "monthly_soft_weekly", None),
    ("cafes", "Кафе и рестораны", 4000, "strict_weekly", None),
    ("lunch", "Обеды", 4400, "strict_weekly_fixed", 100000),
    ("household", "Для дома", 3000, "monthly", None),
    ("leisure", "Досуг", 3000, "monthly", None),
    ("taxi_carshare", "Такси и каршеринг", 1500, "monthly", None),
)
FUNDS = (
    ("pharmacy", "Аптека", 1000),
    ("clothes_care", "Одежда и уход", 2000),
    ("gifts_flowers", "Подарки и цветы", 1000),
    ("tech_big", "Техника и дом", 2000),
    ("travel", "Отпуск и поездки", 4000),
)


def _envelopes():
    amount, day = subscription_plan()
    bills = (("subscriptions", "Подписки", amount, day, "fixed", True), *MANDATORY)
    for priority, (slug, name, rub, due, flexibility, rollover) in enumerate(bills, 1):
        yield {
            "slug": slug,
            "name": name,
            "monthly_plan_minor": rub * 100,
            "layer": "mandatory",
            "account_role": "gateway",
            "due_day": due,
            "date_flexibility": flexibility,
            "rollover": rollover,
            "control_mode": "by_date",
            "priority": priority,
        }
    for priority, (slug, name, rub, mode, weekly) in enumerate(DAILY_ENVELOPES, 1):
        yield {
            "slug": slug,
            "name": name,
            "monthly_plan_minor": rub * 100,
            "layer": "daily",
            "account_role": "daily_card",
            "control_mode": mode,
            "weekly_fixed_minor": weekly,
            "priority": priority,
        }
    for priority, (slug, name, rub) in enumerate(FUNDS, 1):
        yield {
            "slug": slug,
            "name": name,
            "monthly_plan_minor": rub * 100,
            "layer": "sinking_fund",
            "fund_limit_minor": DEFAULT_FUND_LIMITS_MINOR.get(slug),
            "account_role": "sinking_funds",
            "control_mode": "accumulating",
            "rollover": True,
            "priority": priority,
        }


def _bindings(discovered):
    by_id = {row["id"]: row for row in discovered}
    bindings = []
    selected = set()
    for key, roles, primary in (
        ("BUDGET_DAILY_ID", ("daily_card",), True),
        ("BUDGET_GATEWAY_ID", ("gateway", "sinking_funds"), True),
        ("BUDGET_SAVINGS_ID", ("savings",), True),
        ("BUDGET_CREDIT_ID", ("credit_card_pool",), False),
    ):
        value = os.getenv(key, "").strip()
        if not primary and not value:
            continue
        if not value.isascii() or not value.isdecimal() or len(value) > 19:
            raise ValueError(f"Укажите числовой {key} из команды accounts")
        account_id = int(value)
        row = by_id.get(account_id)
        if not row or row["is_archived"] or not row["is_active"] or row["currency"] != "RUB":
            raise ValueError(f"{key}: нужен активный рублёвый счёт из команды accounts")
        if account_id in selected:
            raise ValueError(f"{key}: для каждой роли нужен отдельный счёт")
        selected.add(account_id)
        bindings.extend(
            {"account_id": account_id, "role": role, "is_primary": primary} for role in roles
        )
    bindings.extend(
        {"account_id": i, "role": "ignored", "is_primary": False} for i in by_id.keys() - selected
    )
    return bindings


async def seed_configuration(db: Database) -> dict[str, int]:
    async with db.transaction() as repo:
        session = repo.session
        discovered = (
            await session.execute(select(accounts).order_by(accounts.c.id).with_for_update())
        ).mappings()
        if await session.scalar(
            select(account_role_bindings.c.id).where(account_role_bindings.c.is_primary).limit(1)
        ):
            raise ValueError("Бюджет уже настроен. Меняйте счета и лимиты в Mini App.")
        bindings = _bindings(discovered)
        definitions = list(_envelopes())
        sources = incomes()
        await session.execute(
            insert(account_role_bindings).values(bindings).on_conflict_do_nothing()
        )
        for envelope in definitions:
            await session.execute(insert(envelopes).values(**envelope).on_conflict_do_nothing())
        for source in sources:
            await session.execute(
                insert(income_sources)
                .values(
                    slug=source.slug,
                    name=source.name,
                    expected_day=source.day,
                    expected_day_end=source.until or source.day,
                    expected_amount_minor=source.rub * 100,
                    is_reliable=source.reliable,
                )
                .on_conflict_do_nothing()
            )
        rules = (
            {
                "rule_type": "bank_interest",
                "criteria": {"tx_type": "income", "comments_or_payees": ["проценты на остаток"]},
                "action": "passive_income",
            },
            {
                "rule_type": "bank_cashback",
                "criteria": {
                    "tx_type": "income",
                    "comments_or_payees": ["зачисление кэшбэка", "выплата кешбэка"],
                },
                "action": "passive_income",
            },
        )
        existing_rules = set((await session.scalars(select(system_tx_rules.c.rule_type))).all())
        for rule in rules:
            if rule["rule_type"] not in existing_rules:
                await session.execute(insert(system_tx_rules).values(**rule))
    return {
        "bindings": len(bindings),
        "envelopes": len(definitions),
        "income_sources": len(sources),
        "goals": 0,
        "system_rules": len(rules),
    }
