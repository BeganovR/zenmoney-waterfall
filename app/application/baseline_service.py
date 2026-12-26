from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import String, and_, cast, func, or_, select, tuple_

from app.application.ledger_store import (
    as_posting,
    audit,
    month_of,
    net_reimbursement,
    write_postings,
)
from app.application.review_queries import tracked_account
from app.domain.ledger import reverse_posting
from app.infrastructure.db.models import (
    accounts,
    allocation_plans,
    audit_log,
    ledger_entries,
    raw_transactions,
)

BASELINE_KEY = "budget:start-baseline"
_PAYMENT_EFFECTS = ("expense", "refund", "reimbursement_accrued", "reimbursement_settled")


@dataclass(frozen=True, slots=True)
class BaselineBoundary:
    day: date
    created_at: datetime | None = None
    external_id: str | None = None

    def before(self, columns):
        if self.created_at is None:
            return columns.tx_date < self.day
        return tuple_(columns.tx_date, columns.created_at, columns.zenmoney_tx_id) < tuple_(
            self.day, self.created_at, self.external_id
        )

    def excludes(self, row) -> bool:
        if self.created_at is None:
            return row["tx_date"] < self.day
        return (row["tx_date"], row["created_at"], row["zenmoney_tx_id"]) < (
            self.day,
            self.created_at,
            self.external_id,
        )


async def read_baseline(repo):
    return await repo.get(audit_log, idempotency_key=BASELINE_KEY)


def baseline_boundary(record) -> BaselineBoundary:
    after = record["after_state"]
    created_at = after["cutoff_created_at"]
    return BaselineBoundary(
        date.fromisoformat(after["as_of"]),
        datetime.fromisoformat(created_at) if created_at else None,
        after["cutoff_external_id"],
    )


async def ignore_pre_baseline(repo, rows, baseline_id: int, *, actor: str = "user") -> None:
    if not rows:
        return
    await repo.update(
        raw_transactions,
        raw_transactions.c.id.in_([row["id"] for row in rows]),
        review_status="ignored",
    )
    await repo.session.execute(
        audit_log.insert(),
        [
            {
                "actor": actor,
                "entity_type": "raw_transaction",
                "entity_id": str(row["id"]),
                "action": "ignore",
                "before_state": {"review_status": row["review_status"]},
                "after_state": {"review_status": "ignored", "baseline_id": baseline_id},
                "reason": "pre_baseline",
            }
            for row in rows
        ],
    )


def pre_baseline_decision(raw_id):
    return (
        select(1)
        .where(
            audit_log.c.entity_type == "raw_transaction",
            audit_log.c.entity_id == cast(raw_id, String),
            audit_log.c.reason == "pre_baseline",
            audit_log.c.action == "ignore",
        )
        .correlate(raw_transactions)
        .exists()
    )


@dataclass(frozen=True, slots=True)
class BaselineResult:
    audit_id: int
    as_of: str
    from_tx: int | None
    accounts: int
    ignored: int
    reversed: int
    already_started: bool = False


def _eligible_receipt():
    tx = raw_transactions.c
    return and_(
        tracked_account(tx.account_to_id),
        ~tracked_account(tx.account_from_id),
        tx.tx_type.in_(("income", "transfer")),
        tx.income_minor > 0,
        tx.account_to_id.in_(select(accounts.c.id).where(accounts.c.currency == "RUB")),
        tx.is_hold.is_(False),
        tx.is_deleted.is_(False),
        tx.missing_in_latest_sync.is_(False),
    )


async def _starting_receipt(repo, raw_id: int):
    row = (
        (
            await repo.session.execute(
                select(raw_transactions)
                .where(raw_transactions.c.id == raw_id, _eligible_receipt())
                .with_for_update()
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["review_status"] not in ("pending_review", "confirmed"):
        raise ValueError("Выберите доступное подтверждённое банком поступление в рублях")
    if row["review_status"] == "confirmed":
        latest = await repo.session.scalar(
            select(audit_log.c.action)
            .where(
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.entity_id == str(raw_id),
                audit_log.c.action.in_(("income", "expense", "refund", "ignore", "passive_income")),
            )
            .order_by(audit_log.c.id.desc())
            .limit(1)
        )
        if latest != "income":
            raise ValueError("Выбранная операция уже учтена по другой категории")
    return row


async def _pre_baseline_postings(repo, cutoff, month):
    entry, raw = ledger_entries.c, raw_transactions.c
    undo = ledger_entries.alias("baseline_existing_reversal")
    return list(
        (
            await repo.session.execute(
                select(ledger_entries)
                .outerjoin(raw_transactions, raw.id == entry.raw_tx_id)
                .where(
                    entry.year_month == month,
                    entry.entry_type != "reversal",
                    func.coalesce(entry.projection_entry_type, entry.entry_type).in_(
                        _PAYMENT_EFFECTS
                    ),
                    ~select(undo.c.id)
                    .where(undo.c.entry_type == "reversal", undo.c.reverses_entry_id == entry.id)
                    .exists(),
                    or_(
                        cutoff.before(raw),
                        and_(
                            entry.raw_tx_id.is_(None),
                            or_(
                                entry.effective_date < cutoff.day,
                                and_(
                                    entry.effective_date == cutoff.day,
                                    entry.created_at < cutoff.created_at,
                                )
                                if cutoff.created_at is not None
                                else False,
                            ),
                        ),
                    ),
                )
                .order_by(entry.id)
            )
        ).mappings()
    )


async def _superseded_plans(repo, from_tx):
    plan = allocation_plans.c
    candidates = await repo.rows(allocation_plans, plan.status.in_(("proposed", "rejected")))
    return [
        candidate["id"]
        for candidate in candidates
        if candidate["status"] == "proposed" or from_tx in candidate["trigger_raw_tx_ids"]
    ]


class BaselineService:
    def __init__(self, db):
        self.db = db

    async def apply(
        self, *, from_tx: int | None = None, as_of: date | None = None, today: date | None = None
    ) -> BaselineResult:
        if (from_tx is None) == (as_of is None) or (from_tx is not None and from_tx < 1):
            raise ValueError("Укажите один параметр: --from-tx ID или --as-of ДАТА")
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if previous := await read_baseline(repo):
                result = previous["after_state"]["result"]
                if from_tx != result["from_tx"] or (
                    as_of is not None and as_of.isoformat() != result["as_of"]
                ):
                    raise ValueError("Точка отсчёта уже зафиксирована с другими параметрами")
                return BaselineResult(previous["id"], **result, already_started=True)

            receipt = await _starting_receipt(repo, from_tx) if from_tx is not None else None
            day = receipt["tx_date"] if receipt is not None else as_of
            assert day is not None
            if today is not None and day != today:
                raise ValueError(
                    "Для нового старта выберите сегодняшнюю дату или сегодняшнее поступление"
                )
            cutoff = BaselineBoundary(
                day,
                receipt["created_at"] if receipt else None,
                receipt["zenmoney_tx_id"] if receipt else None,
            )
            month = month_of(day)
            if (await repo.lock_financial_state([month]))[month]["status"] != "open":
                raise ValueError("Месяц точки отсчёта уже закрыт")
            if from_tx is not None and await repo.session.scalar(
                select(allocation_plans.c.id)
                .where(
                    allocation_plans.c.status.in_(("applied", "modified_and_applied")),
                    allocation_plans.c.trigger_raw_tx_ids.contains([from_tx]),
                )
                .limit(1)
            ):
                raise ValueError("Поступление уже использовано в применённом Водопаде")

            raw = raw_transactions.c
            postings = await _pre_baseline_postings(repo, cutoff, month)
            reimbursement_delta = sum(
                row["amount_minor"]
                for row in postings
                if (row["projection_entry_type"] or row["entry_type"])
                in ("reimbursement_accrued", "reimbursement_settled")
            )
            if reimbursement_delta > 0 and await net_reimbursement(repo) < reimbursement_delta:
                raise ValueError(
                    "Есть возмещение, которое пересекает точку отсчёта. "
                    "Выберите границу после соответствующего перевода."
                )
            affected = {row["raw_tx_id"] for row in postings if row["raw_tx_id"] is not None}
            ignored = await repo.rows(
                raw_transactions,
                or_(
                    and_(raw.review_status == "pending_review", cutoff.before(raw)),
                    raw.id.in_(affected),
                ),
            )
            active = await repo.rows(
                accounts, accounts.c.is_active, ~accounts.c.is_archived, order_by=(accounts.c.id,)
            )
            if not active:
                raise ValueError("После синхронизации нет активных счетов для снимка")
            superseded = await _superseded_plans(repo, from_tx)
            result = {
                "as_of": day.isoformat(),
                "from_tx": from_tx,
                "accounts": len(active),
                "ignored": len(ignored),
                "reversed": len(postings),
            }
            audit_id = await audit(
                repo,
                actor="user",
                entity_type="budget_baseline",
                entity_id=month,
                action="baseline_snapshot",
                key=BASELINE_KEY,
                before={
                    "opening_balances_minor": {
                        str(row["id"]): row["opening_balance_minor"] for row in active
                    }
                },
                after={
                    "as_of": day.isoformat(),
                    "cutoff_created_at": cutoff.created_at.isoformat()
                    if cutoff.created_at
                    else None,
                    "cutoff_external_id": cutoff.external_id,
                    "accounts": [
                        {
                            "account_id": row["id"],
                            "currency": row["currency"],
                            "balance_minor": row["current_balance_minor"],
                        }
                        for row in active
                    ],
                    "ignored_raw_tx_ids": sorted(row["id"] for row in ignored),
                    "reversed_entry_ids": [row["id"] for row in postings],
                    "superseded_plan_ids": superseded,
                    "result": result,
                },
            )
            await repo.update(
                accounts,
                accounts.c.id.in_([row["id"] for row in active]),
                opening_balance_minor=accounts.c.current_balance_minor,
                updated_at=func.now(),
            )
            await ignore_pre_baseline(repo, ignored, audit_id)
            for entry in postings:
                await write_postings(
                    repo,
                    [reverse_posting(entry["id"], as_posting(entry))],
                    audit_id=audit_id,
                    day=entry["effective_date"] or day,
                    raw_tx_id=entry["raw_tx_id"],
                    plan_id=entry["allocation_plan_id"],
                    note="pre_baseline",
                    batch=str(entry["id"]),
                )
            if superseded:
                await repo.update(
                    allocation_plans, allocation_plans.c.id.in_(superseded), status="superseded"
                )
            if receipt is not None:
                await repo.update(
                    raw_transactions,
                    raw.id == from_tx,
                    review_status="pending_review",
                    ingested_live=True,
                    updated_at=func.now(),
                )
            else:
                await repo.update(
                    raw_transactions,
                    and_(
                        raw.tx_date == day,
                        raw.review_status == "pending_review",
                        raw.ingested_live.is_(False),
                        _eligible_receipt(),
                    ),
                    ingested_live=True,
                    updated_at=func.now(),
                )
            return BaselineResult(audit_id, **result)
