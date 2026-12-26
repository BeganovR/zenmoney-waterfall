import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from hashlib import sha256

from sqlalchemy import func, select, text

from app.application.ledger_store import (
    audit,
    ensure_states,
    existing_action,
    month_of,
    net_reimbursement,
    primary_accounts,
    read_envelopes,
    read_states,
    write_postings,
)
from app.application.review_queries import pending_review_operation
from app.domain.ledger import MonthClose, calculate_month_close
from app.domain.models import Transfer
from app.domain.weekly import DAY, month_end
from app.infrastructure.db.models import (
    accounts,
    allocation_plans,
    budget_periods,
    raw_transactions,
)


@dataclass(frozen=True, slots=True)
class ClosedMonth:
    year_month: str
    transfers: tuple[Transfer, ...]
    uncovered_daily_minor: int


@dataclass(frozen=True, slots=True)
class ClosingPreview:
    result: ClosedMonth
    fingerprint: str
    account_titles: dict[int, str]


class MonthNotReady(ValueError):
    pass


async def _check_queue(repo, month):
    first = date.fromisoformat(f"{month}-01")
    pending = await repo.session.scalar(
        select(func.count())
        .select_from(raw_transactions)
        .where(
            pending_review_operation(), raw_transactions.c.tx_date.between(first, month_end(first))
        )
    )
    if pending:
        raise MonthNotReady(
            f"За {month} осталось разобрать операций: {pending}. Откройте /review, затем повторите /close_month."
        )
    proposed = await repo.session.scalar(
        select(allocation_plans.c.id)
        .where(allocation_plans.c.year_month == month, allocation_plans.c.status == "proposed")
        .limit(1)
    )
    if proposed is not None:
        raise MonthNotReady(
            f"За {month} есть неподтверждённый план дохода. Сначала разберите его, затем повторите /close_month."
        )


def _final_day(year_month: str, as_of: date) -> date:
    final_day = month_end(date.fromisoformat(f"{year_month}-01"))
    if as_of < final_day:
        raise ValueError("The month has not reached its last accounting day")
    return final_day


async def _prepare(repo, year_month: str, following: str) -> tuple[ClosedMonth, MonthClose, str]:
    current = await repo.get(budget_periods, year_month=year_month)
    next_period = await repo.get(budget_periods, year_month=following)
    if current is None:
        raise ValueError("В этом месяце нет бюджета")
    if current["status"] != "open" or (next_period and next_period["status"] != "open"):
        raise ValueError("The closing and receiving periods must be open")
    await _check_queue(repo, year_month)
    definitions = await read_envelopes(repo, active_only=False)
    states = await read_states(repo, (year_month,))
    close = calculate_month_close(year_month, definitions, states)
    balances = await primary_accounts(repo)
    movements: dict[tuple[int, int], int] = defaultdict(int)
    for role, amount in close.savings_by_role.items():
        source, destination = balances.get(role), balances.get("savings")
        if source is None or destination is None:
            raise ValueError("Closing savings needs active primary source and destination")
        if source != destination:
            movements[source, destination] += amount
    transfers = tuple(Transfer(*pair, amount) for pair, amount in sorted(movements.items()))
    result = ClosedMonth(year_month, transfers, close.uncovered_daily_minor)
    payload = json.dumps(
        {
            "result": asdict(result),
            "postings": [asdict(posting) for posting in close.postings],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return result, close, sha256(payload.encode()).hexdigest()[:24]


def _recorded_result(audit_entry) -> ClosedMonth:
    result = audit_entry["after_state"]
    return ClosedMonth(
        audit_entry["entity_id"],
        tuple(Transfer(**item) for item in result["transfers"]),
        result["uncovered_daily_minor"],
    )


class MonthCloseService:
    def __init__(self, db) -> None:
        self.db = db

    async def preview(self, year_month: str, *, as_of: date) -> ClosingPreview:
        final_day = _final_day(year_month, as_of)
        async with self.db.transaction() as repo:
            await repo.session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            result, _, fingerprint = await _prepare(repo, year_month, month_of(final_day + DAY))
            account_ids = {
                account_id
                for transfer in result.transfers
                for account_id in (transfer.account_from_id, transfer.account_to_id)
            }
            account_titles = {
                account["id"]: f"{account['title']} · {account['institution']}"
                if account["institution"]
                else account["title"]
                for account in await repo.rows(accounts, accounts.c.id.in_(account_ids))
            }
        return ClosingPreview(result, fingerprint, account_titles)

    async def close(
        self,
        year_month: str,
        *,
        as_of: date,
        idempotency_key: str,
        expected_fingerprint: str | None = None,
    ) -> ClosedMonth:
        final_day = _final_day(year_month, as_of)
        following = month_of(final_day + DAY)

        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if prior := await existing_action(repo, idempotency_key):
                if prior["action"] != "close_month" or prior["entity_id"] != year_month:
                    raise ValueError("Idempotency key is in use for a different action")
                if (
                    expected_fingerprint is not None
                    and prior["after_state"].get("preview_fingerprint") != expected_fingerprint
                ):
                    raise ValueError("Month close preview is stale")
                return _recorded_result(prior)
            await ensure_states(repo, (year_month, following))
            result, close, fingerprint = await _prepare(repo, year_month, following)
            if expected_fingerprint is not None and fingerprint != expected_fingerprint:
                raise ValueError("Month close preview is stale")
            audit_id = await audit(
                repo,
                actor="user",
                entity_type="budget_period",
                entity_id=year_month,
                action="close_month",
                before={"status": "open"},
                after={
                    "status": "closed",
                    "transfers": [asdict(transfer) for transfer in result.transfers],
                    "uncovered_daily_minor": result.uncovered_daily_minor,
                    "preview_fingerprint": fingerprint,
                    "envelope_configuration": [
                        asdict(envelope)
                        for envelope in await read_envelopes(repo, active_only=False)
                    ],
                },
                key=idempotency_key,
            )
            for posted_month, day in ((year_month, final_day), (following, final_day + DAY)):
                await write_postings(
                    repo,
                    (entry for entry in close.postings if entry.year_month == posted_month),
                    audit_id=audit_id,
                    day=day,
                    batch=posted_month,
                )
            await repo.update(
                budget_periods,
                budget_periods.c.year_month == year_month,
                status="closed",
                closed_at=datetime.now(UTC),
            )
            await repo.update(
                budget_periods,
                budget_periods.c.year_month == following,
                pending_reimbursement_minor=max(0, await net_reimbursement(repo)),
            )
            return result
