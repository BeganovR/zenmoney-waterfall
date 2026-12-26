from dataclasses import replace
from datetime import date

import pytest
from test_application_services import DAY, Gateway, configure, operation, state, tx_id

from app.application.ledger_store import audit, ensure_states, net_reimbursement, write_postings
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService, read_cashflow_snapshot
from app.domain.ledger import Posting
from app.domain.strategies.waterfall import REIMBURSEMENT_DEFICIT
from app.infrastructure.db.models import (
    allocation_plan_items,
    allocation_plans,
    envelopes,
    one_off_goals,
)

pytestmark = pytest.mark.integration


async def test_applied_waterfall_replenishes_empty_fund_from_income_then_settles(database):
    payday = date(2026, 12, 5)
    gateway = Gateway()
    initial_balance = 1_707_000
    receipt_amount = 1_000_000
    pharmacy_cost = 120_000
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=initial_balance)
    sync, ids = await configure(database, gateway)
    async with database.transaction() as repo:
        await repo.update(envelopes, envelopes.c.id == ids["mandatory"], monthly_plan_minor=87_000)
        await repo.update(envelopes, envelopes.c.layer == "daily", is_active=False)
        await ensure_states(repo, ["2026-12"])
        goal = await repo.insert(
            one_off_goals,
            slug="gift",
            name="Подарки друзьям",
            target_month="2026-12",
            target_amount_minor=1_620_000,
            status="funded",
        )
        opening = await audit(repo, actor="user", entity_type="test", entity_id=1, action="fund")
        await write_postings(
            repo,
            (
                Posting("allocation", 1_620_000, goal_id=goal["id"]),
                Posting("allocation", 87_000, envelope_id=ids["mandatory"]),
            ),
            audit_id=opening,
            day=DAY,
        )
    gateway.transactions = [operation("pharmacy", pharmacy_cost)]
    await sync.sync(DAY)
    review = ReviewService(database)
    await review.confirm(
        await tx_id(database, "pharmacy"), {ids["fund"]: pharmacy_cost}, idempotency_key="expense"
    )
    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, DAY)
        assert snapshot.pending_reimbursement_minor == pharmacy_cost
        assert snapshot.gateway_free_minor == snapshot.reimbursement_for_transfer_minor == 0

    gateway.accounts[0] = replace(
        gateway.accounts[0], balance_minor=initial_balance + receipt_amount
    )
    gateway.transactions.append(
        operation("salary", receipt_amount, expense=None, income="gateway", day=payday)
    )
    await sync.sync(payday)
    raw_id = await tx_id(database, "salary")
    await review.confirm_income(raw_id, idempotency_key="salary")
    waterfall = WaterfallService(database)
    plan_id = await waterfall.propose([raw_id], as_of=payday, idempotency_key="plan")
    async with database.transaction() as repo:
        plan = await repo.get(allocation_plans, id=plan_id)
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == plan_id)
        assert sum(item["amount_minor"] for item in items) == receipt_amount
        assert (
            next(i for i in items if i["reason"] == REIMBURSEMENT_DEFICIT)["amount_minor"]
            == pharmacy_cost
        )
        assert next(i for i in items if i["target_type"] == "savings")["amount_minor"] == (
            receipt_amount - pharmacy_cost
        )
        summary = plan["transfer_summary"]
        assert (
            summary["reimbursement_minor"] == summary["income_reimbursement_minor"] == pharmacy_cost
        )
        assert (
            sum(t["amount_minor"] for t in summary["transfers"] + summary["retained"])
            == receipt_amount
        )
        assert (
            next(t for t in summary["transfers"] if t["reimbursement_minor"])["amount_minor"]
            == pharmacy_cost
        )

    gateway.accounts[0] = replace(
        gateway.accounts[0], balance_minor=initial_balance + receipt_amount - pharmacy_cost
    )
    gateway.transactions.append(
        operation("reimbursement", pharmacy_cost, expense="gateway", income="daily", day=payday)
    )
    await sync.sync(payday)
    assert await waterfall.apply(plan_id, idempotency_key="apply")
    async with database.transaction() as repo:
        fund_state = await state(repo, ids["fund"])
        assert fund_state["allocated_minor"] == fund_state["spent_minor"] == pharmacy_cost
        assert await net_reimbursement(repo) == 0
