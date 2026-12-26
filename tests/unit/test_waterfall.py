from dataclasses import replace
from datetime import date

import pytest

from app.domain.cashflow import (
    CashEvent,
    DailyPurchase,
    expected_month_income,
    forecast_timeline,
    projected_cashflow,
)
from app.domain.models import BudgetSnapshot, Envelope, EnvelopeState, ExpectedIncome, Goal, Receipt
from app.domain.strategies.waterfall import WaterfallStrategy

ROLES = {"gateway": 1, "sinking_funds": 1, "daily_card": 2, "savings": 3}


def mandatory(identifier: int, amount: int, due_day: int) -> Envelope:
    return Envelope(
        identifier,
        f"bill_{identifier}",
        f"Bill {identifier}",
        "mandatory",
        "gateway",
        amount,
        due_day=due_day,
        control_mode="by_date",
    )


def daily(identifier: int, amount: int, mode: str, fixed: int | None = None) -> Envelope:
    return Envelope(
        identifier,
        f"daily_{identifier}",
        f"Daily {identifier}",
        "daily",
        "daily_card",
        amount,
        control_mode=mode,
        weekly_fixed_minor=fixed,
    )


def fund(identifier: int, amount: int) -> Envelope:
    return Envelope(
        identifier,
        f"fund_{identifier}",
        f"Fund {identifier}",
        "sinking_fund",
        "sinking_funds",
        amount,
        rollover=True,
        control_mode="accumulating",
    )


def snapshot(
    day: date, envelopes: tuple[Envelope, ...], expected: tuple[ExpectedIncome, ...], **kwargs
) -> BudgetSnapshot:
    return BudgetSnapshot(day, envelopes, (), expected, ROLES, **kwargs)


def test_health_second_installment_is_urgent_only_in_its_own_income_window():
    health = replace(mandatory(1, 1_500_000, 7), slug="health_fixed")
    rent = ExpectedIncome(1, date(2026, 12, 18), 2_000_000)
    before = snapshot(date(2026, 12, 4), (health,), (rent,))
    plan = WaterfallStrategy().compute_plan(before, [Receipt(1, 1, 1_500_000)])
    assert [(item.tier, item.amount_minor) for item in plan.items if item.envelope_id == 1] == [
        ("P0", 750_000),
        ("P3", 750_000),
    ]
    after = replace(
        before,
        as_of=rent.date,
        states=(EnvelopeState(1, "2026-12", 1_500_000, 1_320_000, 750_000),),
        expected_income=(ExpectedIncome(2, date(2026, 12, 22), 2_000_000),),
    )
    plan = WaterfallStrategy().compute_plan(after, [Receipt(2, 1, 1_500_000)])
    assert [(item.tier, item.amount_minor) for item in plan.items if item.envelope_id == 1] == [
        ("P0", 180_000),
    ]


@pytest.mark.parametrize(
    ("debt", "budgeted", "direct", "daily_transfer"),
    ((30_050, 0, 30_050, 2_200_000), (200_000, 200_000, 0, 2_000_000), (0, 0, 0, 2_200_000)),
)
def test_credit_card_payoff_preserves_income_and_redirects_booked_spending(
    debt, budgeted, direct, daily_transfer
):
    today = date(2026, 12, 2)
    budget = daily(1, 2_200_000, "monthly")
    model = replace(
        snapshot(today, (budget,), (ExpectedIncome(1, date(2026, 12, 18), 4_000_000),)),
        role_accounts={**ROLES, "credit_card_pool": 4},
        states=(EnvelopeState(1, "2026-12", budget.monthly_plan_minor, spent_minor=budgeted),),
        credit_card_debt_minor=debt,
        credit_card_budgeted_by_role={"daily_card": budgeted},
    )
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 1, 4_000_000)])
    transfers = {transfer.account_to_id: transfer.amount_minor for transfer in plan.transfers}
    assert transfers[2] == daily_transfer
    assert transfers.get(4, 0) == debt == plan.credit_card_payoff_minor
    assert sum(plan.credit_card_diverted_by_tier.values()) == budgeted
    payoff_items = [x for x in plan.items if x.target_type == "credit_card_payoff"]
    assert [x.amount_minor for x in payoff_items] == ([direct] if direct else [])
    assert all(x.tier == "P0" and x.account_role == "credit_card_pool" for x in payoff_items)
    assert sum(item.amount_minor for item in plan.items) == plan.total_income_minor
    assert (
        sum(transfers.values()) + sum(x.amount_minor for x in plan.retained)
        == plan.total_income_minor
    )
    assert all(x.account_from_id != x.account_to_id for x in plan.transfers)


def test_next_receipt_date_reserves_due_bills_until_confirmed_but_daily_excludes_that_date():
    start = date(2026, 11, 29)
    following = date(2026, 12, 1)
    expected = ExpectedIncome(1, following, 500_000)
    model = snapshot(start, (mandatory(1, 130_000, 1), daily(2, 600_000, "monthly")), (expected,))
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 1, 2_000_000)])
    assert plan.window_end == following
    assert any(
        item.tier == "P0" and item.year_month == "2026-12" and item.envelope_id == 1
        for item in plan.items
    )
    assert not any(item.tier == "P1" and item.year_month == "2026-12" for item in plan.items)
    confirmed = replace(model, expected_income=(replace(expected, is_confirmed=True),))
    after_confirmation = WaterfallStrategy().compute_plan(confirmed, [Receipt(1, 1, 2_000_000)])
    assert not any(
        item.tier == "P0" and item.year_month == "2026-12" for item in after_confirmation.items
    )


def test_shared_account_keeps_logical_stock_and_matches_reimbursement_to_existing_daily_transfer():
    start = date(2026, 11, 10)
    model = snapshot(
        start,
        (mandatory(1, 130_000, 10), daily(2, 300_000, "monthly"), fund(3, 200_000)),
        (ExpectedIncome(1, date(2026, 11, 18), 5_000_000),),
        pending_reimbursement_minor=175_000,
        daily_reimbursement_in_flight_minor=25_000,
    )
    plan = WaterfallStrategy().compute_plan(model, [Receipt(10, 1, 2_000_000)])
    assert all(transfer.account_from_id != transfer.account_to_id for transfer in plan.transfers)
    assert {line.account_role: line.amount_minor for line in plan.retained} == {
        "gateway": 130_000,
        "sinking_funds": 200_000,
    }
    card_transfer = next(transfer for transfer in plan.transfers if transfer.account_to_id == 2)
    assert (card_transfer.amount_minor, card_transfer.reimbursement_minor) == (450_000, 150_000)
    assert plan.reimbursement_minor == 150_000
    assert (
        sum(line.amount_minor for line in plan.retained)
        + sum(line.amount_minor - line.reimbursement_minor for line in plan.transfers)
        == plan.total_income_minor
    )


def test_multiple_origins_are_grouped_without_origin_roundtrips():
    day = date(2026, 11, 10)
    model = snapshot(
        day,
        (mandatory(1, 100, 10), daily(2, 200, "monthly")),
        (ExpectedIncome(1, day.replace(day=12), 10_000),),
    )
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 2, 250), Receipt(2, 1, 250)])
    assert {(line.account_id, line.amount_minor) for line in plan.retained} == {(1, 100), (2, 200)}
    assert {
        (line.account_from_id, line.account_to_id, line.amount_minor) for line in plan.transfers
    } == {
        (1, 3, 150),
        (2, 3, 50),
    }
    assert sum(item.amount_minor for item in plan.items) == 500


def test_existing_prefunding_and_receipts_do_not_count_twice_in_gap_projection():
    day = date(2026, 11, 28)
    expected = (ExpectedIncome(1, date(2026, 12, 29), 10_000),)
    model = snapshot(day, (mandatory(1, 5_000, 2),), expected, gap_reserved_minor=2_000)
    model = replace(
        model,
        states=(
            EnvelopeState(1, "2026-11", 5_000, allocated_minor=5_000, spent_minor=5_000),
            EnvelopeState(1, "2026-12", 5_000, allocated_minor=1_000),
        ),
    )
    assert projected_cashflow(model).gap_minor == 2_000
    assert projected_cashflow(model, [(1, "2026-12", 4_000)]).gap_minor == 0


def test_gap_reserve_only_covers_the_shortfall_left_by_monthly_allocations():
    day = date(2026, 12, 2)
    expected = (
        ExpectedIncome(1, date(2026, 12, 4), 1_000),
        ExpectedIncome(1, date(2027, 1, 2), 10_000),
    )
    model = snapshot(day, (mandatory(1, 10_000, 5),), expected)
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 1, 25_000)])
    assert plan.future_gap_reserve_minor == 0
    assert {(item.target_type, item.amount_minor) for item in plan.items} == {
        ("envelope", 10_000),
        ("savings", 15_000),
    }


def test_gap_reserve_protects_next_month_after_funding_the_current_bill():
    day = date(2026, 12, 2)
    expected = (
        ExpectedIncome(1, date(2026, 12, 4), 1_000),
        ExpectedIncome(1, date(2027, 1, 9), 10_000),
    )
    model = snapshot(day, (mandatory(1, 10_000, 5),), expected)
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 1, 25_000)])
    assert plan.future_gap_reserve_minor == 9_000
    assert {(item.target_type, item.amount_minor) for item in plan.items} == {
        ("gap_reserve", 9_000),
        ("envelope", 10_000),
        ("savings", 6_000),
    }


def test_daily_purchase_uses_its_budget_from_its_actual_date_forward():
    start = date(2026, 11, 1)
    day = start.replace(day=20)
    model = snapshot(
        start,
        (daily(1, 30_000, "monthly"),),
        (ExpectedIncome(1, start.replace(day=5), 100_000),),
    )
    original = projected_cashflow(model, days=29)
    simulated = projected_cashflow(model, days=29, daily_purchase=DailyPurchase(1, day, 19_000))
    assert simulated.points[:19] == original.points[:19]
    assert simulated.points[1].closing_minor == -2_000
    assert simulated.points[19].closing_minor == original.points[19].closing_minor - 18_000
    assert simulated.points[-1].closing_minor == original.points[-1].closing_minor - 8_000


def test_already_paid_bill_does_not_take_urgent_priority_again():
    day = date(2026, 11, 3)
    model = snapshot(
        day, (mandatory(1, 5_000, 2),), (ExpectedIncome(1, day.replace(day=18), 100_000),)
    )
    model = replace(model, states=(EnvelopeState(1, "2026-11", 5_000, spent_minor=5_000),))
    plan = WaterfallStrategy().compute_plan(model, [Receipt(1, 1, 10_000)])
    assert not any(item.tier == "P0" and item.envelope_id == 1 for item in plan.items)


def test_delayed_rent_changes_reliable_window_and_reveals_shortfall_on_the_19th():
    day = date(2026, 5, 2)
    salary = ExpectedIncome(2, date(2026, 5, 20), 4_000_000)
    original = ExpectedIncome(1, date(2026, 5, 18), 4_000_000)
    delayed = replace(original, date=date(2026, 5, 25))
    model = snapshot(
        day, (mandatory(1, 400_000, 19),), (original, salary), gateway_free_minor=100_000
    )
    changed = replace(model, expected_income=(delayed, salary))
    assert projected_cashflow(model).gap_minor == 0
    forecast = projected_cashflow(changed)
    assert forecast.gap_minor == 300_000
    assert next(point.day for point in forecast.points if point.minimum_minor < 0) == date(
        2026, 5, 19
    )
    assert len(forecast.points) == 46
    receipts = [Receipt(1, 1, 1_000_000)]
    assert WaterfallStrategy().compute_plan(model, receipts).window_end == original.date
    assert WaterfallStrategy().compute_plan(changed, receipts).window_end == salary.date


def test_cashflow_conservatively_orders_same_day_unknown_income_after_bills():
    day = date(2026, 11, 1)
    bill = CashEvent(day, "mandatory", -500, 1)
    income = CashEvent(day, "income", 700, 2)
    living = CashEvent(day, "daily", -100, 3)
    assert forecast_timeline(day, 0, (income, bill)).gap_minor == 500
    assert forecast_timeline(day, 0, (replace(income, is_confirmed=True), bill)).gap_minor == 0
    assert forecast_timeline(day, 0, (income, bill, living)).gap_minor == 500


def test_expected_range_advances_to_remaining_day_and_does_not_invent_a_late_receipt():
    day = date(2026, 11, 2)
    income = expected_month_income(1, day, 2_500_000, 2, 3, as_of=day)
    assert income is not None and income.date == date(2026, 11, 3)
    assert expected_month_income(1, day, 2_500_000, 2, 3, as_of=day.replace(day=3)) is None
    late = expected_month_income(1, day, 2_500_000, 2, 3, as_of=day, actual_day=day.replace(day=9))
    assert late is not None and late.is_confirmed and late.date.day == 9


def _monthly_profile() -> tuple[Envelope, ...]:
    bills = [
        (1000, 2),
        (10000, 7),
        (1000, 11),
        (2500, 21),
        (1800, 21),
        (700, 22),
        (500, 24),
        (6000, 25),
        (1500, 28),
        (4000, 30),
    ]
    return (
        *(mandatory(index, amount * 100, due) for index, (amount, due) in enumerate(bills, 1)),
        daily(11, 2_000_000, "monthly_soft_weekly"),
        daily(12, 600_000, "strict_weekly"),
        daily(13, 260_000, "strict_weekly_fixed", 60_000),
        daily(14, 700_000, "monthly"),
        daily(15, 250_000, "monthly"),
        daily(16, 200_000, "monthly"),
        *(
            fund(index, amount * 100)
            for index, amount in enumerate([1500, 2500, 2500, 4000, 5000], 17)
        ),
    )


def _simulate_month(with_extra: bool, with_goal: bool) -> tuple[int, int]:
    base = [(2, 6_000_000), (18, 4_000_000), (20, 4_000_000)]
    entries = [*(base + [(4, 3_000_000)] if with_extra else base)]
    entries.sort()
    expected = (
        *(
            ExpectedIncome(index, date(2026, 12, day), amount)
            for index, (day, amount) in enumerate(base, 1)
        ),
        *(
            ExpectedIncome(index, date(2027, 1, day), amount)
            for index, (day, amount) in enumerate(base, 1)
        ),
        ExpectedIncome(4, date(2027, 1, 4), 3_000_000, False),
    )
    model = snapshot(date(2026, 12, 2), _monthly_profile(), expected)
    states = {}
    goal_funded = savings = reserve = 0
    plan_total = 0
    for index, (day, amount) in enumerate(entries, 1):
        goals = (Goal(1, "2026-12", 2_000_000, funded_minor=goal_funded),) if with_goal else ()
        model = replace(
            model,
            as_of=date(2026, 12, day),
            states=tuple(states.values()),
            gap_reserved_minor=reserve,
            goals=goals,
        )
        plan = WaterfallStrategy().compute_plan(model, [Receipt(index, 1, amount)])
        assert sum(item.amount_minor for item in plan.items) == amount
        assert plan.future_gap_reserve_minor == 0
        plan_total += plan.total_income_minor
        reserve += plan.future_gap_reserve_minor
        for item in plan.items:
            if item.target_type == "savings":
                savings += item.amount_minor
            elif item.target_type == "one_off_goal":
                goal_funded += item.amount_minor
            elif item.envelope_id is not None:
                envelope = next(
                    envelope for envelope in model.envelopes if envelope.id == item.envelope_id
                )
                key = (envelope.id, item.year_month)
                state = states.get(key, EnvelopeState(*key, envelope.monthly_plan_minor))
                states[key] = replace(
                    state, allocated_minor=state.allocated_minor + item.amount_minor
                )
    assert plan_total == (17_000_000 if with_extra else 14_000_000)
    assert (
        savings
        == plan_total
        - sum(state.allocated_minor for state in states.values())
        - goal_funded
        - reserve
    )
    assert sum(
        state.allocated_minor for state in states.values() if state.year_month == "2026-12"
    ) == sum(e.monthly_plan_minor for e in _monthly_profile())
    return savings, goal_funded


def test_full_and_reduced_income_fund_month_without_gaps_and_move_all_remaining_to_savings():
    full, _ = _simulate_month(True, False)
    stable, _ = _simulate_month(False, False)
    assert stable > 0 and full - stable == 3_000_000


def test_december_goal_is_fully_financed_and_lower_than_p0_p1():
    stable, _ = _simulate_month(False, False)
    after_goal, funded = _simulate_month(False, True)
    assert funded == 2_000_000 and stable - after_goal == 2_000_000


def test_repeat_receipt_and_missing_account_bindings_fail():
    day = date(2026, 12, 1)
    model = snapshot(day, (), (ExpectedIncome(1, day.replace(day=2), 10_000),))
    receipt = Receipt(1, 1, 100)
    with pytest.raises(ValueError, match="only once"):
        WaterfallStrategy().compute_plan(model, [receipt, receipt])
    with pytest.raises(ValueError, match="Missing primary account"):
        WaterfallStrategy().compute_plan(replace(model, role_accounts={}), [receipt])


@pytest.mark.parametrize(
    ("carry", "expected"), [(470_000, 30_000), (500_000, 0), (510_000, 0), (0, 200_000)]
)
def test_fund_ceiling_sends_excess_to_savings(carry, expected):
    gifts = replace(fund(1, 200_000), slug="gifts_flowers", fund_limit_minor=500_000)
    budget = snapshot(date(2026, 12, 5), (gifts,), (), prior_funds={1: carry})
    plan = WaterfallStrategy().compute_plan(budget, [Receipt(1, 1, 300_000)])
    assert sum(i.amount_minor for i in plan.items if i.tier == "P4") == expected
    assert sum(i.amount_minor for i in plan.items if i.tier == "P5") == 300_000 - expected


def test_soon_goal_precedes_undated_goal_without_becoming_a_bill():
    budget = snapshot(
        date(2026, 12, 23),
        (),
        (ExpectedIncome(1, date(2027, 1, 6), 500000),),
        goals=(Goal(1, "2026-12", 200000), Goal(2, "2027-01", 100000, preferred_day=2)),
    )
    plan = WaterfallStrategy().compute_plan(budget, [Receipt(1, 1, 100000)])
    assert [(i.tier, i.goal_id, i.amount_minor) for i in plan.items] == [("P2", 2, 100000)]


def test_single_health_visit_is_reschedulable_and_does_not_change_february():
    from app.domain.cashflow import bill_occurrences
    from app.domain.models import BillAdjustment

    health = replace(mandatory(1, 1_500_000, 7), slug="health_fixed")
    single = BillAdjustment(1, "2027-01", date(2027, 1, 24), False, 0)
    state = EnvelopeState(1, "2027-01", 750_000)
    budget = replace(
        snapshot(date(2027, 1, 4), (health,), (ExpectedIncome(1, date(2027, 1, 18), 2_000_000),)),
        states=(state,),
        bill_adjustments=(single,),
    )
    events = bill_occurrences(budget, date(2027, 2, 28))
    assert [(e.due_on, e.scheduled_minor) for e in events] == [
        (date(2027, 1, 24), 750_000),
        (date(2027, 2, 7), 750_000),
        (date(2027, 2, 21), 750_000),
    ]
    for paid in (False, True):
        plan = WaterfallStrategy().compute_plan(
            replace(budget, bill_adjustments=(replace(single, is_paid=paid),)),
            [Receipt(1, 1, 1_500_000)],
        )
        assert sum(item.amount_minor for item in plan.items if item.envelope_id == 1) == (
            0 if paid else 750_000
        )
