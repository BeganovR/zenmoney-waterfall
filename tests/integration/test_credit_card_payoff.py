from dataclasses import replace
from datetime import timedelta

import pytest
from test_application_services import DAY, Gateway, configure, operation, state, tx_id

from app.application.budget_service import timeline_response
from app.application.ports import AccountSnapshot
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService, read_cashflow_snapshot
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plan_items,
    allocation_plans,
    envelopes,
    ledger_entries,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("balance", "booked", "unbudgeted"), ((-30_050, 0, 30_050), (-200_000, 200_000, 0), (5, 0, 0))
)
async def test_credit_card_plan_and_ledger_against_postgres(database, balance, booked, unbudgeted):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    credit = AccountSnapshot("credit", "Лимит", "Банк В", "credit", "RUB", balance, False, True, {})
    gateway.accounts.append(credit)
    gateway.transactions = [operation("receipt", 3_000_000, expense=None, income="gateway")]
    if booked:
        async with database.transaction() as repo:
            await repo.update(
                envelopes, envelopes.c.id == ids["groceries"], monthly_plan_minor=300_000
            )
        gateway.transactions.extend(
            (
                operation(
                    "previous-payoff",
                    50_000,
                    expense="gateway",
                    income="credit",
                    day=DAY - timedelta(days=1),
                ),
                operation("purchase", booked, expense="credit"),
            )
        )
    await sync.sync(DAY)
    async with database.transaction() as repo:
        card_id = (await repo.get(accounts, zenmoney_account_id="credit"))["id"]
        await repo.insert(account_role_bindings, account_id=card_id, role="credit_card_pool")
    review = ReviewService(database)
    receipt_id = await tx_id(database, "receipt")
    await review.confirm_income(receipt_id, idempotency_key="confirm-income")
    if booked:
        await review.confirm(
            await tx_id(database, "purchase"),
            {ids["groceries"]: booked},
            idempotency_key="credit-purchase",
        )

    async with database.transaction() as repo:
        model = await read_cashflow_snapshot(repo, DAY)
        assert model.role_accounts["credit_card_pool"] == card_id
        assert model.credit_card_unbudgeted_minor == unbudgeted
        assert sum(model.credit_card_budgeted_by_role.values()) == booked
        timeline = await timeline_response(repo, DAY, 45)
        row = [
            e
            for window in timeline["windows"]
            for e in window["events"]
            if e["id"] == "credit_card_payoff"
        ]
        assert [e["amount_minor"] for e in row] == ([balance] if balance < 0 else [])
        assert not any(e["editable"] for e in row)

    service = WaterfallService(database)
    plan_id = await service.propose([receipt_id], as_of=DAY, idempotency_key="plan")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == plan_id)
        summary = plan["transfer_summary"]
        assert sum(item["amount_minor"] for item in items) == plan["total_income_minor"]
        direct = [item for item in items if item["target_type"] == "credit_card_payoff"]
        assert [item["amount_minor"] for item in direct] == ([unbudgeted] if unbudgeted else [])
        assert all(item["priority_tier"] == "P0" for item in direct)
        assert summary["credit_card_payoff_minor"] == max(0, -balance)
        assert sum(summary["credit_card_diverted_by_tier"].values()) == booked
        single_card_transfer = [
            row for row in summary["transfers"] if row["account_to_id"] == card_id
        ]
        assert [row["amount_minor"] for row in single_card_transfer] == (
            [-balance] if balance < 0 else []
        )
        if booked:
            allocated_daily = sum(
                i["amount_minor"] for i in items if i["account_role"] == "daily_card"
            )
            delivered_daily = sum(
                i["amount_minor"]
                for i in summary["transfers"]
                if i["account_to_id"] == ids["daily"]
            )
            assert delivered_daily == allocated_daily - booked

    assert await service.apply(plan_id, idempotency_key="applied")
    assert not await service.apply(plan_id, idempotency_key="applied")
    async with database.transaction() as repo:
        ledger = await repo.rows(
            ledger_entries, ledger_entries.c.entry_type == "credit_card_payoff"
        )
        assert [row["amount_minor"] for row in ledger] == ([-balance] if balance < 0 else [])
        assert (await state(repo, ids["groceries"]))["spent_minor"] == booked
        in_flight = await read_cashflow_snapshot(repo, DAY)
        assert in_flight.credit_card_in_flight_minor == max(0, -balance)
        assert in_flight.credit_card_outstanding_minor == 0

    if balance < 0:
        gateway.transactions.append(
            operation("actual-payoff", -balance, expense="gateway", income="credit")
        )
        await sync.sync(DAY)
        async with database.transaction() as repo:
            stale = await read_cashflow_snapshot(repo, DAY)
            assert stale.credit_card_debt_minor == -balance
            assert stale.credit_card_in_flight_minor == -balance
            assert stale.credit_card_outstanding_minor == 0

        gateway.accounts[-1] = replace(credit, balance_minor=-10_000)
        gateway.transactions.append(
            operation("new-credit-spend", 10_000, expense="credit", day=DAY + timedelta(days=1))
        )
        tomorrow = DAY + timedelta(days=1)
        await sync.sync(tomorrow)
        await review.confirm(
            await tx_id(database, "new-credit-spend"),
            {ids["groceries"]: 10_000},
            idempotency_key="new-spend",
        )
        async with database.transaction() as repo:
            after_sync = await read_cashflow_snapshot(repo, tomorrow)
            assert not after_sync.credit_card_in_flight_minor
            assert after_sync.credit_card_outstanding_minor == 10_000
            assert after_sync.credit_card_budgeted_by_role == {"daily_card": 10_000}
