from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import func, select

from app.domain.ledger import Posting
from app.domain.models import Envelope, EnvelopeState
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    audit_log,
    budget_periods,
    envelope_period_state,
    envelopes,
    ledger_entries,
)


def month_of(day: date) -> str:
    return day.strftime("%Y-%m")


async def read_envelopes(repo, *, active_only: bool = True) -> tuple[Envelope, ...]:
    criteria = [envelopes.c.is_active.is_(True)] if active_only else []
    return tuple(
        Envelope(
            id=row["id"],
            slug=row["slug"],
            name=row["name"],
            layer=row["layer"],
            account_role=row["account_role"],
            monthly_plan_minor=row["monthly_plan_minor"],
            priority=row["priority"],
            due_day=row["due_day"],
            rollover=row["rollover"],
            control_mode=row["control_mode"],
            weekly_fixed_minor=row["weekly_fixed_minor"],
            date_flexibility=row["date_flexibility"],
            fund_limit_minor=row["fund_limit_minor"],
        )
        for row in await repo.rows(envelopes, *criteria, order_by=(envelopes.c.id,))
    )


async def read_states(repo, months: Iterable[str]) -> tuple[EnvelopeState, ...]:
    months = tuple(months)
    baseline = await repo.get(audit_log, idempotency_key="budget:start-baseline")
    start = baseline["after_state"]["as_of"][:7] if baseline else None
    excluded = {}
    if start in months:
        # The opening bank balances already reflect pre-baseline deficits.
        entry = ledger_entries.c
        rows = await repo.session.execute(
            select(entry.envelope_id, func.sum(entry.amount_minor))
            .join(envelopes, envelopes.c.id == entry.envelope_id)
            .where(
                entry.year_month == start,
                entry.audit_log_id < baseline["id"],
                func.coalesce(entry.projection_entry_type, entry.entry_type) == "rollover_in",
                envelopes.c.layer.in_(("mandatory", "daily")),
                envelopes.c.rollover.is_(False),
            )
            .group_by(entry.envelope_id)
        )
        excluded = {key: min(0, int(amount)) for key, amount in rows}
    return tuple(
        EnvelopeState(
            envelope_id=row["envelope_id"],
            year_month=row["year_month"],
            plan_minor=row["plan_snapshot_minor"],
            allocated_minor=row["allocated_minor"],
            spent_minor=row["spent_minor"],
            rollover_minor=row["rollover_in_minor"]
            - (excluded.get(row["envelope_id"], 0) if row["year_month"] == start else 0),
        )
        for row in await repo.rows(
            envelope_period_state,
            envelope_period_state.c.year_month.in_(months),
            order_by=(envelope_period_state.c.year_month, envelope_period_state.c.envelope_id),
        )
    )


async def read_prior_rollover_balances(repo, month: str) -> dict[int, int]:
    state = envelope_period_state.c
    available = state.rollover_in_minor + state.allocated_minor - state.spent_minor
    result = await repo.session.execute(
        select(state.envelope_id, func.sum(available))
        .select_from(envelope_period_state.join(budget_periods).join(envelopes))
        .where(state.year_month < month, budget_periods.c.status == "open", envelopes.c.rollover)
        .group_by(state.envelope_id)
    )
    return {envelope_id: int(amount) for envelope_id, amount in result}


async def ensure_states(repo, months: Iterable[str]) -> None:
    periods = sorted(set(months))
    await repo.lock_financial_state(periods)
    definitions = await repo.rows(envelopes, order_by=(envelopes.c.id,))
    for month in periods:
        for definition in definitions:
            await repo.ensure(
                envelope_period_state,
                conflict=("year_month", "envelope_id"),
                year_month=month,
                envelope_id=definition["id"],
                plan_snapshot_minor=definition["monthly_plan_minor"],
            )


async def account_roles(repo, account_id: int | None) -> frozenset[str]:
    if account_id is None:
        return frozenset()
    rows = await repo.rows(account_role_bindings, account_role_bindings.c.account_id == account_id)
    return frozenset(row["role"] for row in rows)


async def primary_accounts(repo) -> dict[str, int]:
    bindings = await repo.rows(
        account_role_bindings.join(accounts),
        account_role_bindings.c.is_primary.is_(True),
        accounts.c.is_active.is_(True),
    )
    return {row["role"]: row["account_id"] for row in bindings}


async def existing_action(repo, key: str) -> Mapping[str, Any] | None:
    if not key.strip():
        raise ValueError("An idempotency key is required")
    return await repo.get(audit_log, idempotency_key=key)


async def audit(
    repo,
    *,
    actor: str,
    entity_type: str,
    entity_id: int | str,
    action: str,
    before: dict | None = None,
    after: dict | None = None,
    reason: str | None = None,
    key: str | None = None,
) -> int:
    row = await repo.insert(
        audit_log,
        actor=actor,
        entity_type=entity_type,
        entity_id=str(entity_id),
        action=action,
        before_state=before,
        after_state=after,
        reason=reason,
        idempotency_key=key,
    )
    return row["id"]


async def net_reimbursement(repo) -> int:
    effect = func.coalesce(ledger_entries.c.projection_entry_type, ledger_entries.c.entry_type)
    statement = select(func.coalesce(func.sum(ledger_entries.c.amount_minor), 0)).where(
        effect.in_(("reimbursement_accrued", "reimbursement_settled"))
    )
    return int(await repo.session.scalar(statement))


async def goal_posting_totals(repo, goal_id: int | None = None) -> dict[int, tuple[int, int]]:
    return {
        target_id: (totals.funded_minor, totals.spent_minor)
        for target_id, totals in (await goal_posting_breakdown(repo, goal_id)).items()
    }


@dataclass(frozen=True, slots=True)
class GoalPostingTotals:
    funded_minor: int = 0
    gross_spent_minor: int = 0
    refunded_minor: int = 0

    @property
    def spent_minor(self) -> int:
        return self.gross_spent_minor - self.refunded_minor


async def goal_posting_breakdown(repo, goal_id: int | None = None) -> dict[int, GoalPostingTotals]:
    target = ledger_entries.c.one_off_goal_id
    effect = func.coalesce(ledger_entries.c.projection_entry_type, ledger_entries.c.entry_type)
    amount = ledger_entries.c.amount_minor
    statement = (
        select(
            target,
            func.coalesce(func.sum(amount).filter(effect == "allocation"), 0),
            func.coalesce(func.sum(amount).filter(effect == "expense"), 0),
            -func.coalesce(func.sum(amount).filter(effect == "refund"), 0),
        )
        .where(target.is_not(None) if goal_id is None else target == goal_id)
        .group_by(target)
    )
    return {
        target_id: GoalPostingTotals(int(funded), int(gross), int(refunded))
        for target_id, funded, gross, refunded in await repo.session.execute(statement)
    }


async def write_postings(
    repo,
    postings: Iterable[Posting],
    *,
    audit_id: int,
    day: date,
    raw_tx_id: int | None = None,
    plan_id: int | None = None,
    note: str | None = None,
    batch: str = "",
    reversal_dates: Mapping[int, date] | None = None,
) -> None:
    projection = {
        "allocation": "allocated_minor",
        "expense": "spent_minor",
        "refund": "spent_minor",
        "rollover_in": "rollover_in_minor",
        "rollover_out": "rollover_in_minor",
    }
    reimbursements: set[str] = set()
    for index, posting in enumerate(postings):
        if posting.amount_minor == 0:
            continue
        month = posting.year_month or month_of(day)
        await repo.insert(
            ledger_entries,
            idempotency_key=f"{audit_id}:{batch}:{index}",
            year_month=month,
            raw_tx_id=raw_tx_id,
            allocation_plan_id=plan_id,
            envelope_id=posting.envelope_id,
            one_off_goal_id=posting.goal_id,
            entry_type=posting.entry_type,
            amount_minor=posting.amount_minor,
            note=note or getattr(posting, "note", None),
            reverses_entry_id=posting.reverses_entry_id,
            projection_entry_type=posting.projection_entry_type,
            audit_log_id=audit_id,
            effective_date=(reversal_dates or {}).get(posting.reverses_entry_id, day),
        )
        effect = posting.projection_entry_type or posting.entry_type
        if posting.envelope_id is not None and effect in projection:
            column_name = projection[effect]
            column = envelope_period_state.c[column_name]
            updated = await repo.update(
                envelope_period_state,
                envelope_period_state.c.year_month == month,
                envelope_period_state.c.envelope_id == posting.envelope_id,
                **{column_name: column + posting.amount_minor},
            )
            if not updated:
                raise RuntimeError("Ledger posting has no locked envelope state")
        if effect in ("reimbursement_accrued", "reimbursement_settled"):
            reimbursements.add(month)
    if reimbursements:
        pending = max(0, await net_reimbursement(repo))
        for month in sorted(reimbursements):
            await repo.update(
                budget_periods,
                budget_periods.c.year_month == month,
                pending_reimbursement_minor=pending,
            )


async def active_postings(repo, raw_tx_id: int) -> list[Mapping[str, Any]]:
    entries = await repo.rows(
        ledger_entries,
        ledger_entries.c.raw_tx_id == raw_tx_id,
        order_by=(ledger_entries.c.id,),
    )
    reversed_ids = {row["reverses_entry_id"] for row in entries if row["reverses_entry_id"]}
    return [
        row for row in entries if row["entry_type"] != "reversal" and row["id"] not in reversed_ids
    ]


def as_posting(row: Mapping[str, Any]) -> Posting:
    return Posting(
        entry_type=row["entry_type"],
        amount_minor=row["amount_minor"],
        envelope_id=row["envelope_id"],
        year_month=row["year_month"],
        projection_entry_type=row["projection_entry_type"],
        goal_id=row["one_off_goal_id"],
    )
