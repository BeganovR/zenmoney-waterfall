from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from datetime import date

from sqlalchemy import select

from app.application.ledger_store import (
    audit,
    ensure_states,
    month_of,
    read_envelopes,
    read_states,
    write_postings,
)
from app.domain.ledger import Posting, calculate_month_close
from app.domain.models import Envelope
from app.domain.weekly import DAY, month_end
from app.infrastructure.db.models import audit_log, budget_periods, ledger_entries


def _last_day(month: str) -> date:
    return month_end(date.fromisoformat(f"{month}-01"))


async def lock_reconciliation_periods(repo, months: Iterable[str]) -> tuple[str, ...]:
    affected = set(months)
    closed = {
        row["year_month"]
        for row in await repo.rows(
            budget_periods,
            budget_periods.c.year_month >= min(affected),
            budget_periods.c.status == "closed",
        )
    }
    reconcile = set()
    for month in sorted(affected):
        while month in closed and month not in reconcile:
            reconcile.add(month)
            month = month_of(_last_day(month) + DAY)
            affected.add(month)
    await ensure_states(repo, affected)
    return tuple(sorted(reconcile))


async def reconcile_closed_months(
    repo, months: Iterable[str], *, cause_audit_id: int, actor: str
) -> None:
    months = tuple(months)
    if not months:
        return
    definitions = {
        envelope.id: envelope for envelope in await read_envelopes(repo, active_only=False)
    }
    for month in months:
        closure = await repo.get(
            audit_log, entity_type="budget_period", entity_id=month, action="close_month"
        )
        if closure is None:
            raise RuntimeError("The closed budget period has no closing audit")
        historical = {
            payload["id"]: Envelope(**payload)
            for payload in closure["after_state"].get("envelope_configuration", ())
        }
        rows = await repo.session.execute(
            select(ledger_entries)
            .join(audit_log, audit_log.c.id == ledger_entries.c.audit_log_id)
            .where(
                audit_log.c.entity_type == "budget_period",
                audit_log.c.entity_id == month,
                audit_log.c.action.in_(("close_month", "reconcile_closed_month")),
            )
            .order_by(ledger_entries.c.id)
        )
        existing = defaultdict(int)
        own_rollover = defaultdict(int)
        for line in rows.mappings():
            effect = line["projection_entry_type"] or line["entry_type"]
            envelope_id = line["envelope_id"]
            posted_month = line["year_month"]
            existing[(posted_month, effect, envelope_id, line["note"])] += line["amount_minor"]
            if posted_month == month and effect == "rollover_out":
                own_rollover[envelope_id] += line["amount_minor"]
        states = [
            replace(state, rollover_minor=state.rollover_minor - own_rollover[state.envelope_id])
            for state in await read_states(repo, (month,))
        ]
        recalculated = calculate_month_close(
            month, tuple((definitions | historical).values()), states
        )
        changes = {key: -value for key, value in existing.items()}
        for posting in recalculated.postings:
            key = (
                posting.year_month,
                posting.projection_entry_type or posting.entry_type,
                posting.envelope_id,
                posting.note,
            )
            changes[key] = changes.get(key, 0) + posting.amount_minor
        corrections = [
            Posting(
                "adjustment",
                amount,
                envelope_id,
                posted_month,
                projection_entry_type=effect,
                note=note,
            )
            for (posted_month, effect, envelope_id, note), amount in changes.items()
            if amount
        ]
        if not corrections:
            continue
        reconciliation = await audit(
            repo,
            actor=actor,
            entity_type="budget_period",
            entity_id=month,
            action="reconcile_closed_month",
            after={
                "cause_audit_id": cause_audit_id,
                "uncovered_daily_minor": recalculated.uncovered_daily_minor,
                "savings_transfer_deltas_minor": {
                    item.note: item.amount_minor
                    for item in corrections
                    if item.projection_entry_type == "savings_in"
                },
            },
            key=f"reconcile-month:{cause_audit_id}:{month}",
        )
        final_day = _last_day(month)
        for day in (final_day, final_day + DAY):
            posted_month = month_of(day)
            await write_postings(
                repo,
                (item for item in corrections if item.year_month == posted_month),
                audit_id=reconciliation,
                day=day,
                batch=posted_month,
            )
