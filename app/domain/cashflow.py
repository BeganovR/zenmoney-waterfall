from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta

from app.budget_config import subscriptions
from app.domain.models import BudgetSnapshot, Envelope, EnvelopeState, ExpectedIncome
from app.domain.weekly import DAY, date_in_month, month_end, month_key, month_start, prorated_target

INCOME_DATE_TOLERANCE = timedelta(days=4)


@dataclass(frozen=True, slots=True)
class CashEvent:
    day: date
    kind: str
    amount_minor: int
    entity_id: int
    is_confirmed: bool = False
    key: str | None = None
    scheduled_minor: int | None = None
    name: str | None = None
    is_reliable: bool = False
    is_paid: bool = False
    due_on: date | None = None
    fully_reserved: bool = False


@dataclass(frozen=True, slots=True)
class CashflowPoint:
    day: date
    opening_minor: int
    minimum_minor: int
    closing_minor: int
    events: tuple[CashEvent, ...]


@dataclass(frozen=True, slots=True)
class Forecast:
    points: tuple[CashflowPoint, ...]
    minimum_minor: int

    @property
    def gap_minor(self) -> int:
        return max(0, -self.minimum_minor)


@dataclass(frozen=True, slots=True)
class DailyPurchase:
    envelope_id: int
    day: date
    amount_minor: int


def forecast_timeline(
    start: date,
    opening_minor: int,
    events: Iterable[CashEvent],
    *,
    days: int = 45,
    income_first: bool = False,
) -> Forecast:
    if days < 0:
        raise ValueError("Forecast horizon must be non-negative")
    by_day: dict[date, list[CashEvent]] = {}
    for event in events:
        by_day.setdefault(event.day, []).append(event)
    balance = opening_minor
    minimum = balance
    points = []
    priority = {"credit_card_payoff": 1, "mandatory": 1, "expense": 1, "income": 2, "daily": 3}
    if income_first:
        priority.update(income=0, mandatory=2, expense=2)
    for offset in range(days + 1):
        day = start + offset * DAY
        ordered = sorted(
            by_day.get(day, ()),
            key=lambda event: (
                0 if event.is_confirmed and not income_first else priority[event.kind],
                event.entity_id,
                event.key or "",
            ),
        )
        opening = low = balance
        for event in ordered:
            balance += event.amount_minor
            low = min(low, balance)
        minimum = min(minimum, low)
        points.append(CashflowPoint(day, opening, low, balance, tuple(ordered)))
    return Forecast(tuple(points), minimum)


def next_reliable_income(snapshot: BudgetSnapshot) -> tuple[date, bool]:
    upcoming = [
        income
        for income in snapshot.expected_income
        if income.date > snapshot.as_of and income.is_reliable
    ]
    if not upcoming:
        return snapshot.as_of + 46 * DAY, False
    first = min(income.date for income in upcoming)
    return first, any(income.is_confirmed for income in upcoming if income.date == first)


def state_for(
    states: dict[tuple[int, str], EnvelopeState],
    envelope_id: int,
    month: str,
    default_plan: int,
) -> EnvelopeState:
    return states.get((envelope_id, month), EnvelopeState(envelope_id, month, default_plan))


@dataclass(frozen=True, slots=True)
class BillOccurrence:
    envelope: Envelope
    year_month: str
    day: date
    due_on: date
    installment: int
    scheduled_minor: int
    unpaid_minor: int

    @property
    def payment_due_minor(self) -> int:
        if self.envelope.slug == "subscriptions":
            return max(
                0,
                self.unpaid_minor
                - max(0, self.scheduled_minor - sum(subscriptions().values()) * 100),
            )
        return self.unpaid_minor

    @property
    def key(self) -> str:
        key = f"bill:{self.envelope.id}:{self.year_month}"
        return f"{key}:{self.installment}" if self.envelope.slug == "health_fixed" else key

    @property
    def is_paid(self) -> bool:
        return self.unpaid_minor == 0


def bill_installments(envelope: Envelope, plan_minor: int) -> tuple[tuple[int, int], ...]:
    if envelope.due_day is None:
        return ()
    if envelope.slug == "health_fixed":
        first = plan_minor // 2
        return ((envelope.due_day, first), (min(31, envelope.due_day + 14), plan_minor - first))
    return ((envelope.due_day, plan_minor),)


def bill_occurrences(snapshot: BudgetSnapshot, end: date) -> tuple[BillOccurrence, ...]:
    start = snapshot.as_of
    months = set()
    month = month_start(start)
    while month <= end:
        months.add(month_key(month))
        month = month_end(month) + DAY
    adjustments = {
        (adjustment.envelope_id, adjustment.year_month, adjustment.installment): adjustment
        for adjustment in snapshot.bill_adjustments
    }
    shifted_ids = {
        key
        for key, adjustment in adjustments.items()
        if adjustment.scheduled_date is not None and start <= adjustment.scheduled_date <= end
    }
    bills = []
    states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
    for envelope in snapshot.envelopes:
        if envelope.layer != "mandatory" or envelope.due_day is None:
            continue
        keys = months | {key[1] for key in shifted_ids if key[0] == envelope.id}
        for key in sorted(keys):
            month = date.fromisoformat(f"{key}-01")
            state = state_for(states, envelope.id, key, envelope.monthly_plan_minor)
            spent = state.spent_minor
            # Installment zero represents the entire month on a single reschedulable date.
            single = adjustments.get((envelope.id, key, 0))
            schedule = (
                [(0, (envelope.due_day, state.plan_minor))]
                if single and envelope.slug == "health_fixed"
                else enumerate(bill_installments(envelope, state.plan_minor), 1)
            )
            for installment, (due_day, scheduled) in schedule:
                adjustment = adjustments.get((envelope.id, key, installment))
                day = (
                    adjustment.scheduled_date
                    if adjustment and adjustment.scheduled_date
                    else date_in_month(month, due_day)
                )
                applied = min(spent, scheduled)
                spent -= applied
                unpaid = 0 if adjustment and adjustment.is_paid else scheduled - applied
                # Inactive installments in a shifted prior month must not reopen old bills.
                if day <= end and (key in months or (envelope.id, key, installment) in shifted_ids):
                    bills.append(
                        BillOccurrence(
                            envelope, key, max(start, day), day, installment, scheduled, unpaid
                        )
                    )
    return tuple(bills)


FORECAST_DAYS = 45


def projected_cashflow(
    snapshot: BudgetSnapshot,
    prefunding: Iterable[tuple[int, str, int]] = (),
    *,
    days: int = FORECAST_DAYS,
    display: bool = False,
    daily_purchase: DailyPurchase | None = None,
    credit_card_funded_minor: int = 0,
    rollover_carry: Mapping[int, int] | None = None,
) -> Forecast:
    start = snapshot.as_of
    end = start + days * DAY
    states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
    plan_by_id = {envelope.id: envelope.monthly_plan_minor for envelope in snapshot.envelopes}
    for envelope_id, month, amount in prefunding:
        state = state_for(states, envelope_id, month, plan_by_id[envelope_id])
        states[envelope_id, month] = replace(state, allocated_minor=state.allocated_minor + amount)
    opening = snapshot.gateway_free_minor + snapshot.gap_reserved_minor
    events = [
        CashEvent(
            income.date,
            "income",
            income.amount_minor
            if income.is_reliable and (income.date > start or not income.is_confirmed)
            else 0,
            income.source_id,
            income.is_confirmed,
            key=f"income:{income.source_id}:{income.year_month or month_key(income.date)}",
            scheduled_minor=income.amount_minor,
            is_reliable=income.is_reliable,
            is_paid=income.is_confirmed,
        )
        for income in snapshot.expected_income
        if start <= income.date <= end
        and (display or (income.is_reliable and (income.date > start or not income.is_confirmed)))
    ]
    debt = max(0, snapshot.credit_card_outstanding_minor - credit_card_funded_minor)
    if debt:
        payoff_day = start
        if display:
            next_income, _ = next_reliable_income(snapshot)
            if any(event.day == next_income and event.is_reliable for event in events):
                payoff_day = next_income
        events.append(
            CashEvent(
                payoff_day,
                "credit_card_payoff",
                -debt,
                snapshot.role_accounts["credit_card_pool"],
                key="credit_card_payoff",
                scheduled_minor=debt,
                name="Погашение кредитки",
            )
        )
    reserved: dict[tuple[int, str], int] = {}
    for bill in sorted(bill_occurrences(snapshot, end), key=lambda bill: bill.due_on):
        envelope, key, due = bill.envelope, bill.year_month, bill.day
        state = state_for(states, envelope.id, key, envelope.monthly_plan_minor)
        unpaid = bill.unpaid_minor
        net_rollover = display and envelope.rollover and rollover_carry is not None
        carry = (
            rollover_carry.get(envelope.id, 0) if net_rollover and key == month_key(start) else 0
        )
        account = (envelope.id, key)
        available = reserved.get(account, max(0, state.available_minor + carry))
        funded = min(unpaid, available)
        reserved[account] = available - funded
        show_gross = display and not net_rollover
        if show_gross:
            opening += funded
        necessary = unpaid if show_gross else unpaid - funded
        if necessary or show_gross or (display and not unpaid):
            events.append(
                CashEvent(
                    due,
                    "mandatory",
                    -necessary,
                    envelope.id,
                    key=bill.key,
                    scheduled_minor=(necessary if net_rollover else unpaid) or bill.scheduled_minor,
                    is_paid=unpaid == 0,
                    due_on=bill.due_on,
                    fully_reserved=0 < unpaid == funded,
                )
            )
    events.extend(
        CashEvent(
            max(start, expense.day),
            "expense",
            -expense.amount_minor if not expense.is_paid else 0,
            0,
            key=expense.key,
            scheduled_minor=expense.amount_minor,
            name=expense.name,
            is_paid=expense.is_paid,
        )
        for expense in snapshot.forecast_expenses
        if expense.day <= end and (not expense.is_paid or display and expense.day >= start)
    )
    month = month_start(start)
    while month <= end:
        key = month_key(month)
        first_day = max(start, month)
        last_day = min(end, month_end(month))
        for envelope in snapshot.envelopes:
            state = state_for(states, envelope.id, key, envelope.monthly_plan_minor)
            if envelope.layer == "daily":
                budget_already_used = max(0, state.spent_minor)
                available = max(0, state.available_minor)
                purchase_credit = 0
                day = first_day
                while day <= last_day:
                    expected_to_date = prorated_target(state.plan_minor, day)
                    expected_before = (
                        prorated_target(state.plan_minor, day - DAY) if day.day > 1 else 0
                    )
                    planned_use = max(
                        0, expected_to_date - max(expected_before, budget_already_used)
                    )
                    purchase = (
                        daily_purchase.amount_minor
                        if daily_purchase
                        and daily_purchase.envelope_id == envelope.id
                        and daily_purchase.day == day
                        else 0
                    )
                    purchase_credit += purchase
                    overlap = min(purchase_credit, planned_use)
                    purchase_credit -= overlap
                    planned_use += purchase - overlap
                    covered = min(available, planned_use)
                    available -= covered
                    if planned_use > covered:
                        events.append(CashEvent(day, "daily", covered - planned_use, envelope.id))
                    day += DAY
        month = month_end(month) + DAY
    return forecast_timeline(start, opening, events, days=days, income_first=display)


def income_occurrence_month(
    paid_on: date, expected_day: int, expected_day_end: int | None
) -> date | None:
    current = month_start(paid_on)
    candidates = []
    for month in (current, month_start(current - DAY), month_end(current) + DAY):
        first = date_in_month(month, expected_day)
        last = date_in_month(month, expected_day_end or expected_day)
        distance = max(first - paid_on, paid_on - last, timedelta(0))
        if distance <= INCOME_DATE_TOLERANCE:
            candidates.append((distance, month != current, month))
    return min(candidates)[2] if candidates else None


def expected_month_income(
    source_id: int,
    month: date,
    amount_minor: int,
    expected_day: int,
    expected_day_end: int | None,
    *,
    as_of: date,
    is_reliable: bool = True,
    actual_day: date | None = None,
) -> ExpectedIncome | None:
    if actual_day is not None:
        return ExpectedIncome(
            source_id, actual_day, amount_minor, is_reliable, True, month_key(month)
        )
    earliest = date_in_month(month, expected_day)
    latest = date_in_month(month, expected_day_end or expected_day)
    candidate = max(earliest, as_of + DAY)
    if candidate > latest:
        return None
    return ExpectedIncome(
        source_id, candidate, amount_minor, is_reliable, year_month=month_key(month)
    )
