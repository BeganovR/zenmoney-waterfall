from dataclasses import replace
from datetime import timedelta

import pytest
from test_application_services import DAY, Gateway, configure, operation, state, tx_id
from test_miniapp_api import TODAY
from test_miniapp_api import client as api_client  # noqa: F401
from test_miniapp_api import configured as api_configured  # noqa: F401
from test_telegram_e2e import OWNER, buttons, card, transaction
from test_telegram_e2e import runtime as telegram_runtime  # noqa: F401

from app.application.budget_commands import BudgetCommands
from app.application.budget_service import BudgetReadService, audit_account_balances
from app.application.ledger_store import net_reimbursement
from app.application.review_service import AlreadyClassifiedError, ReviewService
from app.application.scheduled_expenses import (
    CONFIRM_EXPENSE,
    expense_button_id,
    read_expense_reserves,
    read_gap_reserve,
)
from app.application.waterfall_service import WaterfallService
from app.infrastructure.db.models import (
    allocation_plan_items,
    allocation_plans,
    audit_log,
    ledger_entries,
    raw_transactions,
    timeline_overrides,
)

pytestmark = pytest.mark.integration
RESTAURANT = 500_000


async def funded_restaurant(database):
    provider = Gateway()
    provider.accounts = [replace(account, balance_minor=0) for account in provider.accounts]
    sync, ids = await configure(database, provider)
    day = DAY + timedelta(days=1)
    await BudgetCommands(database, lambda: DAY).create_expense(
        "Ресторан", day, RESTAURANT, key=None
    )
    receipt_amount = 1_000_000
    provider.accounts = [
        replace(account, balance_minor=receipt_amount)
        if account.external_id == "gateway"
        else account
        for account in provider.accounts
    ]
    provider.transactions = [operation("receipt", receipt_amount, expense=None, income="gateway")]
    await sync.sync(DAY)
    receipt = await tx_id(database, "receipt")
    reviews = ReviewService(database)
    await reviews.confirm_income(receipt, idempotency_key="receipt-confirm")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="expense-plan")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        (expense,) = await repo.rows(timeline_overrides)
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == plan_id)
        reserve = next(item for item in items if item["reason"] == expense["event_key"])
        assert (reserve["priority_tier"], reserve["target_type"], reserve["amount_minor"]) == (
            "P0",
            "gap_reserve",
            RESTAURANT,
        )
        assert sum(item["amount_minor"] for item in items) == receipt_amount
    assert await waterfall.apply(plan_id, idempotency_key="fund-restaurant", force=True)
    return provider, sync, ids, day, plan, expense


async def test_scheduled_expense_lifecycle_reserves_and_reimburses(database):
    provider, sync, ids, day, plan, expense = await funded_restaurant(database)
    reviews = ReviewService(database)
    balances = {account.external_id: account.balance_minor for account in provider.accounts}
    names = {ids[name]: name for name in balances}
    for index, move in enumerate(plan["transfer_summary"]["transfers"]):
        source, target = names[move["account_from_id"]], names[move["account_to_id"]]
        amount = move["amount_minor"]
        balances[source] -= amount
        balances[target] += amount
        provider.transactions.append(
            operation(f"move-{index}", amount, expense=source, income=target)
        )
    balances["daily"] -= RESTAURANT
    provider.accounts = [
        replace(account, balance_minor=balances[account.external_id])
        for account in provider.accounts
    ]
    purchase = operation("restaurant", RESTAURANT, day=day)
    provider.transactions.append(purchase)
    await sync.sync(day)
    raw_id = await tx_id(database, "restaurant")
    event_key = expense["event_key"]
    reader = BudgetReadService(database, lambda: day)
    assert (await reader.plan())["planned_expenses"] == [
        {
            "date": day.isoformat(),
            "name": "Ресторан",
            "amount_minor": RESTAURANT,
            "reserved_minor": RESTAURANT,
        }
    ]
    async with database.transaction() as repo:
        assert (await read_expense_reserves(repo))[event_key] == RESTAURANT
        assert (await state(repo, ids["cafes"]))["spent_minor"] == 0
    assert (
        await reviews.confirm_scheduled_expense(
            raw_id,
            expense_button_id(expense),
            idempotency_key="restaurant-paid",
            actor_name="Анна",
        )
        == "Ресторан"
    )
    assert (await reader.plan())["planned_expenses"] == []
    with pytest.raises(AlreadyClassifiedError, match="Анна.*Ресторан"):
        await reviews.confirm_scheduled_expense(
            raw_id, expense_button_id(expense), idempotency_key="repeat-payment"
        )
    async with database.transaction() as repo:
        assert (await repo.get(timeline_overrides, event_key=event_key))["is_paid"]
        assert event_key not in await read_expense_reserves(repo)
        assert not await read_gap_reserve(repo, "2026-12")
        assert await net_reimbursement(repo) == RESTAURANT
        assert (await state(repo, ids["cafes"]))["spent_minor"] == 0
        postings = await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == raw_id)
        assert {
            (p["entry_type"], p["amount_minor"], p["projection_entry_type"]) for p in postings
        } == {
            ("adjustment", -RESTAURANT, "gap_reserve"),
            ("reimbursement_accrued", RESTAURANT, None),
        }
        balances = await audit_account_balances(repo, day)
        check = {item.account_id: item for item in balances.accounts}
        assert check[ids["gateway"]].difference_minor == 0
        assert check[ids["daily"]].difference_minor == 0

    provider.transactions[-1] = operation("restaurant", RESTAURANT + 10, day=day)
    await sync.sync(day)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == RESTAURANT + 10
        assert event_key not in await read_expense_reserves(repo)
        assert (await repo.get(timeline_overrides, event_key=event_key))["is_paid"]

    provider.transactions[-1] = operation("restaurant", RESTAURANT + 10, day=day, expense="gateway")
    await sync.sync(day)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert event_key not in await read_expense_reserves(repo)

    provider.transactions[-1] = operation("restaurant", RESTAURANT + 10, day=day, deleted=True)
    await sync.sync(day)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert (await read_expense_reserves(repo))[event_key] == RESTAURANT
        assert not (await repo.get(timeline_overrides, event_key=event_key))["is_paid"]


async def test_force_apply_cannot_fund_a_deleted_scheduled_expense(database):
    provider = Gateway()
    sync, _ = await configure(database, provider)
    budget = BudgetCommands(database, lambda: DAY)
    await budget.create_expense("Ресторан", DAY, RESTAURANT, key=None)
    provider.transactions = [operation("receipt", 1_000_000, expense=None, income="gateway")]
    await sync.sync(DAY)
    receipt = await tx_id(database, "receipt")
    await ReviewService(database).confirm_income(receipt, idempotency_key="receipt-confirm")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="expense-plan")
    async with database.transaction() as repo:
        (expense,) = await repo.rows(timeline_overrides)
    await budget.delete_expense(expense["event_key"])
    with pytest.raises(ValueError, match="Разовый расход изменился"):
        await waterfall.apply(plan_id, idempotency_key="force-apply", force=True)
    async with database.transaction() as repo:
        assert not await read_expense_reserves(repo)


@pytest.mark.parametrize("operation_name", ["mark_paid", "delete_expense"])
async def test_edit_then_release_funded_expense(database, operation_name):
    *_, expense = await funded_restaurant(database)
    key = expense["event_key"]
    commands = BudgetCommands(database, lambda: DAY)
    await commands.update_expense(key, {"amount_minor": 450_000})
    async with database.transaction() as repo:
        assert (await read_expense_reserves(repo))[key] == 450_000
    if operation_name == "mark_paid":
        await commands.edit_event(key, request_key="manual-restaurant-payment")
        await commands.edit_event(key, request_key="manual-restaurant-payment")
    else:
        await commands.delete_expense(key, request_key="delete-restaurant")
        await commands.delete_expense(key, request_key="delete-restaurant")
    async with database.transaction() as repo:
        assert key not in await read_expense_reserves(repo)
        assert not await read_gap_reserve(repo, "2026-12")
        assert await net_reimbursement(repo) == 0
        lines = await repo.rows(
            ledger_entries, ledger_entries.c.projection_entry_type == "gap_reserve"
        )
        assert sorted(line["amount_minor"] for line in lines) == [-450_000, -50_000]
        checks = (await audit_account_balances(repo, DAY)).accounts
        assert sum(check.components_minor.get("released_expense", 0) for check in checks) == (
            RESTAURANT if operation_name == "delete_expense" else 50_000
        )


@pytest.mark.usefixtures("api_configured")
async def test_expense_api_can_patch_delete_and_protect_paid(api_client, database):  # noqa: F811
    path = "/api/timeline/expenses"
    original = {"name": "Ресторан", "date": TODAY.isoformat(), "amount_minor": RESTAURANT}
    assert (await api_client.post(path, json=original)).status_code == 201
    async with database.transaction() as repo:
        (expense,) = await repo.rows(timeline_overrides)
    key = expense["event_key"]
    update = {
        "name": "Ужин",
        "date": (TODAY + timedelta(days=1)).isoformat(),
        "amount_minor": 450_000,
    }
    headers = {"Idempotency-Key": "restaurant-edit"}
    assert (
        await api_client.patch(f"{path}/{key}", json=update, headers=headers)
    ).status_code == 200
    assert (
        await api_client.patch(f"{path}/{key}", json=update, headers=headers)
    ).status_code == 200
    assert (
        await api_client.patch(f"{path}/{key}", json={"name": "Другое"}, headers=headers)
    ).status_code == 409
    assert (await api_client.patch(f"{path}/{key}", json={"date": None})).status_code == 422
    assert (await api_client.patch(f"{path}/{key}", json={"amount_minor": -1})).status_code == 422
    async with database.transaction() as repo:
        saved = await repo.get(timeline_overrides, event_key=key)
        assert saved["title"] == "Ужин"
        assert saved["amount_minor"] == 450_000
        assert saved["scheduled_date"].isoformat() == update["date"]
    assert (await api_client.delete(f"{path}/{key}")).status_code == 204
    assert (await api_client.delete(f"{path}/{key}")).status_code == 404

    assert (await api_client.post(path, json=original)).status_code == 201
    async with database.transaction() as repo:
        (expense,) = await repo.rows(timeline_overrides)
    key = expense["event_key"]
    assert (await api_client.post(f"/api/timeline/events/{key}/mark-paid")).status_code == 200
    assert (await api_client.patch(f"{path}/{key}", json=update)).status_code == 409
    assert (await api_client.delete(f"{path}/{key}")).status_code == 409


async def test_scheduled_expense_confirmation_through_review_card(database, telegram_runtime):  # noqa: F811
    application, transport, provider, driver = telegram_runtime
    day = application.today()
    await BudgetCommands(database, lambda: day).create_expense(
        "Ресторан", day, RESTAURANT, key=None
    )
    provider.items = [transaction("dinner", day, RESTAURANT)]
    await driver.message(OWNER, "/sync")
    await application.dispatch_pending()
    message_id, keyboard = card(transport, "Списание · 5 000 ₽")
    choice = next(button for button in buttons(keyboard) if button.label.startswith("📅 По плану:"))
    assert choice.label == "📅 По плану: Ресторан (5 000 ₽)"
    await driver.callback(OWNER, message_id, choice.callback)
    assert (OWNER, message_id) not in transport.messages
    raw_id = await tx_id(database, "dinner")
    async with database.transaction() as repo:
        assert (await repo.get(raw_transactions, id=raw_id))["review_status"] == "confirmed"
        (expense,) = await repo.rows(timeline_overrides)
        event = await repo.get(
            audit_log,
            entity_type="raw_transaction",
            entity_id=str(raw_id),
            action=CONFIRM_EXPENSE,
        )
        assert event["after_state"]["event_key"] == expense["event_key"]
        assert expense["is_paid"]
        assert await net_reimbursement(repo) == RESTAURANT
