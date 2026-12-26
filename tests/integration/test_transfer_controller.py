import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import delete
from test_application_services import DAY, Gateway, configure, operation, tx_id

from app.application.budget_commands import BudgetCommands
from app.application.budget_service import audit_account_balances, budget_data
from app.application.ledger_store import (
    audit,
    ensure_states,
    month_of,
    net_reimbursement,
    write_postings,
)
from app.application.reimbursement_matches import observed_transfer_ids
from app.application.review_service import ReviewService
from app.application.transfer_controller import (
    TransferController,
    read_account_adjustments,
    scan_transfers,
)
from app.application.waterfall_service import WaterfallService
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plans,
    audit_log,
    ledger_entries,
    one_off_goals,
    raw_transactions,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("delta", [-1, 12_345])
async def test_forced_plan_reconciles_the_actual_amount_once(database, delta):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [operation("receipt", 1_000_000, expense=None, income="gateway")]
    await sync.sync(DAY)
    receipt = await tx_id(database, "receipt")
    await ReviewService(database).confirm_income(receipt, idempotency_key="confirm")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="plan")
    assert await waterfall.apply(plan_id, idempotency_key="apply", force=True)
    controller = TransferController(database)
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        application = await repo.get(audit_log, idempotency_key="apply")
        moves = plan["basis"]["expected_transfers"]
        assert moves == application["after_state"]["expected_transfers"]
        assert plan["basis"]["needs_transfer_verification"]
        assert len(moves) >= 2
        await repo.lock_sync()
        await scan_transfers(repo, DAY, now=plan["applied_at"] + timedelta(minutes=31))
    reminders = await controller.alerts(DAY)
    assert len(reminders) == len(moves)
    assert {alert.kind for alert in reminders} == {"missing"}
    async with database.transaction() as repo:
        await repo.lock_sync()
        await scan_transfers(repo, DAY, now=plan["applied_at"] + timedelta(minutes=32))
    assert await controller.alerts(DAY) == reminders

    by_id = {ids[name]: name for name in ("gateway", "daily", "savings")}
    for index, move in enumerate(moves):
        provider.transactions.append(
            operation(
                f"move-{index}",
                move["amount_minor"] + (delta if index == 0 else 0),
                expense=by_id[move["account_from_id"]],
                income=by_id[move["account_to_id"]],
            )
        )
    await sync.sync(DAY)
    (alert,) = await controller.alerts(DAY)
    assert alert.kind == "mismatch"
    assert alert.tx_id == await tx_id(database, "move-0")
    assert alert.actual_minor - alert.expected_minor == delta
    await sync.sync(DAY)
    assert await controller.alerts(DAY) == (alert,)
    await controller.accept(alert.id, DAY)
    assert await controller.alerts(DAY) == ()
    with pytest.raises(ValueError):
        await controller.accept(alert.id, DAY)
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        assert not plan["basis"]["needs_transfer_verification"]
        assert alert.tx_id in await observed_transfer_ids(repo)
        assert await read_account_adjustments(repo) == {
            moves[0]["account_from_id"]: -delta,
            moves[0]["account_to_id"]: delta,
        }
        corrections = await repo.rows(ledger_entries, ledger_entries.c.entry_type == "adjustment")
        assert len(corrections) == 2
        assert sum(row["amount_minor"] for row in corrections) == 0


async def test_accept_reverse_netting_leaves_only_the_unpaid_reimbursement(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [
        operation("receipt", 1_000_000, expense=None, income="daily"),
        operation("fund-purchase", 60_000),
    ]
    await sync.sync(DAY)
    review = ReviewService(database)
    receipt = await tx_id(database, "receipt")
    await review.confirm_income(receipt, idempotency_key="income")
    await review.confirm(
        await tx_id(database, "fund-purchase"), {ids["fund"]: 60_000}, idempotency_key="fund"
    )
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="plan")
    assert await waterfall.apply(plan_id, idempotency_key="apply", force=True)
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        (movement,) = [
            move for move in plan["basis"]["expected_transfers"] if move["reimbursement_netted"]
        ]
    provider.transactions.append(
        operation("netting", movement["amount_minor"] + 1, expense="daily", income="gateway")
    )
    await sync.sync(DAY)
    controller = TransferController(database)
    (alert,) = await controller.alerts(DAY)
    await controller.accept(alert.id, DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 1
        assert await read_account_adjustments(repo) == {}


async def test_empty_fund_purchase_keeps_the_daily_card_and_gateway_balanced(database):
    purchase = 120_000
    allocated = 150_000
    provider = Gateway()
    provider.accounts = [
        replace(account, balance_minor=allocated if account.external_id == "daily" else 0)
        for account in provider.accounts
    ]
    sync, ids = await configure(database, provider)
    async with database.transaction() as repo:
        await ensure_states(repo, [month_of(DAY)])
        audit_id = await audit(
            repo,
            actor="user",
            entity_type="envelope",
            entity_id=ids["groceries"],
            action="allocate",
        )
        await write_postings(
            repo,
            [Posting("allocation", allocated, ids["groceries"])],
            audit_id=audit_id,
            day=DAY,
        )

    provider.accounts = [
        replace(account, balance_minor=allocated - purchase)
        if account.external_id == "daily"
        else account
        for account in provider.accounts
    ]
    provider.transactions = [operation("fund-purchase", purchase)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "fund-purchase"), {ids["fund"]: purchase}, idempotency_key="purchase"
    )

    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == purchase
        balance_audit = await audit_account_balances(repo, DAY)
    by_id = {account.account_id: account for account in balance_audit.accounts}
    for name in ("daily", "gateway"):
        assert by_id[ids[name]].status == "reimbursement_pending"
        assert by_id[ids[name]].difference_minor == 0


async def test_daily_balance_excludes_rollover_from_the_previous_period(database):
    provider = Gateway()
    _, ids = await configure(database, provider)
    async with database.transaction() as repo:
        await ensure_states(repo, [month_of(DAY)])
        await repo.update(accounts, accounts.c.id == ids["daily"], current_balance_minor=2_500_010)
        audit_id = await audit(
            repo, actor="user", entity_type="envelope", entity_id=ids["groceries"], action="test"
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 2_500_000, ids["groceries"]),
                Posting(
                    "adjustment", -28_196, ids["groceries"], projection_entry_type="rollover_in"
                ),
            ],
            audit_id=audit_id,
            day=DAY,
        )
        plan = await budget_data(repo, month_of(DAY), DAY, configuration=True)
    daily = next(
        account["balance_audit"] for account in plan["accounts"] if account["id"] == ids["daily"]
    )
    assert daily["components_minor"] == {"daily": 2_500_000}
    assert (daily["budget_minor"], daily["difference_minor"], daily["status"]) == (
        2_500_000,
        10,
        "balanced",
    )
    groceries = next(item for item in plan["envelopes"] if item["id"] == ids["groceries"])
    assert groceries["available_minor"] == 2_500_000


async def test_mandatory_purchase_from_daily_card_balances_both_accounts(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    async with database.transaction() as repo:
        await ensure_states(repo, [month_of(DAY)])
        audit_id = await audit(
            repo,
            actor="user",
            entity_type="envelope",
            entity_id=ids["mandatory"],
            action="allocate",
        )
        await write_postings(
            repo,
            [
                Posting("allocation", 100_000, ids["mandatory"]),
                Posting("allocation", 150_000, ids["groceries"]),
            ],
            audit_id=audit_id,
            day=DAY,
        )

    def set_bank_activity(purchase):
        balances = {"daily": 150_000 - purchase, "gateway": 100_000}
        provider.accounts = [
            replace(account, balance_minor=balances.get(account.external_id, 0))
            for account in provider.accounts
        ]
        provider.transactions = [operation("bill-from-daily", purchase)]

    set_bank_activity(40_000)
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "bill-from-daily"),
        {ids["mandatory"]: 40_000},
        idempotency_key="bill-from-daily",
    )
    for purchase in (40_000, 41_000):
        set_bank_activity(purchase)
        await sync.sync(DAY)
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == purchase
            result = await audit_account_balances(repo, DAY)
        by_id = {account.account_id: account for account in result.accounts}
        assert by_id[ids["daily"]].components_minor == {
            "daily": 150_000,
            "reimbursement": -purchase,
        }
        assert by_id[ids["gateway"]].components_minor == {
            "mandatory": 100_000 - purchase,
            "goals": 0,
            "funds": 0,
            "reimbursement": purchase,
        }
        for label in ("daily", "gateway"):
            account = by_id[ids[label]]
            assert (account.status, account.difference_minor) == ("reimbursement_pending", 0)


@pytest.mark.parametrize("close_by", ["refund", "transfer"])
async def test_daily_purchase_from_gateway_keeps_both_accounts_balanced(database, close_by):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    async with database.transaction() as repo:
        await ensure_states(repo, [month_of(DAY)])
        audit_id = await audit(
            repo,
            actor="user",
            entity_type="envelope",
            entity_id=ids["groceries"],
            action="allocate",
        )
        await write_postings(
            repo,
            (
                Posting("allocation", 100_000, ids["mandatory"]),
                Posting("allocation", 100_000, ids["groceries"]),
            ),
            audit_id=audit_id,
            day=DAY,
        )

    def bank(daily, gateway):
        balances = {"daily": daily, "gateway": gateway}
        provider.accounts = [
            replace(account, balance_minor=balances.get(account.external_id, 0))
            for account in provider.accounts
        ]

    async def verify(expected_net, expected_hint):
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == expected_net
            audit_view = await audit_account_balances(repo, DAY)
        by_id = {item.account_id: item for item in audit_view.accounts}
        assert all(by_id[ids[name]].difference_minor == 0 for name in ("daily", "gateway"))
        assert by_id[ids["daily"]].hint == expected_hint
        assert by_id[ids["gateway"]].hint == ("520 ₽ временно на карте" if expected_net else None)

    bank(100_000, 48_000)
    provider.transactions = [operation("daily-from-gateway", 52_000, expense="gateway")]
    await sync.sync(DAY)
    review = ReviewService(database)
    await review.confirm(
        await tx_id(database, "daily-from-gateway"),
        {ids["groceries"]: 52_000},
        idempotency_key="daily-from-gateway",
    )
    provider.transactions[0] = operation(
        "daily-from-gateway", 52_000, expense="gateway", comment="updated"
    )
    await sync.sync(DAY)
    await verify(
        -52_000,
        "Эти деньги относятся к Шлюзу или целям. Переведите на Шлюз, "
        "оплатите ими покупку по цели с Карты или оставьте — зачтутся при следующем пополнении.",
    )

    async with database.transaction() as repo:
        await repo.update(accounts, accounts.c.id == ids["daily"], current_balance_minor=102_000)
        balance = await audit_account_balances(repo, DAY)
        daily_check = next(item for item in balance.accounts if item.account_id == ids["daily"])
        assert daily_check.status == "discrepancy"
        assert "520 ₽ осталось на карте" in daily_check.hint
    if close_by == "refund":
        bank(100_000, 100_000)
        provider.transactions.append(operation("refund", 52_000, expense=None, income="gateway"))
        await sync.sync(DAY)
        await review.confirm(
            await tx_id(database, "refund"),
            {ids["groceries"]: 52_000},
            action="refund",
            idempotency_key="daily-refund",
        )
    else:
        bank(48_000, 100_000)
        provider.transactions.append(operation("repay", 52_000, expense="daily", income="gateway"))
        await sync.sync(DAY)
        await TransferController(database).verify(DAY)
    await verify(0, None)


async def test_balance_audit_counts_unreserved_paid_bill_and_explains_differences(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    balances = {"gateway": 75_100, "daily": 500}
    provider.accounts = [
        replace(account, balance_minor=balances.get(account.external_id, 0))
        for account in provider.accounts
    ]
    provider.transactions = [operation("bill", 24_900, expense="gateway")]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        await ensure_states(repo, [month_of(DAY)])
        audit_id = await audit(
            repo, actor="user", entity_type="envelope", entity_id=ids["fund"], action="allocate"
        )
        await write_postings(
            repo, (Posting("allocation", 100_000, ids["fund"]),), audit_id=audit_id, day=DAY
        )
        result = await audit_account_balances(repo, DAY)
        gateway = next(item for item in result.accounts if item.account_id == ids["gateway"])
        assert gateway.status == "pending_review" and "Разберите операции" in gateway.hint
    await ReviewService(database).confirm(
        await tx_id(database, "bill"), {ids["mandatory"]: 24_900}, idempotency_key="bill"
    )
    async with database.transaction() as repo:
        result = await audit_account_balances(repo, DAY)
        by_id = {item.account_id: item for item in result.accounts}
        assert by_id[ids["gateway"]].budget_minor == 75_100
        assert by_id[ids["gateway"]].status == "balanced"
        breakdown = by_id[ids["gateway"]].breakdown()
        assert all(line["label"] != "Обязательные счета" for line in breakdown)
        unreserved = next(line for line in breakdown if line["amount_minor"] == -24_900)
        assert unreserved["label"] == "Оплачено без резерва"
        assert unreserved["detail"].endswith(" · с дохода")
        assert by_id[ids["daily"]].difference_minor == 500
        assert by_id[ids["daily"]].status == "balanced"
        await repo.update(accounts, accounts.c.id == ids["daily"], current_balance_minor=52_000)
        await repo.update(accounts, accounts.c.id == ids["gateway"], current_balance_minor=23_100)
        result = await audit_account_balances(repo, DAY)
        by_id = {item.account_id: item for item in result.accounts}
        assert by_id[ids["daily"]].hint.startswith("На Карте и Шлюзе разница")
        assert by_id[ids["gateway"]].hint.startswith("На Карте и Шлюзе разница")


async def test_transfer_outside_plan_can_be_settled_or_dismissed(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [operation("fund-purchase", 2_500)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "fund-purchase"), {ids["fund"]: 2_500}, idempotency_key="purchase"
    )
    provider.transactions.extend(
        (
            operation("fund-repayment", 3_000, expense="gateway", income="daily"),
            operation("unrelated", 300, expense="daily", income="savings"),
        )
    )
    await sync.sync(DAY)
    controller = TransferController(database)
    alerts = await controller.alerts(DAY)
    assert len(alerts) == 2
    refund = next(alert for alert in alerts if alert.can_settle)
    assert refund.pending_minor == 2_500
    other = next(alert for alert in alerts if alert.id != refund.id)
    assert {alert.kind for alert in alerts} == {"unexpected"}
    async with database.transaction() as repo:
        for alert in alerts:
            assert (await repo.get(raw_transactions, id=alert.tx_id))["review_status"] == "ignored"
    assert await controller.settle(refund.id, DAY) == 2_500
    await controller.dismiss(other.id, DAY)
    await sync.sync(DAY)
    assert await controller.alerts(DAY) == ()
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0


@pytest.mark.parametrize("shared_gateway", [True, False])
async def test_exact_card_return_is_settled_once_without_alert(database, shared_gateway):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    if not shared_gateway:
        async with database.transaction() as repo:
            await repo.session.execute(
                delete(account_role_bindings).where(
                    account_role_bindings.c.account_id == ids["gateway"],
                    account_role_bindings.c.role == "sinking_funds",
                )
            )
    provider.transactions = [operation("fund-purchase", 24_900)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "fund-purchase"), {ids["fund"]: 24_900}, idempotency_key="purchase"
    )
    provider.transactions.append(
        operation("return-to-card", 24_900, expense="gateway", income="daily")
    )
    transfer_controller = TransferController(database)
    for _ in range(2):
        await asyncio.gather(sync.sync(DAY), transfer_controller.verify(DAY))
        assert await transfer_controller.alerts(DAY) == ()
    transfer_id = await tx_id(database, "return-to-card")
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        rows = await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == transfer_id)
        assert [(row["entry_type"], row["amount_minor"]) for row in rows] == [
            ("reimbursement_settled", -24_900)
        ]


@pytest.mark.parametrize(("reimbursable", "hold"), [(True, False), (False, False), (True, True)])
async def test_pending_charge_defers_card_return_until_review(database, reimbursable, hold):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    review = ReviewService(database)
    controller = TransferController(database)
    provider.transactions = [operation("existing-fund-purchase", 750_000, comment="fund")]
    await sync.sync(DAY)
    await review.confirm(
        await tx_id(database, "existing-fund-purchase"),
        {ids["fund"]: 750_000},
        idempotency_key="existing-purchase",
    )
    provider.transactions.extend(
        (
            operation("pending-charge", 750_000, comment="Клиника", hold=hold),
            operation("card-return", 750_000, expense="gateway", income="daily"),
        )
    )
    await sync.sync(DAY)
    assert await controller.alerts(DAY) == ()
    transfer_id = await tx_id(database, "card-return")
    purchase_id = await tx_id(database, "pending-charge")
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 750_000
        assert not await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == transfer_id)

    await review.confirm(
        purchase_id,
        {ids["mandatory" if reimbursable else "groceries"]: 750_000},
        idempotency_key="new",
    )
    await controller.verify(DAY)
    if hold:
        assert await controller.alerts(DAY) == ()
        async with database.transaction() as repo:
            assert not await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == transfer_id)
        provider.transactions[1] = operation("pending-charge", 750_000, comment="Клиника")
        await sync.sync(DAY)
    await controller.verify(DAY)
    alerts = await controller.alerts(DAY)
    assert len(alerts) == (0 if reimbursable else 1)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 750_000
        records = await repo.rows(
            audit_log,
            audit_log.c.entity_type == "raw_transaction",
            audit_log.c.entity_id == str(transfer_id),
            audit_log.c.action == "confirm_reimbursement",
        )
        assert [item["after_state"].get("expense_raw_tx_id") for item in records] == (
            [purchase_id] if reimbursable else []
        )


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("purchase_state", ["pending_hold", "confirmed_hold", "confirmed"])
async def test_goal_purchase_return_settles_with_negative_net(database, manual, purchase_state):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    review = ReviewService(database)
    controller = TransferController(database)
    async with database.transaction() as repo:
        goal = await repo.insert(
            one_off_goals,
            slug="gift",
            name="Подарки",
            target_month=month_of(DAY),
            target_amount_minor=1_000_000,
            status="funded",
        )
        await ensure_states(repo, [month_of(DAY)])
        audit_id = await audit(
            repo, actor="user", entity_type="one_off_goal", entity_id=goal["id"], action="fund"
        )
        await write_postings(
            repo,
            (Posting("allocation", 1_000_000, goal_id=goal["id"]),),
            audit_id=audit_id,
            day=DAY,
        )
    provider.accounts = [
        replace(account, balance_minor=1_000_000 if account.external_id == "gateway" else 325_000)
        if account.external_id in {"gateway", "daily"}
        else account
        for account in provider.accounts
    ]
    provider.transactions = [operation("gift-contribution", 325_000, expense=None, income="daily")]
    await sync.sync(DAY)
    await review.confirm(
        await tx_id(database, "gift-contribution"),
        {},
        action="refund",
        goal_parts={goal["id"]: 325_000},
        idempotency_key="gift-contribution",
    )
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == -325_000

    provider.accounts = [
        replace(account, balance_minor=977_300) if account.external_id == "gateway" else account
        for account in provider.accounts
    ]
    purchase = operation("held-gift", 22_700, hold=purchase_state != "confirmed")
    transfer = operation("gift-reimbursement", 22_700, expense="gateway", income="daily")
    provider.transactions.append(purchase)
    if purchase_state == "pending_hold":
        provider.transactions.append(transfer)
    await sync.sync(DAY)
    purchase_id = await tx_id(database, "held-gift")
    await review.confirm(
        purchase_id, {}, goal_parts={goal["id"]: 22_700}, idempotency_key="buy-gift"
    )
    if purchase_state != "pending_hold":
        provider.transactions.append(transfer)
        await sync.sync(DAY)
    transfer_id = await tx_id(database, "gift-reimbursement")
    await controller.verify(DAY)
    assert await controller.alerts(DAY) == ()
    if purchase_state != "confirmed":
        if manual:
            assert await review.confirm_reimbursement(transfer_id, idempotency_key="ack") == 0
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == -302_300
            assert not await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == transfer_id)
        if manual:
            async with database.transaction() as repo:
                await repo.update(
                    raw_transactions, raw_transactions.c.id == purchase_id, is_hold=False
                )
            assert await review.confirm_reimbursement(transfer_id, idempotency_key="ack") == 22_700
        else:
            provider.transactions[1] = operation("held-gift", 22_700)
            await sync.sync(DAY)
    await controller.verify(DAY)
    await controller.verify(DAY)
    assert await controller.alerts(DAY) == ()
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == -325_000
        rows = await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == transfer_id)
        assert [(row["entry_type"], row["amount_minor"]) for row in rows] == [
            ("reimbursement_settled", -22_700)
        ]
        decision = await repo.get(audit_log, id=rows[0]["audit_log_id"])
        assert decision["after_state"]["expense_raw_tx_id"] == purchase_id
        checks = await audit_account_balances(repo, DAY)
        assert {
            check.account_id: check.difference_minor
            for check in checks.accounts
            if check.account_id in {ids["gateway"], ids["daily"]}
        } == {ids["gateway"]: 0, ids["daily"]: 0}


@pytest.mark.parametrize("manual", [False, True])
async def test_partial_card_to_gateway_preserves_direction_on_revision(database, manual):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    review = ReviewService(database)
    provider.transactions = [operation("contribution", 325_000, expense=None, income="daily")]
    await sync.sync(DAY)
    await review.confirm(
        await tx_id(database, "contribution"),
        {ids["fund"]: 325_000},
        action="refund",
        idempotency_key="refund",
    )
    provider.transactions.append(operation("partial", 52_000, expense="daily", income="gateway"))
    if manual:
        provider.transactions.append(operation("other", 52_000, expense="daily", income="gateway"))
    await sync.sync(DAY)
    transfer_id = await tx_id(database, "partial")
    if manual:
        controller = TransferController(database)
        alert = next(item for item in await controller.alerts(DAY) if item.tx_id == transfer_id)
        assert alert.direction == "card_to_gateway"
        other = next(item for item in await controller.alerts(DAY) if item.tx_id != transfer_id)
        await controller.dismiss(other.id, DAY)
        assert await controller.settle(alert.id, DAY) == 52_000
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == -273_000
    provider.transactions[1] = operation("partial", 51_000, expense="daily", income="gateway")
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == -274_000


async def test_two_equal_transfers_do_not_claim_one_confirmed_purchase(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [operation("purchase", 22_700)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "purchase"), {ids["fund"]: 22_700}, idempotency_key="purchase"
    )
    provider.transactions.extend(
        operation(name, 22_700, expense="gateway", income="daily") for name in ("first", "second")
    )
    await sync.sync(DAY)
    controller = TransferController(database)
    await controller.verify(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 22_700
    assert len(await controller.alerts(DAY)) == 2


@pytest.mark.parametrize("legacy", [False, True])
async def test_exact_transit_chain_is_claimed_after_force_apply(database, legacy):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [
        operation("old-route", 1_000_000, expense="gateway", income="ignored"),
        operation("receipt", 1_000_000, expense=None, income="gateway"),
    ]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        await repo.insert(
            account_role_bindings, account_id=ids["ignored"], role="daily_card", is_primary=False
        )
        await repo.update(accounts, accounts.c.id == ids["ignored"], title="Transit")
    receipt = await tx_id(database, "receipt")
    await ReviewService(database).confirm_income(receipt, idempotency_key="confirm")
    service = WaterfallService(database)
    plan_id = await service.propose([receipt], as_of=DAY, idempotency_key="propose")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
    by_id = {ids[name]: name for name in ("gateway", "daily", "savings")}
    moves = plan["transfer_summary"]["transfers"]
    if legacy:
        move = moves[1]
        provider.transactions.append(
            operation(
                "legacy-exact",
                move["amount_minor"],
                expense=by_id[move["account_from_id"]],
                income=by_id[move["account_to_id"]],
            )
        )
        await sync.sync(DAY)
    await service.apply(plan_id, idempotency_key="force-apply", force=True)
    if legacy:
        async with database.transaction() as repo:
            await repo.update(
                allocation_plans, allocation_plans.c.id == plan_id, basis=plan["basis"]
            )
    for index, move in enumerate(moves):
        origin = by_id[move["account_from_id"]]
        destination = by_id[move["account_to_id"]]
        amount = move["amount_minor"]
        if index == 0:
            provider.transactions.extend(
                (
                    operation("route-2", amount, expense=origin, income="ignored"),
                    operation("route-1", amount, expense="ignored", income=destination),
                )
            )
        elif not (legacy and index == 1):
            provider.transactions.append(
                operation(f"direct-{index}", amount, expense=origin, income=destination)
            )
    await sync.sync(DAY)
    assert await TransferController(database).alerts(DAY) == ()
    async with database.transaction() as repo:
        applied = await repo.get(allocation_plans, id=plan_id)
        assert not applied["basis"]["needs_transfer_verification"]
        route_ids = [await tx_id(database, operation) for operation in ("route-2", "route-1")]
        assert route_ids[0] > route_ids[1]
        assert applied["basis"]["verified_transfers"]["0"] == route_ids
        if legacy:
            direct = await tx_id(database, "legacy-exact")
            assert applied["basis"]["verified_transfers"]["1"] == [direct]


async def test_last_review_undo_respects_actor_and_reimport(database):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [operation("undo", 24000)]
    await sync.sync(DAY)
    raw_id = await tx_id(database, "undo")
    service = ReviewService(database)
    await service.confirm(raw_id, {ids["fund"]: 24000}, actor_user_id=1, idempotency_key="undo-me")
    async with database.transaction() as repo:
        decision = await repo.get(audit_log, idempotency_key="undo-me")
    with pytest.raises(ValueError):
        await service.undo_last(raw_id, decision["id"], 2)
    await service.undo_last(raw_id, decision["id"], 1)
    with pytest.raises(ValueError):
        await service.undo_last(raw_id, decision["id"], 1)
    provider.transactions = [operation("undo", 24000, comment="updated")]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert (await repo.get(raw_transactions, id=raw_id))["review_status"] == "pending_review"


@pytest.mark.parametrize("count", [1, 2])
async def test_midnight_and_manual_purchase_choice(database, count):
    provider = Gateway()
    sync, ids = await configure(database, provider)
    provider.transactions = [operation(f"same-{index}", 22000) for index in range(count)]
    await sync.sync(DAY)
    review = ReviewService(database)
    for index in range(count):
        await review.confirm(
            await tx_id(database, f"same-{index}"),
            {ids["fund"]: 22000},
            idempotency_key=f"p-{index}",
        )
    tomorrow = DAY + timedelta(days=1)
    provider.transactions.insert(
        0, operation("next-day", 22000, expense="gateway", income="daily", day=tomorrow)
    )
    await sync.sync(tomorrow)
    transfer = await tx_id(database, "next-day")
    if count == 2:
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == 44000
            data = await budget_data(repo, month_of(tomorrow), tomorrow, configuration=True)
            assert len(data["reimbursement_transfers"][0]["purchases"]) == 2
        purchase = await tx_id(database, "same-1")
        command = BudgetCommands(database, lambda: tomorrow)
        assert await command.settle_reimbursement(transfer, expense_raw_tx_id=purchase) == 22000
    await sync.sync(tomorrow)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == (count - 1) * 22000
        decisions = await repo.rows(
            audit_log,
            audit_log.c.action == "confirm_reimbursement",
            audit_log.c.entity_id == str(transfer),
        )
        assert len(decisions) == 1
        if count == 2:
            assert decisions[0]["after_state"]["expense_raw_tx_id"] == purchase
