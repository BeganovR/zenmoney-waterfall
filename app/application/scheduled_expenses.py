from collections import defaultdict
from datetime import timedelta
from hashlib import blake2b

from sqlalchemy import func, select

from app.domain.ledger import Posting
from app.infrastructure.db.models import (
    allocation_plan_items,
    allocation_plans,
    audit_log,
    ledger_entries,
    timeline_overrides,
)

RESERVE_NOTE = "gateway_gap_reserve"
CONFIRM_EXPENSE = "confirm_scheduled_expense"
MATCH_WINDOW = timedelta(days=5)


def expense_button_id(expense) -> int:
    identity = f"{expense['event_key']}:{expense['title']}:{expense['scheduled_date']}:{expense['amount_minor']}"
    return int.from_bytes(blake2b(identity.encode(), digest_size=6).digest()) + 1


async def expense_matches(repo, row):
    if (
        row["tx_type"] != "expense"
        or row["outcome_minor"] <= 0
        or row["is_hold"]
        or row["is_deleted"]
        or row["missing_in_latest_sync"]
    ):
        return []
    day = row["tx_date"]
    return sorted(
        await repo.rows(
            timeline_overrides,
            timeline_overrides.c.kind == "expense",
            timeline_overrides.c.is_paid.is_(False),
            timeline_overrides.c.amount_minor == row["outcome_minor"],
            timeline_overrides.c.scheduled_date.between(day - MATCH_WINDOW, day + MATCH_WINDOW),
        ),
        key=lambda item: (abs(item["scheduled_date"] - day), item["event_key"]),
    )


async def _reserve_by_period(repo) -> dict[tuple[str, str], int]:
    items = allocation_plan_items.c
    plan = allocation_plans.c
    funded = await repo.session.execute(
        select(items.reason, items.year_month, func.sum(items.amount_minor))
        .join(allocation_plans, plan.id == items.plan_id)
        .where(
            plan.status.in_(("applied", "modified_and_applied")),
            items.target_type == "gap_reserve",
            items.reason.startswith("expense:"),
        )
        .group_by(items.reason, items.year_month)
    )
    amounts = defaultdict(int, {(event, month): int(amount) for event, month, amount in funded})
    lines = ledger_entries.c
    event_key = audit_log.c.after_state["event_key"].astext
    released = await repo.session.execute(
        select(event_key, lines.year_month, func.sum(lines.amount_minor))
        .join(audit_log, audit_log.c.id == lines.audit_log_id)
        .where(lines.note == RESERVE_NOTE, event_key.is_not(None))
        .group_by(event_key, lines.year_month)
    )
    for event, month, amount in released:
        amounts[event, month] += int(amount)
    return {key: amount for key, amount in amounts.items() if amount > 0}


async def read_expense_reserves(repo) -> dict[str, int]:
    amounts = defaultdict(int)
    for (event, _), amount in (await _reserve_by_period(repo)).items():
        amounts[event] += amount
    return dict(amounts)


async def read_gap_reserve(repo, month: str) -> int:
    lines = ledger_entries.c
    current = await repo.session.scalar(
        select(func.coalesce(func.sum(lines.amount_minor), 0)).where(
            lines.note == RESERVE_NOTE, lines.year_month >= month
        )
    )
    carry = sum(
        amount for (_, period), amount in (await _reserve_by_period(repo)).items() if period < month
    )
    return max(0, int(current) + carry)


async def expense_release_postings(repo, event_key: str, *, keep_minor: int = 0):
    reserves = {
        month: amount
        for (event, month), amount in (await _reserve_by_period(repo)).items()
        if event == event_key
    }
    remaining = max(0, sum(reserves.values()) - keep_minor)
    postings = []
    for month, reserve in sorted(reserves.items(), reverse=True):
        if not remaining:
            break
        release = min(remaining, reserve)
        postings.append(
            Posting(
                "adjustment",
                -release,
                year_month=month,
                projection_entry_type="gap_reserve",
                note=RESERVE_NOTE,
            )
        )
        remaining -= release
    return tuple(postings)


async def linked_expense(repo, raw_tx_id: int):
    decision = (
        await repo.session.execute(
            select(audit_log.c.after_state)
            .where(
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.entity_id == str(raw_tx_id),
                audit_log.c.action.in_((CONFIRM_EXPENSE, "reopen_scheduled_expense")),
            )
            .order_by(audit_log.c.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if decision and decision.get("is_paid"):
        return await repo.get(timeline_overrides, event_key=decision["event_key"])
    return None
