import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.application.ledger_store import audit, ensure_states, net_reimbursement, write_postings
from app.application.month_close_service import MonthCloseService
from app.application.ports import AccountSnapshot, TransactionPage, TransactionSnapshot
from app.application.review_service import ReviewService
from app.application.sync_service import SyncService
from app.application.waterfall_service import (
    WaterfallService,
    _plan_transfer_matches,
    _reimbursement_in_flight,
)
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    classification_events,
    envelope_period_state,
    envelopes,
    income_sources,
    ledger_entries,
    raw_transaction_revisions,
    raw_transactions,
    sync_state,
    system_tx_rules,
)
from app.infrastructure.db.seed import _envelopes
from app.worker import run_sync

pytestmark = pytest.mark.integration
DAY = date(2026, 12, 2)


async def test_health_reserves_worst_case_and_sweeps_unused_money(database):
    provider = Gateway()
    sync, _ = await configure(database, provider)
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.is_active.is_(True), is_active=False)
        health = await repo.insert(
            envelopes, **next(row for row in _envelopes() if row["slug"] == "health_fixed")
        )
    assert health["monthly_plan_minor"] == 600_000
    provider.transactions = [operation("income", 600_000, expense=None, income="gateway")]
    await sync.sync(DAY)
    receipt = await tx_id(database, "income")
    review = ReviewService(database)
    await review.confirm_income(receipt, idempotency_key="health-income")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="health-plan")
    assert await waterfall.apply(plan_id, idempotency_key="health-apply", force=True)
    async with database.transaction() as repo:
        state = await repo.get(
            envelope_period_state, envelope_id=health["id"], year_month="2026-12"
        )
        assert state["allocated_minor"] == state["plan_snapshot_minor"] == 600_000
    provider.transactions.append(operation("two-health-payments", 420_000, expense="gateway"))
    await sync.sync(DAY)
    await review.confirm(
        await tx_id(database, "two-health-payments"),
        {health["id"]: 420_000},
        idempotency_key="health-expense",
    )
    await MonthCloseService(database).close(
        "2026-12", as_of=date(2027, 1, 1), idempotency_key="health-close"
    )
    async with database.transaction() as repo:
        swept = await repo.rows(ledger_entries, ledger_entries.c.entry_type == "savings_in")
        assert [(row["amount_minor"], row["note"]) for row in swept] == [(180_000, "gateway")]


class Gateway:
    def __init__(self):
        self.accounts = [
            AccountSnapshot(key, key, None, "card", "RUB", balance, False, True, {"id": key})
            for key, balance in (("gateway", 650_050), ("daily", 0), ("savings", 0), ("ignored", 0))
        ]
        self.transactions: list[TransactionSnapshot] = []
        self.requested = None
        self.break_pagination = False

    async def list_accounts(self):
        return self.accounts

    async def list_categories(self):
        return {"example": "Example"}

    async def list_transactions(self, start, end, cursor=None):
        self.requested = (start, end)
        if self.break_pagination:
            if cursor:
                raise RuntimeError("Provider unavailable")
            return TransactionPage((), "next")
        return TransactionPage(
            tuple(tx for tx in self.transactions if start <= tx.tx_date <= end), None
        )


def operation(
    key,
    amount,
    *,
    expense="daily",
    income=None,
    hold=False,
    day=DAY,
    comment=None,
    deleted=False,
):
    raw = {
        "id": key,
        "amount_minor": amount,
        "from": expense,
        "to": income,
        "hold": hold,
        "comment": comment,
        "deleted": deleted,
    }
    return TransactionSnapshot(
        key,
        day,
        expense,
        amount if expense else 0,
        income,
        amount if income else 0,
        None if comment else "Merchant",
        None,
        comment,
        hold,
        deleted,
        raw,
    )


async def configure(database, gateway):
    sync = SyncService(database, gateway)
    await sync.backfill(date(2026, 1, 1), DAY)
    ids = {}
    async with database.transaction() as repo:
        for account in await repo.rows(accounts):
            name = account["zenmoney_account_id"]
            ids[name] = account["id"]
            roles = {
                "gateway": ("gateway", "sinking_funds"),
                "daily": ("daily_card",),
                "savings": ("savings",),
                "ignored": ("ignored",),
            }
            for role in roles[name]:
                await repo.insert(
                    account_role_bindings,
                    account_id=account["id"],
                    role=role,
                    is_primary=role != "ignored",
                )
        for slug, layer, role, plan, control, rollover, due_day in (
            ("mandatory", "mandatory", "gateway", 20_000, "by_date", False, 10),
            ("groceries", "daily", "daily_card", 100_000, "monthly", False, None),
            ("cafes", "daily", "daily_card", 60_000, "monthly", False, None),
            ("fund", "sinking_fund", "sinking_funds", 50_000, "accumulating", True, None),
        ):
            definition = await repo.insert(
                envelopes,
                slug=slug,
                name=slug,
                layer=layer,
                account_role=role,
                monthly_plan_minor=plan,
                priority=10,
                control_mode=control,
                rollover=rollover,
                due_day=due_day,
            )
            ids[slug] = definition["id"]
        await repo.insert(
            income_sources,
            name="Salary",
            slug="salary",
            expected_day=18,
            expected_amount_minor=1_000_000,
        )
    return sync, ids


async def tx_id(database, key):
    async with database.transaction() as repo:
        return (await repo.get(raw_transactions, zenmoney_tx_id=key))["id"]


async def state(repo, envelope, month="2026-12"):
    return await repo.get(envelope_period_state, year_month=month, envelope_id=envelope)


async def test_concurrent_split_hold_revision_refund_and_missing(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [operation("purchase", 45_000, hold=True)]
    assert (await sync.sync(DAY)).inserted == 1
    operation_id = await tx_id(database, "purchase")
    service = ReviewService(database)

    with pytest.raises(ValueError, match="sum exactly"):
        await service.confirm(operation_id, {ids["fund"]: 100}, idempotency_key="invalid")
    async with database.transaction() as repo:
        assert await repo.get(audit_log, idempotency_key="invalid") is None
        assert not await repo.rows(ledger_entries)

    parts = {ids["fund"]: 30_000, ids["groceries"]: 15_000}
    replies = await asyncio.gather(
        *(service.confirm(operation_id, parts, idempotency_key="confirm-held") for _ in range(2))
    )
    assert sorted(replies) == [False, True]
    gateway.transactions = [
        operation("purchase", 46_200),
        operation("return", 2_000, expense=None, income="daily"),
    ]
    update = await sync.sync(DAY)
    assert (update.inserted, update.revised) == (1, 1)
    async with database.transaction() as repo:
        purchase = await repo.get(raw_transactions, id=operation_id)
        assert purchase["tx_timestamp"] is None and not purchase["is_hold"]
        assert purchase["review_status"] == "split"
        assert (await state(repo, ids["fund"]))["spent_minor"] == 30_800
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 15_400
        assert await net_reimbursement(repo) == 30_800
        adjustments = await repo.rows(ledger_entries, ledger_entries.c.entry_type == "adjustment")
        assert sorted(row["amount_minor"] for row in adjustments) == [400, 800, 800]
        assert (
            len(
                await repo.rows(
                    raw_transaction_revisions,
                    raw_transaction_revisions.c.raw_tx_id == operation_id,
                )
            )
            == 2
        )

    await service.confirm(
        await tx_id(database, "return"),
        {ids["fund"]: 2_000},
        idempotency_key="refund",
        action="refund",
    )
    assert (await sync.sync(DAY)).revised == 0
    gateway.transactions = [gateway.transactions[1]]
    assert (await sync.sync(DAY)).missing == 1
    async with database.transaction() as repo:
        purchase = await repo.get(raw_transactions, id=operation_id)
        assert purchase["missing_in_latest_sync"] and not purchase["is_deleted"]
        assert (await state(repo, ids["fund"]))["spent_minor"] == 28_800
        assert await net_reimbursement(repo) == 28_800

    gateway.transactions = [operation("purchase", 46_200), gateway.transactions[0]]
    assert (await sync.sync(DAY)).missing == 0
    await service.confirm(operation_id, {ids["cafes"]: 46_200}, idempotency_key="correct-category")
    async with database.transaction() as repo:
        assert not (await repo.get(raw_transactions, id=operation_id))["missing_in_latest_sync"]
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
        assert (await state(repo, ids["cafes"]))["spent_minor"] == 46_200
        assert await net_reimbursement(repo) == -2_000
        assert await repo.rows(ledger_entries, ledger_entries.c.entry_type == "reversal")


@pytest.mark.parametrize("through_daily_card", [False, True])
async def test_recalculate_traces_transferred_receipt_and_daily_purchase(
    database, through_daily_card
):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.accounts += [
        replace(gateway.accounts[0], external_id=name, balance_minor=balance)
        for name, balance in (("secondary", 0), ("credit", -30_050))
    ]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        for name, role in (("secondary", "gateway"), ("credit", "credit_card_pool")):
            account = await repo.get(accounts, zenmoney_account_id=name)
            ids[name] = account["id"]
            await repo.insert(account_role_bindings, account_id=account["id"], role=role)
    operation_date = date(2026, 12, 3)
    gateway.accounts = [
        replace(account, balance_minor=2_500_000) if account.external_id == "secondary" else account
        for account in gateway.accounts
    ]
    gateway.transactions = [
        operation("stipend", 2_500_000, expense=None, income="secondary", day=operation_date)
    ]
    await sync.sync(operation_date)
    review = ReviewService(database)
    waterfall = WaterfallService(database)
    receipt = await tx_id(database, "stipend")
    await review.confirm_income(receipt, idempotency_key="stipend-confirm")
    original = await waterfall.propose(
        [receipt], as_of=operation_date, idempotency_key="stipend-plan"
    )

    source = "daily" if through_daily_card else "secondary"
    gateway.transactions += [
        operation("cafe", 19_000, expense=source, day=operation_date, hold=through_daily_card),
        operation("to-gateway", 2_481_000, expense=source, income="gateway", day=operation_date),
    ]
    if through_daily_card:
        gateway.transactions.append(
            operation(
                "via-daily", 2_500_000, expense="secondary", income="daily", day=operation_date
            )
        )
    gateway.accounts = [
        replace(account, balance_minor={"secondary": 0, "gateway": 3_131_500}[account.external_id])
        if account.external_id in {"secondary", "gateway"}
        else account
        for account in gateway.accounts
    ]
    await sync.sync(operation_date)
    expense = await tx_id(database, "cafe")
    await review.confirm(expense, {ids["cafes"]: 19_000}, idempotency_key="cafe-confirm")

    updated = await waterfall.recalculate(original, idempotency_key="stipend-recalculate")
    assert updated == await waterfall.recalculate(original, idempotency_key="stipend-recalculate")
    assert await waterfall.apply(updated, idempotency_key="stipend-apply")
    assert not await waterfall.apply(updated, idempotency_key="stipend-apply")
    transfer_ids = {await tx_id(database, "to-gateway")}
    if through_daily_card:
        transfer_ids.add(await tx_id(database, "via-daily"))
    async with database.transaction() as repo:
        record = await repo.get(allocation_plans, id=updated)
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == updated)
        movements = record["transfer_summary"]["transfers"]
        retained = record["transfer_summary"]["retained"]
        assert sum(i["amount_minor"] for i in items) == 2_500_000
        assert sum(i["amount_minor"] for i in movements + retained) == 2_481_000
        assert all(i["account_from_id"] == ids["gateway"] for i in movements)
        assert sum(i["amount_minor"] for i in movements if i["account_to_id"] == ids["daily"]) == (
            sum(i["amount_minor"] for i in items if i["account_role"] == "daily_card") - 19_000
        )
        assert [i["amount_minor"] for i in movements if i["account_to_id"] == ids["credit"]] == [
            30_050
        ]
        cafe = await state(repo, ids["cafes"])
        assert cafe["spent_minor"] == 19_000
        assert cafe["allocated_minor"] == 60_000
        event = await repo.get(audit_log, idempotency_key="stipend-apply")
        assert set(event["after_state"]["bank_transfer_raw_ids"]) == transfer_ids
        assert event["after_state"]["pre_plan_spending_raw_ids"] == [expense]
        assert await net_reimbursement(repo) == 0


async def test_recalculate_does_not_reuse_a_transfer_synced_after_earlier_plan_application(
    database,
):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    review = ReviewService(database)
    waterfall = WaterfallService(database)
    gateway.transactions = [operation("first-income", 2_500_000, expense=None, income="gateway")]
    await sync.sync(DAY)
    first = await tx_id(database, "first-income")
    await review.confirm_income(first, idempotency_key="first-income")
    old_plan = await waterfall.propose([first], as_of=DAY, idempotency_key="old-plan")
    assert await waterfall.apply(old_plan, idempotency_key="apply-old-plan")
    async with database.transaction() as repo:
        row = await repo.get(allocation_plans, id=old_plan)
        amount = next(
            move["amount_minor"]
            for move in row["transfer_summary"]["transfers"]
            if move["account_to_id"] == ids["daily"]
        )
    gateway.transactions.extend(
        (
            operation("new-income", 2_500_000, expense=None, income="gateway"),
            operation("late-transfer", amount, expense="gateway", income="daily"),
            operation("new-transfer", amount, expense="gateway", income="daily"),
        )
    )
    await sync.sync(DAY)
    second = await tx_id(database, "new-income")
    await review.confirm_income(second, idempotency_key="new-income")
    plan = await waterfall.propose([second], as_of=DAY, idempotency_key="new-plan")
    replacement = await waterfall.recalculate(plan, idempotency_key="recalculate-new-plan")
    transfer = await tx_id(database, "new-transfer")
    async with database.transaction() as repo:
        row = await repo.get(allocation_plans, id=replacement)
        assert row["basis"]["funding"]["transfers"] == {str(transfer): amount}


async def test_shared_account_plan_reimbursement_is_explicit_or_matched_to_plan(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    gateway.transactions = [
        operation("income", 1_000_000, expense=None, income="gateway"),
        operation("purchase", 25_000),
    ]
    await sync.sync(DAY)
    review = ReviewService(database)
    waterfall = WaterfallService(database)
    raw_income = await tx_id(database, "income")
    await review.confirm_income(raw_income, idempotency_key="classify-income")
    await review.confirm(
        await tx_id(database, "purchase"),
        {ids["fund"]: 25_000},
        idempotency_key="fund-spend",
    )
    plan = await waterfall.propose([raw_income], as_of=DAY, idempotency_key="plan")
    competing = await waterfall.propose([raw_income], as_of=DAY, idempotency_key="competing")
    assert plan == await waterfall.propose([raw_income], as_of=DAY, idempotency_key="plan")
    applications = await asyncio.gather(
        *(waterfall.apply(plan, idempotency_key="apply") for _ in range(2))
    )
    assert sorted(applications) == [False, True]
    with pytest.raises(ValueError, match="already included"):
        await waterfall.apply(competing, idempotency_key="apply-competing")

    async with database.transaction() as repo:
        current = await repo.get(accounts, id=ids["gateway"])
        assert current["opening_balance_minor"] == 650_050
        record = await repo.get(allocation_plans, id=plan)
        assert record["total_income_minor"] == 1_000_000
        summary = record["transfer_summary"]
        retained = {item["account_role"]: item for item in summary["retained"]}
        assert retained["gateway"]["account_id"] == retained["sinking_funds"]["account_id"]
        assert all(
            item["account_from_id"] != item["account_to_id"] for item in summary["transfers"]
        )
        transfer = next(item for item in summary["transfers"] if item["reimbursement_minor"])
        assert transfer["reimbursement_minor"] == 25_000
        assert await net_reimbursement(repo) == 25_000

    gateway.transactions.append(operation("outside", 1_000, expense="gateway", income="daily"))
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 25_000
    outside = await tx_id(database, "outside")
    assert await review.confirm_reimbursement(outside, idempotency_key="outside-settle") == 1_000
    assert await review.confirm_reimbursement(outside, idempotency_key="other-confirm") == 0
    gateway.transactions.append(
        operation("planned", transfer["amount_minor"], expense="gateway", income="daily"),
    )
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        linked = await repo.rows(
            ledger_entries,
            ledger_entries.c.allocation_plan_id == plan,
            ledger_entries.c.entry_type == "reimbursement_settled",
        )
        assert len(linked) == 1 and linked[0]["amount_minor"] == -24_000
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
        assert (await state(repo, ids["fund"]))["spent_minor"] == 25_000
    gateway.transactions[0] = operation("income", 1_001_000, expense=None, income="gateway")
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await repo.get(allocation_plans, id=plan))["total_income_minor"] == 1_000_000
        flagged = await repo.get(audit_log, action="applied_receipt_revision_requires_review")
        assert flagged["after_state"]["plan_ids"] == [plan]
        assert flagged["after_state"]["income_minor"] == 1_001_000
    gateway.transactions[0] = operation("income", 1_001_000, expense="daily", income="gateway")
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await repo.get(raw_transactions, id=raw_income))[
            "review_status"
        ] == "pending_review"
        assert (await repo.get(allocation_plans, id=plan))["status"] == "applied"


async def test_zero_plan_settlement_consumes_match_and_does_not_block_reused_amount(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    review = ReviewService(database)

    async def applied_plan(day):
        month = day.strftime("%Y-%m")
        async with database.transaction() as repo:
            await repo.lock_sync()
            await ensure_states(repo, (month,))
            row = await repo.insert(
                allocation_plans,
                year_month=month,
                window_end_date=day,
                total_income_minor=40_000,
                status="applied",
                applied_at=datetime.now(UTC),
                transfer_summary={
                    "as_of": day.isoformat(),
                    "reimbursement_minor": 20_000,
                    "transfers": [
                        {
                            "account_from_id": ids["gateway"],
                            "account_to_id": ids["daily"],
                            "amount_minor": 40_000,
                            "reimbursement_minor": 20_000,
                        }
                    ],
                },
            )
        return row["id"]

    gateway.transactions = [operation("purchase-first", 20_000)]
    await sync.sync(DAY)
    await review.confirm(
        await tx_id(database, "purchase-first"),
        {ids["fund"]: 20_000},
        idempotency_key="first-fund",
    )
    first = await applied_plan(DAY)
    gateway.transactions.extend(
        operation(key, 40_000, expense="gateway", income="daily")
        for key in ("explicit", "planned-first")
    )
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 20_000
        assert await _reimbursement_in_flight(repo, DAY) == 20_000
    assert (
        await review.confirm_reimbursement(
            await tx_id(database, "explicit"), idempotency_key="settle-outside"
        )
        == 20_000
    )
    refreshed = await sync.sync(DAY)
    assert refreshed.inserted == refreshed.revised == 0
    first_raw_id = await tx_id(database, "planned-first")
    async with database.transaction() as repo:
        audit_event = await repo.get(audit_log, idempotency_key=f"plan-reimbursement:{first}")
        assert audit_event["entity_id"] == str(first_raw_id)
        assert audit_event["after_state"]["settled_minor"] == 0
        assert await _reimbursement_in_flight(repo, DAY) == 0
        assert not await repo.get(
            ledger_entries, allocation_plan_id=first, entry_type="reimbursement_settled"
        )

    next_day = DAY + timedelta(days=1)
    gateway.transactions.append(operation("purchase-next", 20_000, day=next_day))
    await sync.sync(next_day)
    await review.confirm(
        await tx_id(database, "purchase-next"),
        {ids["fund"]: 20_000},
        idempotency_key="next-fund",
    )
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 20_000
        assert await _reimbursement_in_flight(repo, next_day) == 0
    second = await applied_plan(next_day)
    async with database.transaction() as repo:
        assert await _reimbursement_in_flight(repo, next_day) == 20_000
        assert await _reimbursement_in_flight(repo, next_day + timedelta(days=22)) == 0
    gateway.transactions.append(
        operation("planned-next", 40_000, expense="gateway", income="daily", day=next_day)
    )
    await sync.sync(next_day)
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert await _reimbursement_in_flight(repo, next_day) == 0
        assert (await repo.get(audit_log, idempotency_key=f"plan-reimbursement:{second}"))[
            "after_state"
        ]["settled_minor"] == 20_000

    for amount, deleted, expected in (
        (15_000, False, 5_000),
        (40_000, False, 0),
        (40_000, True, 20_000),
        (40_000, False, 0),
    ):
        gateway.transactions[-1] = operation(
            "planned-next", amount, expense="gateway", income="daily", day=next_day, deleted=deleted
        )
        await sync.sync(next_day)
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == expected


async def test_sync_rolls_back_partial_provider_failure_and_archives_accounts(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.accounts[0] = replace(gateway.accounts[0], is_archived=True)
    gateway.transactions = [operation("new", 100)]
    gateway.break_pagination = True
    with pytest.raises(RuntimeError, match="Provider unavailable"):
        await sync.sync(DAY)
    async with database.transaction() as repo:
        assert not (await repo.get(accounts, id=ids["gateway"]))["is_archived"]
        assert not await repo.rows(raw_transactions)
    gateway.break_pagination = False
    gateway.transactions.append(operation("oops", 100, expense="missing_account"))
    with pytest.raises(KeyError, match="missing_account"):
        await sync.sync(DAY)
    async with database.transaction() as repo:
        assert not (await repo.get(accounts, id=ids["gateway"]))["is_archived"]
        assert not await repo.rows(raw_transactions)
    gateway.transactions.pop()
    result = await sync.sync(DAY)
    assert result.inserted == 1 and gateway.requested == (date(2026, 11, 12), DAY)
    async with database.transaction() as repo:
        assert (await repo.get(accounts, id=ids["gateway"]))["is_archived"]
        roles = await repo.rows(
            account_role_bindings, account_role_bindings.c.account_id == ids["gateway"]
        )
        assert [(item["role"], item["is_primary"]) for item in roles] == [("ignored", False)]


async def test_stale_proposal_cannot_apply_and_amendment_is_audited(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [
        operation("income", 1_000_000, expense=None, income="gateway"),
        operation("purchase", 2_000),
    ]
    await sync.sync(DAY)
    review = ReviewService(database)
    waterfall = WaterfallService(database)
    raw_income = await tx_id(database, "income")
    await review.confirm_income(raw_income, idempotency_key="income-review")
    first = await waterfall.propose([raw_income], as_of=DAY, idempotency_key="first")
    await review.confirm(
        await tx_id(database, "purchase"),
        {ids["groceries"]: 2_000},
        idempotency_key="purchase-review",
    )
    with pytest.raises(ValueError, match="stale"):
        await waterfall.apply(first, idempotency_key="stale")
    second = await waterfall.propose([raw_income], as_of=DAY, idempotency_key="second")
    async with database.transaction() as repo:
        funding = await repo.get(allocation_plan_items, plan_id=second, envelope_id=ids["fund"])
        saving = await repo.get(allocation_plan_items, plan_id=second, target_type="savings")
    third = await waterfall.amend(
        second,
        {
            funding["id"]: funding["amount_minor"] - 15_000,
            saving["id"]: saving["amount_minor"] + 15_000,
        },
        idempotency_key="amend",
    )
    assert await waterfall.apply(third, idempotency_key="amended-apply")
    async with database.transaction() as repo:
        assert (await repo.get(allocation_plans, id=second))["status"] == "superseded"
        assert (await repo.get(allocation_plans, id=third))["status"] == "modified_and_applied"
        assert (await state(repo, ids["fund"]))["allocated_minor"] == 35_000


async def test_month_close_rollover_and_daily_deficit(database):
    gateway = Gateway()
    _, ids = await configure(database, gateway)
    async with database.transaction() as repo:
        await repo.lock_sync()
        await ensure_states(repo, ["2026-12"])
        audit_id = await audit(
            repo,
            actor="user",
            entity_type="budget_period",
            entity_id="2026-12",
            action="test_funding",
        )
        await write_postings(
            repo,
            (
                Posting("allocation", 10_000, ids["groceries"]),
                Posting("expense", 13_000, ids["cafes"]),
                Posting("allocation", 20_000, ids["fund"]),
                Posting("allocation", 5_000, ids["mandatory"]),
            ),
            audit_id=audit_id,
            day=DAY,
        )
    service = MonthCloseService(database)
    with pytest.raises(ValueError, match="last accounting day"):
        await service.close("2026-12", as_of=DAY, idempotency_key="too-early")
    result = await service.close("2026-12", as_of=date(2027, 1, 1), idempotency_key="close")
    assert result == await service.close("2026-12", as_of=date(2027, 1, 1), idempotency_key="close")
    assert result.uncovered_daily_minor == 3_000
    assert {
        (item.account_from_id, item.account_to_id, item.amount_minor) for item in result.transfers
    } == {
        (ids["gateway"], ids["savings"], 5_000),
    }
    async with database.transaction() as repo:
        assert (await repo.get(budget_periods, year_month="2026-12"))["status"] == "closed"
        assert (await state(repo, ids["fund"], "2027-01"))["rollover_in_minor"] == 20_000
        assert (await state(repo, ids["cafes"], "2027-01"))["rollover_in_minor"] == -3_000
        assert (
            await repo.session.scalar(
                select(func.count())
                .select_from(audit_log)
                .where(audit_log.c.idempotency_key == "close")
            )
            == 1
        )


async def test_late_hold_revision_reconciles_closed_months_and_first_open_period(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [operation("held", 1_000, hold=True)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "held"),
        {ids["fund"]: 1_000},
        idempotency_key="held",
    )
    close = MonthCloseService(database)
    result = await close.close("2026-12", as_of=date(2027, 1, 1), idempotency_key="close")
    await close.close("2027-01", as_of=date(2027, 2, 1), idempotency_key="close-next")
    gateway.transactions = [operation("held", 1_200)]
    await sync.sync(DAY)
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await state(repo, ids["fund"]))["spent_minor"] == 1_200
        assert (await state(repo, ids["fund"], "2027-01"))["rollover_in_minor"] == 0
        assert (await state(repo, ids["fund"], "2027-02"))["rollover_in_minor"] == -1_200
        event = await repo.get(audit_log, action="revise_provider_transaction")
        assert event["after_state"]["closed_periods_checked"] == ["2026-12", "2027-01"]
        adjustments = await repo.rows(
            audit_log, audit_log.c.action == "reconcile_closed_month", order_by=(audit_log.c.id,)
        )
        assert [entry["entity_id"] for entry in adjustments] == ["2026-12", "2027-01"]
        assert all(entry["after_state"]["cause_audit_id"] == event["id"] for entry in adjustments)
    assert await close.close("2026-12", as_of=date(2027, 1, 1), idempotency_key="close") == result


async def test_closed_daily_revision_reduces_savings_and_carries_only_uncovered_deficit(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [operation("late-cafe", 4_000, hold=True)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "late-cafe"), {ids["cafes"]: 4_000}, idempotency_key="cafe-charge"
    )
    async with database.transaction() as repo:
        await repo.lock_sync()
        await ensure_states(repo, ("2026-12",))
        allocated = await audit(
            repo,
            actor="user",
            entity_type="budget_period",
            entity_id="2026-12",
            action="fund_daily",
        )
        await write_postings(
            repo,
            (Posting("allocation", 10_000, ids["groceries"]),),
            audit_id=allocated,
            day=DAY,
        )
    closed = await MonthCloseService(database).close(
        "2026-12", as_of=date(2027, 1, 1), idempotency_key="close"
    )
    assert closed.transfers[0].amount_minor == 6_000
    for amount in (5_500, 12_500):
        gateway.transactions = [operation("late-cafe", amount)]
        await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await state(repo, ids["cafes"], "2027-01"))["rollover_in_minor"] == -2_500
        reconciliations = await repo.rows(
            audit_log, audit_log.c.action == "reconcile_closed_month", order_by=(audit_log.c.id,)
        )
        assert [row["after_state"]["savings_transfer_deltas_minor"] for row in reconciliations] == [
            {"daily_card": -1_500},
            {"daily_card": -4_500},
        ]
        assert reconciliations[-1]["after_state"]["uncovered_daily_minor"] == 2_500


@pytest.mark.parametrize(("split", "revised_total"), [((1, 4), 3), ((1, 1), 1)])
async def test_provider_revisions_preserve_original_split_weights(database, split, revised_total):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    total = sum(split)
    gateway.transactions = [operation("split-op", total, hold=True)]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "split-op"),
        {ids["groceries"]: split[0], ids["cafes"]: split[1]},
        idempotency_key="user-split",
    )
    for amount in (revised_total, total):
        gateway.transactions = [operation("split-op", amount)]
        await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await state(repo, ids["groceries"]))["spent_minor"] == split[0]
        assert (await state(repo, ids["cafes"]))["spent_minor"] == split[1]


async def test_deleted_and_restored_then_direction_changed_reopens_review(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    review = ReviewService(database)
    gateway.transactions = [operation("provider-id", 5_000)]
    await sync.sync(DAY)
    raw_id = await tx_id(database, "provider-id")
    await review.confirm(raw_id, {ids["groceries"]: 5_000}, idempotency_key="first-confirm")
    gateway.transactions = [operation("provider-id", 5_000, deleted=True)]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await repo.get(raw_transactions, id=raw_id))["review_status"] == "ignored"
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
    gateway.transactions = [operation("provider-id", 5_000)]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        assert (await repo.get(raw_transactions, id=raw_id))["review_status"] == "pending_review"
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
    await review.confirm(raw_id, {ids["groceries"]: 5_000}, idempotency_key="second-confirm")
    gateway.transactions = [operation("provider-id", 5_000, expense="gateway")]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        row = await repo.get(raw_transactions, id=raw_id)
        assert row["account_from_id"] == ids["gateway"]
        assert row["review_status"] == "pending_review"
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0
    await review.confirm(raw_id, {ids["groceries"]: 5_000}, idempotency_key="third-confirm")
    gateway.transactions = [operation("provider-id", 5_000, expense=None, income="daily")]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        row = await repo.get(raw_transactions, id=raw_id)
        assert row["tx_type"] == "income"
        assert row["review_status"] == "pending_review"
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 0


async def test_system_rule_suggests_full_loan_and_records_passive_income(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    async with database.transaction() as repo:
        for kind, action, criteria in (
            (
                "loan",
                "suggest_expense",
                {"tx_type": "expense", "comments": ["Scheduled"], "envelope_id": ids["mandatory"]},
            ),
            (
                "interest",
                "passive_income",
                {"tx_type": "income", "comments_or_payees": ["Interest"]},
            ),
        ):
            await repo.insert(
                system_tx_rules,
                rule_type=kind,
                action=action,
                criteria=criteria,
                account_id=ids["gateway"],
            )
    gateway.transactions = [
        operation("loan", 20_000, expense="gateway", comment="Scheduled"),
        operation("interest", 500, expense=None, income="gateway", comment="Interest"),
    ]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        raw = await repo.get(raw_transactions, zenmoney_tx_id="loan")
        assert raw["review_status"] == "pending_review"
        predicted = await repo.get(
            classification_events,
            raw_tx_id=raw["id"],
            chosen_action="prediction",
        )
        assert predicted["predicted_envelope_id"] == ids["mandatory"]
        passive = await repo.get(ledger_entries, entry_type="passive_income")
        assert passive["amount_minor"] == 500
    await ReviewService(database).confirm(
        raw["id"], {ids["mandatory"]: 20_000}, idempotency_key="loan-paid"
    )
    async with database.transaction() as repo:
        assert (await state(repo, ids["mandatory"]))["spent_minor"] == 20_000


async def test_live_worker_reviews_both_sides_and_keeps_historical_backfill(database):
    gateway = Gateway()
    gateway.transactions = [operation("historical", 500)]
    _, ids = await configure(database, gateway)
    async with database.transaction() as repo:
        await repo.update(
            income_sources,
            income_sources.c.slug == "salary",
            match_criteria={"comments": ["Confirmed payer"], "to_account_id": ids["gateway"]},
        )
    gateway.transactions.extend(
        [
            operation("unknown-incoming", 5000, expense=None, income="gateway"),
            operation("foreign-incoming", 5000, expense="ignored", income="gateway"),
            operation("foreign-outgoing", 6000, expense="daily", income="ignored"),
            operation(
                "known-incoming", 7000, expense=None, income="gateway", comment="Confirmed payer"
            ),
            operation("internal", 1000, expense="gateway", income="daily"),
        ]
    )
    assert (await run_sync(database, DAY, gateway=gateway)).inserted == 5
    async with database.transaction() as repo:
        operations = {row["zenmoney_tx_id"]: row for row in await repo.rows(raw_transactions)}
        assert not operations["historical"]["ingested_live"]
        assert operations["internal"]["review_status"] == "ignored"
        for key in ("unknown-incoming", "foreign-incoming", "foreign-outgoing", "known-incoming"):
            assert operations[key]["ingested_live"]
            assert operations[key]["review_status"] == "pending_review"
        assert operations["unknown-incoming"]["income_source_id"] is None
        assert operations["known-incoming"]["income_source_id"] is not None
    receipt = operations["foreign-incoming"]
    await ReviewService(database).confirm_income(
        receipt["id"], idempotency_key="external-confirm", expected_revision=1
    )
    assert await WaterfallService(database).propose(
        [receipt["id"]], as_of=DAY, idempotency_key="external-plan"
    )
    gateway.break_pagination = True
    with pytest.raises(RuntimeError, match="Provider unavailable"):
        await run_sync(database, DAY, gateway=gateway)
    async with database.transaction() as repo:
        assert (await repo.get(sync_state, id=1))["last_sync_status"] == "error"
    gateway.break_pagination = False
    await run_sync(database, DAY, gateway=gateway)
    async with database.transaction() as repo:
        assert (await repo.get(sync_state, id=1))["last_sync_status"] == "ok"


async def test_review_rejects_stale_card_after_same_amount_revision(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.transactions = [operation("changed-operation", 5000, hold=True)]
    await sync.sync(DAY)
    purchase_id = await tx_id(database, "changed-operation")
    gateway.transactions = [operation("changed-operation", 5000, hold=False)]
    await sync.sync(DAY)
    review = ReviewService(database)
    with pytest.raises(ValueError, match="changed during review"):
        await review.confirm(
            purchase_id, {ids["groceries"]: 5000}, idempotency_key="old-card", expected_revision=1
        )
    assert await review.confirm(
        purchase_id, {ids["groceries"]: 5000}, idempotency_key="new-card", expected_revision=2
    )


async def test_apply_accepts_plan_transfers_already_seen_by_sync(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    gateway.transactions = [
        operation("receipt", 1_000_000, expense=None, income="gateway"),
        operation("fund-spend", 20_000),
    ]
    await sync.sync(DAY)
    receipt_id = await tx_id(database, "receipt")
    review = ReviewService(database)
    await review.confirm_income(receipt_id, idempotency_key="paid-receipt")
    await review.confirm(
        await tx_id(database, "fund-spend"), {ids["fund"]: 20_000}, idempotency_key="funds"
    )
    service = WaterfallService(database)
    plan = await service.propose([receipt_id], as_of=DAY, idempotency_key="same-day-plan")
    async with database.transaction() as repo:
        record = await repo.get(allocation_plans, id=plan)
    by_id = {ids[account.external_id]: account.external_id for account in gateway.accounts}
    movements = record["transfer_summary"]["transfers"]
    for index, movement in enumerate(movements):
        gateway.transactions.append(
            operation(
                f"bank-transfer-{index}",
                movement["amount_minor"],
                expense=by_id[movement["account_from_id"]],
                income=by_id[movement["account_to_id"]],
            )
        )
    withdrawn = sum(m["amount_minor"] for m in movements if m["account_from_id"] == ids["gateway"])
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050 - withdrawn)
    await sync.sync(DAY)
    assert await service.apply(plan, idempotency_key="apply-after-sync")
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        action = await repo.get(audit_log, idempotency_key="apply-after-sync")
        assert len(action["after_state"]["bank_transfer_raw_ids"]) == len(movements)


@pytest.mark.parametrize("first_leg_extra", [0, 10_000])
async def test_apply_matches_credit_payoff_via_tracked_card(database, first_leg_extra):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    for key, balance in (("transit", 0), ("creditline", -30_050)):
        gateway.accounts.append(
            AccountSnapshot(key, key, None, "card", "RUB", balance, False, True, {"id": key})
        )
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050)
    gateway.transactions = [operation("receipt", 1_000_000, expense=None, income="gateway")]
    await sync.sync(DAY)
    async with database.transaction() as repo:
        for key, role in (("transit", "daily_card"), ("creditline", "credit_card_pool")):
            account = await repo.get(accounts, zenmoney_account_id=key)
            ids[key] = account["id"]
            await repo.insert(account_role_bindings, account_id=account["id"], role=role)
    receipt = await tx_id(database, "receipt")
    await ReviewService(database).confirm_income(receipt, idempotency_key="income")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([receipt], as_of=DAY, idempotency_key="transit-plan")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
    external = {ids[row.external_id]: row.external_id for row in gateway.accounts}
    transfer_keys = []
    withdrawn = first_leg_extra
    for index, move in enumerate(plan["transfer_summary"]["transfers"]):
        origin, destination = (external[move[key]] for key in ("account_from_id", "account_to_id"))
        amount = move["amount_minor"]
        if origin == "gateway":
            withdrawn += amount
        if destination == "creditline":
            assert amount == 30_050
            gateway.transactions.extend(
                (
                    operation("to-ignored", amount, expense=origin, income="ignored"),
                    operation(
                        "from-ignored",
                        amount,
                        expense="ignored",
                        income=destination,
                        day=DAY + timedelta(days=1),
                    ),
                )
            )
            legs = (
                operation("to-transit", amount + first_leg_extra, expense=origin, income="transit"),
                operation(
                    "to-creditline",
                    amount,
                    expense="transit",
                    income=destination,
                    day=DAY + timedelta(days=1),
                ),
            )
        else:
            legs = (operation(f"transfer-{index}", amount, expense=origin, income=destination),)
        gateway.transactions.extend(legs)
        transfer_keys.extend(leg.external_id for leg in legs)
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=1_650_050 - withdrawn)
    gateway.accounts[-1] = replace(gateway.accounts[-1], balance_minor=0)
    await sync.sync(DAY + timedelta(days=1))
    matches = await waterfall.reconciliation(plan_id)
    assert all(match.matched for match in matches)
    transit = next(match for match in matches if match.destination == ids["creditline"])
    assert transit.via_accounts == (ids["transit"],)
    assert [row["zenmoney_tx_id"] for row in transit.candidates] == ["to-transit", "to-creditline"]
    assert await waterfall.apply(
        plan_id, idempotency_key="apply-transit", reconcile_if_complete=True
    )
    assert not await waterfall.apply(
        plan_id, idempotency_key="apply-transit", reconcile_if_complete=True
    )
    transfer_ids = {await tx_id(database, key) for key in transfer_keys}
    async with database.transaction() as repo:
        applied = await repo.get(audit_log, idempotency_key="apply-transit")
        assert not any(match.matched for match in await _plan_transfer_matches(repo, plan, DAY))
    assert set(applied["after_state"]["bank_transfer_raw_ids"]) == transfer_ids


async def test_passive_offset_preserves_accounts_and_is_not_reapplied(database):
    from app.application.waterfall_service import passive_balances

    provider = Gateway()
    sync, ids = await configure(database, provider)
    async with database.transaction() as repo:
        for name in ("daily", "gateway", "savings"):
            await repo.insert(
                system_tx_rules,
                rule_type="interest",
                action="passive_income",
                criteria={"tx_type": "income", "comments_or_payees": ["Interest"]},
                account_id=ids[name],
            )
    provider.transactions = [
        operation("bonus-" + name, amount, expense=None, income=name, comment="Interest")
        for name, amount in [("daily", 5200), ("gateway", 2500), ("savings", 700)]
    ]
    provider.transactions.append(operation("pay", 1000000, expense=None, income="daily"))
    await sync.sync(DAY)
    receipt = await tx_id(database, "pay")
    await ReviewService(database).confirm_income(receipt, idempotency_key="income-passive")
    service = WaterfallService(database)
    pid = await service.propose([receipt], as_of=DAY, idempotency_key="passive-plan")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=pid)
        summary = plan["transfer_summary"]
        assert summary["passive_saved"] == {str(ids["daily"]): 5200, str(ids["gateway"]): 2500}
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == pid)
        savings = sum(i["amount_minor"] for i in items if i["target_type"] == "savings")
        assert (
            sum(
                t["amount_minor"]
                for t in summary["transfers"]
                if t["account_to_id"] == ids["savings"]
            )
            == savings + 7700
        )
        assert sum(i["amount_minor"] for i in items) == 1000000
    assert await service.apply(pid, idempotency_key="apply-passive", force=True)
    assert not await service.apply(pid, idempotency_key="apply-passive", force=True)
    async with database.transaction() as repo:
        assert await passive_balances(repo) == {
            ids["daily"]: 0,
            ids["gateway"]: 0,
            ids["savings"]: 700,
        }
