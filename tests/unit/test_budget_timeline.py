from datetime import date, timedelta

import pytest

from app.application.budget_service import timeline_data
from app.domain.cashflow import projected_cashflow
from app.domain.models import BudgetSnapshot, Envelope, EnvelopeState, ExpectedIncome, Goal


def test_calendar_explains_reserved_cash_and_the_event_at_the_lowest_balance():
    today = date(2026, 12, 7)
    snapshot = BudgetSnapshot(
        as_of=today,
        envelopes=(
            Envelope(
                1,
                "health_fixed",
                "Регулярное здоровье",
                "mandatory",
                "gateway",
                1_500_000,
                due_day=7,
            ),
            Envelope(
                2,
                "subscriptions",
                "Подписки",
                "mandatory",
                "gateway",
                87_000,
                due_day=2,
                rollover=True,
            ),
            Envelope(3, "fund", "Фонд", "sinking_fund", "sinking_funds", 50_000),
        ),
        states=(EnvelopeState(2, "2026-12", 87_000, allocated_minor=87_000),),
        expected_income=(),
        role_accounts={"gateway": 1, "sinking_funds": 1},
        gateway_free_minor=883_100,
        goals=(Goal(4, "2026-12", 2_000_000, funded_minor=2_000_000),),
    )
    timeline = timeline_data(snapshot, 2, {}, 2_970_100, "Шлюз", goal_names={4: "Подарки друзьям"})

    assert timeline["gateway_reserved_items"] == [
        {"name": "Подарки друзьям", "amount_minor": 2_000_000},
        {"name": "Подписки", "amount_minor": 87_000},
    ]
    assert timeline["available_gateway_minor"] + timeline["gateway_reserved_minor"] == 2_970_100
    assert timeline["minimum_balance_minor"] == 133_100
    assert timeline["minimum_balance_date"] == "2026-12-07"
    assert timeline["minimum_balance_event_name"] == "Здоровье"


@pytest.mark.parametrize(
    ("day", "spent", "expected"),
    [
        (6, 0, [(7, -750_000, False), (21, -750_000, False)]),
        (6, -100_000, [(7, -850_000, False), (21, -750_000, False)]),
        (10, 750_000, [(21, -750_000, False)]),
        (10, 1_500_000, [(21, -750_000, True)]),
    ],
)
def test_health_installments_use_separate_dates_and_apply_spending_once(day, spent, expected):
    health = Envelope(1, "health_fixed", "Здоровье", "mandatory", "gateway", 1_500_000, due_day=7)
    snapshot = BudgetSnapshot(
        date(2026, 12, day),
        (health,),
        (EnvelopeState(1, "2026-12", 1_500_000, 1_320_000, spent),),
        (ExpectedIncome(1, date(2026, 12, 18), 1_000_000),),
        {"gateway": 1},
    )
    timeline = timeline_data(snapshot, 22 - day, {1: ("Аренда", None)}, 570_000, "Шлюз")
    bills = [
        event
        for window in timeline["windows"]
        for event in window["events"]
        if event["kind"] == "bill"
    ]
    assert [
        (date.fromisoformat(bill["due_on"]).day, bill["amount_minor"], bill["paid"])
        for bill in bills
    ] == expected
    assert not any(bill["overdue"] for bill in bills)
    if spent == 750_000:
        assert bills[0]["status"] == "covered_after_income"
        assert bills[0]["covered_on"] == "2026-12-18"
    if spent == 0:
        assert timeline["available_gateway_minor"] == 1_320_000
        assert bills[0]["fully_reserved"] and not bills[1]["fully_reserved"]


def test_calendar_keeps_the_first_date_when_the_opening_balance_is_already_the_minimum():
    today = date(2026, 12, 7)
    snapshot = BudgetSnapshot(
        as_of=today,
        envelopes=(),
        states=(),
        expected_income=(ExpectedIncome(1, today, 250_000),),
        role_accounts={},
        gateway_free_minor=100_000,
    )
    timeline = timeline_data(snapshot, 2, {1: ("Стипендия", None)}, 100_000, "Шлюз")

    assert timeline["minimum_balance_minor"] == 100_000
    assert timeline["minimum_balance_date"] == "2026-12-07"
    assert timeline["minimum_balance_event_name"] is None


@pytest.mark.parametrize(("opening", "shortfall"), [(8_169, 20_430), (-1_200, 29_799)])
def test_first_gap_uses_day_minimum_with_six_daily_reserves(opening, shortfall):
    today = date(2026, 12, 1)
    reserve_by_envelope = (2_000, 2_500, 3_500, 6_082, 7_000, 7_517)
    snapshot = BudgetSnapshot(
        as_of=today,
        envelopes=tuple(
            Envelope(
                index, f"daily_{index}", f"Конверт {index}", "daily", "daily_card", reserve * 31
            )
            for index, reserve in enumerate(reserve_by_envelope, 1)
        ),
        states=(),
        expected_income=(ExpectedIncome(1, date(2026, 12, 2), 1_000_000),),
        role_accounts={},
        gateway_free_minor=opening,
    )

    forecast = projected_cashflow(snapshot, days=2, display=True)
    first_negative_day = next(point for point in forecast.points if point.minimum_minor < 0)
    timeline = timeline_data(snapshot, 2, {1: ("Зарплата", None)}, opening, "Шлюз")
    first_window = timeline["windows"][0]

    assert first_negative_day.day == today
    assert len([event for event in first_negative_day.events if event.kind == "daily"]) == 6
    assert first_window["next_income_date"] == "2026-12-02"
    assert timeline["first_gap"] == {"date": today.isoformat(), "amount_minor": shortfall}
    assert timeline["first_gap"]["amount_minor"] == -first_negative_day.minimum_minor
    assert first_window["ending_balance_minor"] == first_negative_day.minimum_minor


@pytest.mark.parametrize("bill_minor", [130_000, 6_400_000])
def test_calendar_uses_payday_income_before_credit_payoff_and_bills(bill_minor):
    today = date(2026, 12, 1)
    payday = today + timedelta(days=1)
    budget = (2_200_000, 600_000, 260_000, 700_000, 250_000, 200_000)
    snapshot = BudgetSnapshot(
        as_of=today,
        envelopes=(
            Envelope(1, "vps", "VPS", "mandatory", "gateway", bill_minor, due_day=2),
            *(
                Envelope(index, f"daily_{index}", f"Конверт {index}", "daily", "daily_card", amount)
                for index, amount in enumerate(budget, 2)
            ),
        ),
        states=(),
        expected_income=(
            ExpectedIncome(1, payday, 2_500_000),
            ExpectedIncome(2, payday, 3_500_000),
        ),
        role_accounts={"credit_card_pool": 12},
        gateway_free_minor=144_071,
        credit_card_debt_minor=30_050,
    )
    sources = {1: ("Стипендия", None), 2: ("Аванс", None)}

    forecast = projected_cashflow(snapshot, days=1, display=True)
    conservative = projected_cashflow(snapshot, days=1, display=False)
    timeline = timeline_data(snapshot, 1, sources, snapshot.gateway_free_minor, "Шлюз")

    first_window, payday_window = timeline["windows"]
    assert first_window["ending_balance_minor"] == forecast.points[0].minimum_minor == 8_263
    assert first_window["daily_reserve_minor"] == 135_808
    assert [event.kind for event in forecast.points[1].events] == [
        "income",
        "income",
        "credit_card_payoff",
        "mandatory",
        *["daily"] * len(budget),
    ]
    assert conservative.points[0].closing_minor == -21_787
    assert conservative.points[0].events[0].kind == "credit_card_payoff"
    assert [e.kind for e in conservative.points[1].events[:3]] == ["mandatory", "income", "income"]
    assert [event["id"] for event in payday_window["events"]] == [
        "income:1:2026-12",
        "income:2:2026-12",
        "credit_card_payoff",
        "bill:1:2026-12",
    ]
    credit_payoff, bill = payday_window["events"][2:]
    assert credit_payoff["amount_minor"] == -30_050
    assert credit_payoff["status"] == "covered_after_income"
    assert credit_payoff["covered_on"] == bill["covered_on"] == payday.isoformat()
    if bill_minor == 130_000:
        assert bill["status"] == "covered_after_income"
        assert timeline["minimum_balance_minor"] == 8_263
        assert timeline["minimum_balance_date"] == today.isoformat()
        assert timeline["minimum_balance_event_name"] == "Пополнение карты"
        assert timeline["first_gap"] is None
    else:
        assert bill["status"] == "shortfall"
        assert timeline["first_gap"] == {
            "date": payday.isoformat(),
            "amount_minor": -forecast.points[1].minimum_minor,
        }


@pytest.mark.parametrize(("days", "reliable"), [(0, True), (1, False), (46, False)])
def test_calendar_keeps_credit_payoff_today_without_reliable_income_in_range(days, reliable):
    today = date(2026, 12, 1)
    snapshot = BudgetSnapshot(
        as_of=today,
        envelopes=(),
        states=(),
        expected_income=(ExpectedIncome(1, today + timedelta(days=1), 500_000, reliable),),
        role_accounts={"credit_card_pool": 12},
        credit_card_debt_minor=30_050,
    )

    forecast = projected_cashflow(snapshot, days=days, display=True)

    assert forecast.points[0].events[0].kind == "credit_card_payoff"
    assert forecast.points[0].minimum_minor == -30_050


def test_calendar_uses_current_month_carry_before_charging_only_the_later_shortfall():
    start = date(2026, 12, 1)
    snapshot = BudgetSnapshot(
        as_of=start,
        envelopes=(
            Envelope(1, "vps", "VPS", "mandatory", "gateway", 87_000, due_day=9, rollover=True),
        ),
        states=(EnvelopeState(1, "2026-12", 87_000, allocated_minor=7000),),
        expected_income=(),
        role_accounts={},
        gateway_free_minor=120_000,
    )
    timeline = timeline_data(snapshot, 40, {}, 207_000, "Шлюз", {1: 80_000})

    assert timeline["available_gateway_minor"] == 120_000
    window = timeline["windows"][0]
    assert [(event["id"], event["amount_minor"]) for event in window["events"]] == [
        ("bill:1:2027-01", -87_000),
    ]
    assert window["ending_balance_minor"] == timeline["minimum_balance_minor"] == 33_000
