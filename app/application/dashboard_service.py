from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Literal

from sqlalchemy import func, select, text

from app.application.budget_service import (
    AccountBalanceAudit,
    audit_account_balances,
    envelope_display_name,
    next_unconfirmed_income,
    timeline_data,
)
from app.application.ledger_store import read_prior_rollover_balances
from app.application.review_queries import pending_receipt_revision, pending_review_operation
from app.application.waterfall_service import read_cashflow_snapshot
from app.domain.cashflow import state_for
from app.domain.weekly import budget_week_end, month_end, month_key, week_start, weekly_status
from app.infrastructure.db.models import (
    accounts,
    audit_log,
    budget_periods,
    envelopes,
    income_sources,
    ledger_entries,
    raw_transactions,
)


@dataclass(frozen=True, slots=True)
class DailyEnvelope:
    name: str
    plan_minor: int
    allocated_minor: int
    spent_minor: int
    slug: str = ""
    week_budget_minor: int | None = None
    week_spent_minor: int | None = None
    week_end_date: date | None = None
    week_remaining_minor: int | None = None


@dataclass(frozen=True, slots=True)
class DashboardBill:
    name: str
    due: date
    amount_minor: int
    status: Literal["reserved", "covered", "waiting", "shortfall", "overdue"]
    slug: str = ""
    covered_on: date | None = None
    shortfall_minor: int = 0


@dataclass(frozen=True, slots=True)
class Dashboard:
    today: date
    mode: str
    card_minor: int | None
    gateway_minor: int | None
    next_income: date | None
    daily: tuple[DailyEnvelope, ...]
    bills: tuple[DashboardBill, ...]
    funds_minor: int
    reimbursement_minor: int
    savings_minor: int | None
    review_count: int
    daily_card_title: str = "Повседневная карта"
    gateway_title: str = "Шлюз + Фонды"
    next_income_name: str | None = None
    balance_audits: tuple[AccountBalanceAudit, ...] = ()
    unverified_plan_count: int = 0
    gateway_components_minor: dict[str, int] = field(default_factory=dict)

    week_end_date: date | None = None
    month_end_date: date | None = None
    net_reimbursement_minor: int = 0
    codex_token_expires_at: datetime | None = None

    @property
    def next_income_date(self) -> date | None:
        return self.next_income

    @property
    def needs_balance_check(self) -> bool:
        return bool(self.unverified_plan_count) or any(
            report.status == "discrepancy" for report in self.balance_audits
        )


class DashboardService:
    def __init__(self, db, *, token_expires_at=None):
        self.db = db
        self.token_expires_at = token_expires_at

    async def read(self, today: date) -> Dashboard:
        current = month_key(today)
        async with self.db.transaction() as repo:
            await repo.session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            snapshot = await read_cashflow_snapshot(repo, today)
            states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
            prior = await read_prior_rollover_balances(repo, current)
            period = await repo.get(budget_periods, year_month=current)
            roles = snapshot.role_accounts
            balances = {
                role: await repo.get(accounts, id=roles[role])
                for role in ("daily_card", "gateway", "savings")
                if role in roles
            }
            next_income, incoming_name = await next_unconfirmed_income(repo, snapshot)
            sources = {row["id"]: (row["name"], None) for row in await repo.rows(income_sources)}
            reimbursement = snapshot.net_reimbursement_minor
            count = await repo.session.scalar(
                select(func.count()).select_from(raw_transactions).where(pending_review_operation())
            )
            balance_audit = await audit_account_balances(
                repo,
                today,
                snapshot=snapshot,
                prior=prior,
                review_count=count,
                reimbursement=reimbursement,
            )
            revision_count = await repo.session.scalar(
                select(func.count()).select_from(audit_log).where(pending_receipt_revision())
            )
            effect = func.coalesce(
                ledger_entries.c.projection_entry_type,
                ledger_entries.c.entry_type,
            )
            activity = list(
                (
                    await repo.session.execute(
                        select(
                            ledger_entries.c.envelope_id,
                            ledger_entries.c.effective_date,
                            ledger_entries.c.amount_minor,
                        )
                        .join(envelopes, ledger_entries.c.envelope_id == envelopes.c.id)
                        .where(
                            ledger_entries.c.effective_date.between(week_start(today), today),
                            envelopes.c.layer == "daily",
                            effect.in_(("expense", "refund")),
                        )
                    )
                ).all()
            )
        daily = []
        bills = []
        funds = 0
        for envelope in snapshot.envelopes:
            state = state_for(states, envelope.id, current, envelope.monthly_plan_minor)
            if envelope.layer == "daily":
                weekly = (
                    weekly_status(
                        envelope,
                        replace(state, rollover_minor=0),
                        today,
                        (
                            (day, amount)
                            for envelope_id, day, amount in activity
                            if envelope_id == envelope.id
                        ),
                    )
                    if envelope.control_mode
                    in {
                        "strict_weekly",
                        "strict_weekly_fixed",
                        "monthly_soft_weekly",
                    }
                    else None
                )
                daily.append(
                    DailyEnvelope(
                        name=envelope_display_name(envelope.slug, envelope.name),
                        plan_minor=state.plan_minor,
                        allocated_minor=state.allocated_minor,
                        spent_minor=state.spent_minor,
                        slug=envelope.slug,
                        week_budget_minor=weekly.budget_minor if weekly else None,
                        week_spent_minor=weekly.spent_minor if weekly else None,
                        week_end_date=weekly.week_end if weekly else None,
                        week_remaining_minor=(
                            weekly.effective_remaining_minor
                            if state.allocated_minor
                            else weekly.remaining_minor
                        )
                        if weekly
                        else None,
                    )
                )
            if envelope.layer == "sinking_fund":
                funds += state.available_minor + prior.get(envelope.id, 0)
        forecast = timeline_data(snapshot, 45, sources, 0, "", prior)
        definitions = {envelope.id: envelope for envelope in snapshot.envelopes}
        for window in forecast["windows"]:
            for event in window["events"]:
                if event["kind"] != "bill" or event["paid"]:
                    continue
                envelope_id = event["id"].split(":")[1]
                envelope = definitions[int(envelope_id)]
                if event["overdue"]:
                    status = "overdue"
                elif event["status"] == "shortfall":
                    status = "shortfall"
                elif event["fully_reserved"]:
                    status = "reserved"
                elif event["status"] == "covered":
                    status = "covered"
                elif event["status"] == "covered_after_income":
                    status = "waiting"
                bills.append(
                    DashboardBill(
                        event["name"],
                        date.fromisoformat(event["due_on"] or event["date"]),
                        -event["amount_minor"],
                        status,
                        envelope.slug,
                        date.fromisoformat(event["covered_on"]) if event["covered_on"] else None,
                        max(0, -event["balance_minor"]),
                    )
                )
        return Dashboard(
            today=today,
            mode="ВОДОПАД"
            if not period or period["strategy_name"] == "waterfall"
            else period["strategy_name"],
            card_minor=balances["daily_card"]["current_balance_minor"]
            if "daily_card" in balances
            else None,
            gateway_minor=balances["gateway"]["current_balance_minor"]
            if "gateway" in balances
            else None,
            next_income=next_income,
            daily=tuple(daily),
            bills=tuple(sorted(bills, key=lambda bill: (bill.due, bill.name))[:3]),
            funds_minor=funds,
            reimbursement_minor=snapshot.pending_reimbursement_minor,
            savings_minor=balances["savings"]["current_balance_minor"]
            if "savings" in balances
            else None,
            review_count=count + revision_count,
            daily_card_title=(balances.get("daily_card") or {}).get("title")
            or "Повседневная карта",
            gateway_title=(balances.get("gateway") or {}).get("title") or "Шлюз + Фонды",
            next_income_name=incoming_name,
            week_end_date=budget_week_end(today),
            month_end_date=month_end(today),
            net_reimbursement_minor=reimbursement,
            codex_token_expires_at=self.token_expires_at() if self.token_expires_at else None,
            balance_audits=balance_audit.accounts,
            unverified_plan_count=balance_audit.unverified_plan_count,
            gateway_components_minor=next(
                (
                    item.components_minor
                    for item in balance_audit.accounts
                    if item.account_id == snapshot.role_accounts.get("gateway")
                ),
                {},
            ),
        )
