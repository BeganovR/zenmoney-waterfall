from dataclasses import replace
from datetime import date

import pytest
from test_application_services import DAY, Gateway, configure, operation, state, tx_id

from app.application.budget_commands import BudgetCommands, BudgetConflict
from app.application.budget_service import BudgetReadService
from app.application.dashboard_service import DashboardService
from app.application.ledger_store import audit, ensure_states, goal_posting_totals, write_postings
from app.application.review_service import ReviewService
from app.application.waterfall_service import WaterfallService, read_cashflow_snapshot
from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    envelope_period_state,
    ledger_entries,
    one_off_goals,
)

pytestmark = pytest.mark.integration


async def create_goal(database):
    async with database.transaction() as repo:
        goal = await repo.insert(
            one_off_goals,
            slug="gifts",
            name="Подарки друзьям",
            target_month="2026-12",
            target_amount_minor=2_000_000,
        )
        return goal["id"]


async def start_plan(database, gateway, sync):
    review = ReviewService(database)
    gateway.transactions = [operation("receipt", 5_000_000, expense=None, income="gateway")]
    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=5_650_050)
    await sync.sync(DAY)
    receipt = await tx_id(database, "receipt")
    await review.confirm_income(receipt, idempotency_key="receipt")
    waterfall = WaterfallService(database)
    plan = await waterfall.propose([receipt], as_of=DAY, idempotency_key="plan")
    return review, waterfall, plan


async def test_goal_full_cycle_allocates_spends_reimburses_and_completes(database):
    gateway = Gateway()
    sync, _ = await configure(database, gateway)
    goal = await create_goal(database)
    review, waterfall, plan = await start_plan(database, gateway, sync)
    assert await waterfall.apply(plan, idempotency_key="apply")
    read = BudgetReadService(database, today=lambda: DAY)
    async with database.transaction() as repo:
        assert await goal_posting_totals(repo, goal) == {goal: (2_000_000, 0)}
        snapshot = await read_cashflow_snapshot(repo, DAY)
        assert snapshot.goals[0].available_minor == 2_000_000
        assert snapshot.pending_reimbursement_minor == 0
        opening_free = snapshot.gateway_free_minor

    gateway.transactions.append(operation("gift-purchase", 600_000))
    await sync.sync(DAY)
    purchase = await tx_id(database, "gift-purchase")
    assert await review.confirm(
        purchase, {}, goal_parts={goal: 600_000}, idempotency_key="gift-purchase"
    )
    assert not await review.confirm(
        purchase, {}, goal_parts={goal: 600_000}, idempotency_key="gift-purchase"
    )
    (plan_goal,) = (await read.plan())["goals"]
    assert plan_goal["status"] == "funded"
    assert (plan_goal["funded_minor"], plan_goal["spent_minor"]) == (2_000_000, 600_000)
    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, DAY)
        assert snapshot.goals[0].available_minor == 1_400_000
        assert snapshot.pending_reimbursement_minor == 600_000
        assert snapshot.gateway_free_minor == opening_free
        bill = await repo.get(ledger_entries, raw_tx_id=purchase, entry_type="expense")
        assert bill["one_off_goal_id"] == goal and bill["envelope_id"] is None

    commands = BudgetCommands(database, today=lambda: DAY)
    await commands.update_goal(goal, {"status": "completed"})
    await commands.update_goal(goal, {"status": "completed"})
    with pytest.raises(BudgetConflict):
        await commands.update_goal(goal, {"name": "Переоткрыть"})
    with pytest.raises(ValueError, match="закрыта"):
        await review.confirm(
            purchase, {}, goal_parts={goal: 600_000}, idempotency_key="closed-goal"
        )
    assert (await read.plan())["goals"] == []
    assert (await read.snapshot("2026-12"))["goals"][0]["status"] == "completed"
    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, DAY)
        assert snapshot.goals == ()
        assert snapshot.gateway_free_minor == opening_free + 1_400_000
        assert snapshot.pending_reimbursement_minor == 600_000
        assert len(await repo.rows(audit_log, audit_log.c.action == "complete_goal")) == 1

    gateway.accounts[0] = replace(gateway.accounts[0], balance_minor=5_050_050)
    gateway.transactions.append(
        operation("gift-reimbursement", 600_000, expense="gateway", income="daily")
    )
    await sync.sync(DAY)
    assert (
        await review.confirm_reimbursement(
            await tx_id(database, "gift-reimbursement"), idempotency_key="gift-reimbursement"
        )
        == 600_000
    )
    async with database.transaction() as repo:
        snapshot = await read_cashflow_snapshot(repo, DAY)
        assert snapshot.gateway_free_minor == opening_free + 1_400_000
        assert snapshot.pending_reimbursement_minor == 0
        assert await goal_posting_totals(repo, goal) == {goal: (2_000_000, 600_000)}


async def test_goal_split_hold_refund_and_reassignment_preserve_targets(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    goal = await create_goal(database)
    async with database.transaction() as repo:
        await ensure_states(repo, ("2026-12",))
        event = await audit(
            repo, actor="user", entity_type="one_off_goal", entity_id=goal, action="test_funding"
        )
        await write_postings(
            repo,
            (
                Posting("allocation", 1_900_000, goal_id=goal),
                Posting("adjustment", 150_000, projection_entry_type="allocation", goal_id=goal),
            ),
            audit_id=event,
            day=DAY,
        )
        first = await repo.get(ledger_entries, one_off_goal_id=goal, entry_type="adjustment")
        await write_postings(
            repo,
            (
                Posting(
                    "reversal",
                    -150_000,
                    reverses_entry_id=first["id"],
                    projection_entry_type="allocation",
                    goal_id=goal,
                ),
                Posting("allocation", 100_000, goal_id=goal),
            ),
            audit_id=event,
            day=DAY,
            batch="correction",
        )
    gateway.transactions = [operation("gift-split", 600_000, hold=True)]
    await sync.sync(DAY)
    raw = await tx_id(database, "gift-split")
    review = ReviewService(database)
    await review.confirm(
        raw,
        {ids["groceries"]: 200_000},
        goal_parts={goal: 400_000},
        idempotency_key="gift-split",
    )
    await BudgetCommands(database, today=lambda: DAY).update_goal(
        goal, {"target_amount_minor": 2_100_000}
    )
    gateway.transactions[0] = operation("gift-split", 690_000)
    await sync.sync(DAY)
    revised_day = date(2026, 12, 3)
    gateway.transactions[0] = operation("gift-split", 690_000, day=revised_day)
    gateway.transactions.append(
        operation("gift-refund", 60_000, expense=None, income="daily", day=revised_day)
    )
    await sync.sync(revised_day)
    await review.confirm(
        await tx_id(database, "gift-refund"),
        {},
        goal_parts={goal: 60_000},
        idempotency_key="gift-refund",
        action="refund",
    )
    async with database.transaction() as repo:
        assert await goal_posting_totals(repo, goal) == {goal: (2_000_000, 400_000)}
        assert (await repo.get(one_off_goals, id=goal))["status"] == "active"
        assert (await state(repo, ids["groceries"]))["spent_minor"] == 230_000
        assert (
            await read_cashflow_snapshot(repo, revised_day)
        ).pending_reimbursement_minor == 400_000
        postings = await repo.rows(ledger_entries, ledger_entries.c.raw_tx_id == raw)
        assert any(
            row["one_off_goal_id"] == goal
            and row["entry_type"] == "adjustment"
            and row["amount_minor"] == 60_000
            for row in postings
        )
        assert any(
            row["one_off_goal_id"] == goal and row["entry_type"] == "reversal" for row in postings
        )
    await review.confirm(raw, {ids["groceries"]: 690_000}, idempotency_key="gift-reassign")
    async with database.transaction() as repo:
        assert await goal_posting_totals(repo, goal) == {goal: (2_000_000, -60_000)}
        assert (await read_cashflow_snapshot(repo, revised_day)).pending_reimbursement_minor == 0


async def test_fund_simulation_includes_unclosed_month_and_bill_shows_outstanding(database):
    gateway = Gateway()
    sync, ids = await configure(database, gateway)
    async with database.transaction() as repo:
        await ensure_states(repo, ("2026-11",))
        event = await audit(
            repo, actor="user", entity_type="envelope", entity_id=ids["fund"], action="test_funding"
        )
        await write_postings(
            repo,
            (Posting("allocation", 15_000, ids["fund"]),),
            audit_id=event,
            day=date(2026, 11, 30),
        )
    gateway.transactions = [operation("part-bill", 7_500, expense="gateway")]
    await sync.sync(DAY)
    await ReviewService(database).confirm(
        await tx_id(database, "part-bill"), {ids["mandatory"]: 7_500}, idempotency_key="part-bill"
    )
    result = await BudgetReadService(database, today=lambda: DAY).simulate_expense(
        5000, DAY, "fund"
    )
    assert result["envelope_available_before_minor"] == 15_000
    assert result["envelope_available_after_minor"] == 10_000
    assert result["projected_gap_minor"] == result["baseline_gap_minor"]
    dashboard = await DashboardService(database).read(DAY)
    assert dashboard.bills[0].due == date(2026, 12, 10)
    assert dashboard.bills[0].amount_minor == 12_500


async def test_reconcile_initializes_missing_envelope_state_and_keeps_closed_goal_closed(database):
    gateway = Gateway()
    sync, _ = await configure(database, gateway)
    goal = await create_goal(database)
    _, waterfall, plan = await start_plan(database, gateway, sync)
    async with database.transaction() as repo:
        saved_plan = await repo.get(allocation_plans, id=plan)
        items = await repo.rows(allocation_plan_items, allocation_plan_items.c.plan_id == plan)
        envelope = next(i for i in items if i["envelope_id"] is not None)
        account_names = {i["id"]: i["zenmoney_account_id"] for i in await repo.rows(accounts)}
    await BudgetCommands(database, today=lambda: DAY).update_goal(goal, {"status": "completed"})
    for index, move in enumerate(saved_plan["transfer_summary"]["transfers"]):
        gateway.transactions.append(
            operation(
                f"transfer-{index}",
                move["amount_minor"],
                expense=account_names[move["account_from_id"]],
                income=account_names[move["account_to_id"]],
            )
        )
    await sync.sync(DAY)
    async with database.transaction() as repo:
        await repo.session.execute(
            envelope_period_state.delete().where(
                envelope_period_state.c.year_month == envelope["year_month"],
                envelope_period_state.c.envelope_id == envelope["envelope_id"],
            )
        )
        assert (
            await repo.get(
                envelope_period_state,
                year_month=envelope["year_month"],
                envelope_id=envelope["envelope_id"],
            )
            is None
        )
    assert await waterfall.apply(plan, idempotency_key="reconcile", reconcile=True)
    async with database.transaction() as repo:
        assert (await repo.get(one_off_goals, id=goal))["status"] == "completed"
        assert await goal_posting_totals(repo) == {goal: (2_000_000, 0)}
        assert (await read_cashflow_snapshot(repo, DAY)).goals == ()
        recreated = await state(repo, envelope["envelope_id"], month=envelope["year_month"])
        assert recreated["allocated_minor"] == envelope["amount_minor"]
