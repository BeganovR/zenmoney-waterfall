from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.domain.ledger import (
    Posting,
    apportion,
    calculate_month_close,
    project_entries,
    reverse_posting,
    settle_reimbursement,
    spend_postings,
)
from app.domain.models import Envelope, EnvelopeState
from app.domain.money import round_ratio, to_minor
from app.domain.weekly import accounting_date, weekly_status, window_target


def test_cafes_prorate_both_month_segments_and_track_strict_alerts():
    cafes = Envelope(
        1, "cafes", "Cafes", "daily", "daily_card", 600_000, control_mode="strict_weekly"
    )
    november = date(2026, 11, 30)
    december = date(2026, 12, 3)
    activity = [(november, 17_000), (december, 110_000)]
    prior = weekly_status(
        cafes, EnvelopeState(1, "2026-11", 600_000, 30_000, 17_000), november, activity
    )
    assert prior.week_start == prior.week_end == november
    assert (prior.budget_minor, prior.effective_remaining_minor, prior.alert) == (
        20_000,
        3_000,
        "over_80_percent",
    )
    state = EnvelopeState(1, "2026-12", 600_000, 112_000, 110_000)
    first = weekly_status(cafes, state, december, activity)
    assert first.week_start == date(2026, 12, 1) and first.week_end == date(2026, 12, 6)
    assert (
        first.budget_minor,
        first.spent_minor,
        first.effective_remaining_minor,
        first.alert,
    ) == (116_100, 110_000, 2_000, "over_80_percent")
    over = weekly_status(cafes, state, december, [*activity, (december, 10_000)])
    assert over.effective_remaining_minor == -3_900 and over.alert == "over_100_percent"
    assert (
        weekly_status(
            replace(cafes, control_mode="monthly_soft_weekly"), state, december, activity
        ).alert
        is None
    )
    assert window_target(cafes, state.plan_minor, date(2026, 12, 7)) == 116_100 + 135_500


def test_fixed_week_spend_crosses_the_month_and_total_funding_caps_at_2600():
    envelope = Envelope(
        1,
        "lunch",
        "Lunch",
        "daily",
        "daily_card",
        260_000,
        control_mode="strict_weekly_fixed",
        weekly_fixed_minor=60_000,
    )
    earlier = date(2026, 11, 30)
    today = date(2026, 12, 1)
    state = EnvelopeState(1, "2026-12", 260_000, 60_000, 5_000)
    result = weekly_status(envelope, state, today, [(earlier, 45_000), (today, 5_000)])
    assert result.week_start == earlier and result.week_end == date(2026, 12, 6)
    assert (result.budget_minor, result.spent_minor, result.effective_remaining_minor) == (
        60_000,
        50_000,
        10_000,
    )
    cash_limited = weekly_status(
        envelope, replace(state, allocated_minor=10_000), today, [(earlier, 45_000), (today, 5000)]
    )
    assert cash_limited.effective_remaining_minor == 5_000
    assert window_target(envelope, state.plan_minor, date(2026, 12, 28)) == 260_000


def test_money_is_integer_minor_and_accounting_uses_configured_zone():
    assert to_minor(Decimal("12.345")) == 1235
    assert to_minor("-12.345") == -1235
    assert round_ratio(5, 2) == 3
    assert accounting_date(datetime(2026, 12, 31, 22, tzinfo=UTC)) == date(2027, 1, 1)
    with pytest.raises(TypeError):
        to_minor(12.34)
    with pytest.raises(ValueError):
        accounting_date(datetime(2026, 12, 31, 22))


def test_daily_card_fund_purchase_accrues_exact_reimbursement_and_explicit_transfer_settles():
    postings = spend_postings({4: 175_000}, {4}, is_daily_card=True, year_month="2026-11")
    assert tuple((posting.entry_type, posting.envelope_id) for posting in postings) == (
        ("expense", 4),
        ("reimbursement_accrued", 4),
    )
    assert project_entries(postings) == (0, 175_000, 0, 175_000)
    partial = settle_reimbursement(175_000, 100_000)
    final = settle_reimbursement(75_000, 100_000)
    assert partial is not None and final is not None
    assert settle_reimbursement(0, 100) is None
    assert project_entries((*postings, partial, final)) == (0, 175_000, 0, 0)
    refund = spend_postings({4: 15_000}, {4}, is_daily_card=True, is_refund=True)
    assert project_entries((*postings, *refund)) == (0, 160_000, 0, 160_000)


def test_split_apportionment_hold_change_and_reassignment_rebuild_exactly():
    original = spend_postings({1: 300_00, 2: 150_00}, {1}, is_daily_card=True)
    assert apportion(46_201, {1: 30_000, 2: 15_000}) == {1: 30_801, 2: 15_400}
    assert apportion(1, {2: 1, 1: 1}) == {1: 1, 2: 0}
    adjustments = (
        Posting("adjustment", 801, 1, projection_entry_type="expense"),
        Posting("adjustment", 801, 1, projection_entry_type="reimbursement_accrued"),
        Posting("adjustment", 400, 2, projection_entry_type="expense"),
    )
    assert project_entries((*original, *adjustments)) == (0, 46_201, 0, 30_801)
    reversals = tuple(
        reverse_posting(index, posting)
        for index, posting in enumerate((*original, *adjustments), 1)
    )
    replacement = spend_postings({3: 46_201}, {1}, is_daily_card=True)
    assert project_entries((*original, *adjustments, *reversals, *replacement)) == (0, 46_201, 0, 0)
    assert all(posting.reverses_entry_id for posting in reversals)


def test_goal_postings_preserve_targets_through_refund_and_reversal():
    goal = {4: 600_000}
    expense = spend_postings({4: 10}, (), is_daily_card=True, goal_parts=goal)
    assert [(posting.envelope_id, posting.goal_id) for posting in expense] == [
        (4, None),
        (None, 4),
        (None, 4),
    ]
    refund = spend_postings({}, (), is_daily_card=True, is_refund=True, goal_parts={4: 150_000})
    assert project_entries((*expense, *refund)) == (0, 450_010, 0, 450_000)
    reversed_refund = [reverse_posting(index, line) for index, line in enumerate(refund, 1)]
    assert all(line.goal_id == 4 and line.envelope_id is None for line in reversed_refund)
    assert project_entries((*expense, *refund, *reversed_refund)) == (0, 600_010, 0, 600_000)
    assert apportion(5, {(False, 4): 1, (True, 4): 1}) == {(False, 4): 3, (True, 4): 2}


def test_month_closure_sweeps_net_daily_savings_and_carries_fund():
    envelopes = (
        Envelope(1, "a", "A", "daily", "daily_card", 500),
        Envelope(2, "b", "B", "daily", "daily_card", 500),
        Envelope(3, "c", "C", "sinking_fund", "sinking_funds", 300, rollover=True),
        Envelope(4, "d", "D", "mandatory", "gateway", 500),
    )
    states = (
        EnvelopeState(1, "2026-12", 500, allocated_minor=300, spent_minor=100),
        EnvelopeState(2, "2026-12", 500, allocated_minor=100, spent_minor=250),
        EnvelopeState(3, "2026-12", 300, allocated_minor=300, spent_minor=150),
        EnvelopeState(4, "2026-12", 500, allocated_minor=500, spent_minor=400),
    )
    closed = calculate_month_close("2026-12", envelopes, states)
    assert closed.savings_by_role == {"daily_card": 50, "gateway": 100}
    assert closed.uncovered_daily_minor == 0
    assert tuple(posting for posting in closed.postings if posting.year_month == "2027-01") == (
        Posting("rollover_in", 150, 3, "2027-01"),
    )
    uncovered = calculate_month_close(
        "2026-12", envelopes, (replace(states[0], spent_minor=250), *states[1:])
    )
    assert uncovered.savings_by_role == {"gateway": 100} and uncovered.uncovered_daily_minor == 100
    assert (
        Posting("adjustment", -100, 2, "2027-01", projection_entry_type="rollover_in")
        in uncovered.postings
    )
