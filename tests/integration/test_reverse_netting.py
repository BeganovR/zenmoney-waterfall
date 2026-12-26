from dataclasses import replace
from datetime import date, timedelta

import pytest
from test_application_services import DAY, Gateway, configure, operation, tx_id

from app.application.budget_service import timeline_response
from app.application.ledger_store import net_reimbursement
from app.application.review_service import ReviewService
from app.application.waterfall_service import (
    WaterfallService,
    _reimbursement_in_flight,
    read_cashflow_snapshot,
)
from app.infrastructure.db.models import (
    allocation_plans,
    audit_log,
    income_sources,
    ledger_entries,
    raw_transactions,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("outstanding", "observe_before_apply"), [(60_000, False), (60_000, True), (70_000, False)]
)
async def test_reverse_netting_posts_once_and_only_matches_the_planned_amount(
    database, outstanding, observe_before_apply
):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    review = ReviewService(database)
    service = WaterfallService(database)
    gateway.transactions = [
        operation("income", 1_000_000, expense=None, income="daily"),
        operation("fund-spend", outstanding),
    ]
    await sync.sync(DAY)
    income = await tx_id(database, "income")
    await review.confirm_income(income, idempotency_key="income")
    await review.confirm(
        await tx_id(database, "fund-spend"), {ids["fund"]: outstanding}, idempotency_key="spend"
    )
    plan_id = await service.propose([income], as_of=DAY, idempotency_key="propose")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        summary = plan["transfer_summary"]
        assert summary["reimbursement_minor"] == outstanding
        bank_moves = [t for t in summary["transfers"] if t["account_to_id"] == ids["gateway"]]
    transfer_minor = 70_000 - outstanding
    if transfer_minor:
        (bank_move,) = bank_moves
        assert bank_move["amount_minor"] == transfer_minor
        assert bank_move["reimbursement_netted"]
        assert summary["reimbursement_without_transfer_minor"] == 0
        exact = operation("netted", transfer_minor, expense="daily", income="gateway")
        if observe_before_apply:
            gateway.transactions.append(exact)
            gateway.accounts[0] = replace(
                gateway.accounts[0],
                balance_minor=gateway.accounts[0].balance_minor + transfer_minor,
            )
            await sync.sync(DAY)
    else:
        assert not bank_moves
        assert summary["reimbursement_without_transfer_minor"] == outstanding

    assert await service.apply(plan_id, idempotency_key="apply")
    assert not await service.apply(plan_id, idempotency_key="apply")
    async with database.transaction() as repo:
        wait_for_transfer = transfer_minor and not observe_before_apply
        assert await net_reimbursement(repo) == (outstanding if wait_for_transfer else 0)
        assert await _reimbursement_in_flight(repo, DAY) == (
            outstanding if wait_for_transfer else 0
        )
    if wait_for_transfer:
        gateway.transactions.append(
            operation("unrelated", transfer_minor + 1, expense="daily", income="gateway")
        )
        await sync.sync(DAY)
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == outstanding
        gateway.transactions.append(exact)
        await sync.sync(DAY)
    await sync.sync(DAY)
    raw_id = await tx_id(database, "netted") if transfer_minor else None
    async with database.transaction() as repo:
        assert await net_reimbursement(repo) == 0
        assert await _reimbursement_in_flight(repo, DAY) == 0
        (posting,) = await repo.rows(
            ledger_entries,
            ledger_entries.c.allocation_plan_id == plan_id,
            ledger_entries.c.entry_type == "reimbursement_settled",
        )
        assert posting["raw_tx_id"] == raw_id
        assert posting["amount_minor"] == -outstanding
        key = "plan-reimbursement:" if transfer_minor else "plan-reimbursement-netted:"
        audit = await repo.get(audit_log, idempotency_key=key + str(plan_id))
        assert audit["after_state"]["settled_minor"] == outstanding
    if transfer_minor:
        gateway.transactions[-1] = operation(
            "netted", transfer_minor - 1, expense="daily", income="gateway"
        )
        await sync.sync(DAY)
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == outstanding
        gateway.transactions[-1] = exact
        await sync.sync(DAY)
        async with database.transaction() as repo:
            assert await net_reimbursement(repo) == 0


@pytest.mark.parametrize(
    ("received", "expected_day", "amount", "nominal_month"),
    [
        (date(2026, 11, 28), 2, 125_000, "2026-12"),
        (date(2026, 12, 5), 30, 75_000, None),
        (date(2026, 12, 4), 30, 75_000, "2026-11"),
        (date(2026, 11, 29), 2, 74_999, None),
    ],
)
async def test_learned_income_uses_percent_and_payday_window_across_months(
    database, received, expected_day, amount, nominal_month
):
    gateway = Gateway()
    sync, _ = await configure(database, gateway)
    review = ReviewService(database)
    previous = date(2026, 11, 2) if expected_day == 2 else date(2026, 10, 30)
    async with database.transaction() as repo:
        source = await repo.get(income_sources, slug="salary")
        await repo.update(
            income_sources,
            income_sources.c.id == source["id"],
            expected_day=expected_day,
            expected_amount_minor=100_000,
        )
    gateway.transactions = [
        operation("previous", 100_000, day=previous, expense=None, income="daily")
    ]
    await sync.sync(previous)
    await review.confirm_income(
        await tx_id(database, "previous"),
        idempotency_key="old-income",
        income_source_id=source["id"],
    )
    gateway.transactions.append(
        operation("holiday", amount, day=received, expense=None, income="daily")
    )
    await sync.sync(received)
    raw_id = await tx_id(database, "holiday")
    async with database.transaction() as repo:
        row = await repo.get(raw_transactions, id=raw_id)
        assert row["income_source_id"] == (source["id"] if nominal_month else None)
        assert row["review_status"] == "pending_review"
    if not nominal_month:
        return
    await review.confirm_income(
        raw_id, idempotency_key="holiday-income", income_source_id=source["id"]
    )
    async with database.transaction() as repo:
        for as_of in (
            received,
            received + timedelta(days=1),
            max(received, date.fromisoformat(f"{nominal_month}-01")),
        ):
            snapshot = await read_cashflow_snapshot(repo, as_of)
            matching = [
                item for item in snapshot.expected_income if item.year_month == nominal_month
            ]
            if nominal_month >= as_of.strftime("%Y-%m") or as_of == received:
                (item,) = matching
                assert item.is_confirmed and item.date == received
            else:
                assert not matching
            timeline = await timeline_response(repo, as_of, 45)
            forecast = [
                event
                for window in timeline["windows"]
                for event in window["events"]
                if event["id"] == f"income:{source['id']}:{nominal_month}"
            ]
            assert all(event["paid"] for event in forecast)
