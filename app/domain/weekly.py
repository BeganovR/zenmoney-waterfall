from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.domain.models import Envelope, EnvelopeState
from app.domain.money import round_ratio

DAY = timedelta(days=1)
PRORATED_WEEKLY = frozenset({"strict_weekly", "monthly_soft_weekly"})


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def month_key(day: date) -> str:
    return day.isoformat()[:7]


def date_in_month(day: date, day_of_month: int) -> date:
    if not 1 <= day_of_month <= 31:
        raise ValueError("Invalid day of month")
    return day.replace(day=min(day_of_month, month_end(day).day))


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def budget_week_end(day: date) -> date:
    return min(week_start(day) + 6 * DAY, month_end(day))


def accounting_date(instant: datetime, timezone: str = "Europe/Moscow") -> date:
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("An explicit timezone is required")
    return instant.astimezone(ZoneInfo(timezone)).date()


def prorated_target(plan_minor: int, covered_through: date) -> int:
    return round_ratio(plan_minor * covered_through.day, month_end(covered_through).day)


def _prorated_week_budget(plan_minor: int, day: date) -> tuple[date, date, int]:
    monday = week_start(day)
    start = max(monday, month_start(day))
    end = budget_week_end(day)
    days = (end - start).days + 1
    return start, end, round_ratio(plan_minor * days, month_end(day).day, 100)


def window_target(envelope: Envelope, plan_minor: int, through: date) -> int:
    if envelope.control_mode == "strict_weekly_fixed":
        monday = week_start(through)
        weeks = (monday - week_start(month_start(through))).days // 7 + 1
        return min(plan_minor, weeks * (envelope.weekly_fixed_minor or 0))
    if envelope.control_mode in PRORATED_WEEKLY:
        total = 0
        day = month_start(through)
        while day <= through:
            _, end, amount = _prorated_week_budget(plan_minor, day)
            if end == month_end(through):
                return plan_minor
            total += amount
            day = end + DAY
        return min(plan_minor, total)
    return prorated_target(plan_minor, through)


@dataclass(frozen=True, slots=True)
class WeeklyStatus:
    week_start: date
    week_end: date
    budget_minor: int
    spent_minor: int
    remaining_minor: int
    effective_remaining_minor: int
    alert: str | None


def weekly_status(
    envelope: Envelope,
    state: EnvelopeState,
    day: date,
    activity: Iterable[tuple[date, int]],
) -> WeeklyStatus:
    if state.envelope_id != envelope.id or state.year_month != month_key(day):
        raise ValueError("Envelope state must match the requested envelope and month")
    start = week_start(day)
    end = start + 6 * DAY
    if envelope.control_mode == "strict_weekly_fixed":
        budget = envelope.weekly_fixed_minor or 0
    elif envelope.control_mode in PRORATED_WEEKLY:
        start, end, budget = _prorated_week_budget(state.plan_minor, day)
    else:
        raise ValueError("Envelope has no weekly control")
    spent = sum(amount for posted, amount in activity if start <= posted <= min(end, day))
    remaining = budget - spent
    alert = None
    if envelope.control_mode in {"strict_weekly", "strict_weekly_fixed"}:
        if spent > budget:
            alert = "over_100_percent"
        elif spent * 5 > budget * 4:
            alert = "over_80_percent"
    return WeeklyStatus(
        start, end, budget, spent, remaining, min(remaining, state.available_minor), alert
    )
