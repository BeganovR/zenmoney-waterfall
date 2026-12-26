import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from itertools import groupby
from typing import Any

from sqlalchemy import func, select

from app.application.baseline_service import baseline_boundary, read_baseline
from app.application.credit_card import read_credit_card
from app.application.ledger_store import (
    account_roles,
    active_postings,
    audit,
    ensure_states,
    existing_action,
    goal_posting_totals,
    month_of,
    net_reimbursement,
    primary_accounts,
    read_envelopes,
    read_prior_rollover_balances,
    read_states,
    write_postings,
)
from app.application.reimbursement_matches import (
    MATCH_WINDOW,
    observed_transfer_ids,
    recorded_reimbursements,
)
from app.application.review_service import load_raw, post_settlement
from app.application.scheduled_expenses import read_expense_reserves, read_gap_reserve
from app.domain.cashflow import (
    INCOME_DATE_TOLERANCE,
    bill_occurrences,
    expected_month_income,
    income_occurrence_month,
    next_reliable_income,
    state_for,
)
from app.domain.ledger import Posting
from app.domain.models import (
    BillAdjustment,
    BudgetSnapshot,
    ExpectedIncome,
    ForecastExpense,
    Goal,
    PlanItem,
    Receipt,
)
from app.domain.strategies.waterfall import (
    REIMBURSEMENT_DEFICIT,
    WaterfallStrategy,
    plan_bank_movements,
)
from app.domain.weekly import DAY, month_end, month_start
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plan_items,
    allocation_plans,
    audit_log,
    budget_periods,
    envelopes,
    income_sources,
    ledger_entries,
    one_off_goals,
    raw_transactions,
    timeline_overrides,
)


def _months_in_horizon(day: date, days: int = 45) -> tuple[date, ...]:
    months = [month_start(day)]
    while (next_month := month_end(months[-1]) + DAY) <= day + (days + 1) * DAY:
        months.append(next_month)
    return tuple(months)


async def _expected_income(repo, day: date, months: tuple[date, ...], overrides=()):
    adjusted = {
        (int(key.split(":")[1]), key.split(":")[2]): row
        for row in overrides
        if row["kind"] == "income"
        for key in (row["event_key"],)
    }
    sources = await repo.rows(
        income_sources, income_sources.c.is_active.is_(True), order_by=(income_sources.c.id,)
    )
    sources_by_id = {source["id"]: source for source in sources}
    by_source_month = {}
    events = await repo.rows(
        raw_transactions,
        raw_transactions.c.tx_date >= months[0] - INCOME_DATE_TOLERANCE,
        raw_transactions.c.tx_date <= month_end(months[-1]),
        raw_transactions.c.tx_type.in_(("income", "transfer")),
        raw_transactions.c.review_status == "confirmed",
        raw_transactions.c.is_hold.is_(False),
        raw_transactions.c.is_deleted.is_(False),
        raw_transactions.c.income_source_id.is_not(None),
        order_by=(
            raw_transactions.c.tx_date,
            raw_transactions.c.created_at,
            raw_transactions.c.zenmoney_tx_id,
        ),
    )
    shifted = {
        key
        for key, row in adjusted.items()
        if key[1] != month_of(row["scheduled_date"]) and row["scheduled_date"] >= months[0]
    }
    for event in events:
        source_id, actual_day = event["income_source_id"], event["tx_date"]
        candidates = [
            key
            for key in shifted
            if key[0] == source_id and abs((actual_day - adjusted[key]["scheduled_date"]).days) <= 3
        ]
        source = sources_by_id.get(source_id)
        nominal = (
            income_occurrence_month(actual_day, source["expected_day"], source["expected_day_end"])
            if source
            else None
        )
        key = (
            min(
                candidates,
                key=lambda value: (
                    abs((actual_day - adjusted[value]["scheduled_date"]).days),
                    value[1],
                ),
            )
            if candidates
            else (source_id, month_of(nominal or actual_day))
        )
        by_source_month.setdefault(key, event)
    estimates = []
    regular_months = {month_of(month) for month in months}
    for source in sources:
        source_id = source["id"]
        source_months = (
            regular_months
            | {period for owner, period in shifted if owner == source_id}
            | {
                period
                for (owner, period), event in by_source_month.items()
                if owner == source_id and event["tx_date"] >= day
            }
        )
        for period in sorted(source_months):
            month = date.fromisoformat(f"{period}-01")
            actual = by_source_month.get((source_id, period))
            adjustment = adjusted.get((source_id, period))
            if adjustment and not actual:
                paid = adjustment["is_paid"]
                scheduled = (
                    min(day, adjustment["scheduled_date"])
                    if paid
                    else max(day, adjustment["scheduled_date"])
                )
                estimates.append(
                    ExpectedIncome(
                        source_id,
                        scheduled,
                        source["expected_amount_minor"],
                        source["is_reliable"] and (paid or adjustment["scheduled_date"] >= day),
                        paid,
                        period,
                    )
                )
                continue
            expected = expected_month_income(
                source_id,
                month,
                actual["income_minor"] if actual else source["expected_amount_minor"],
                source["expected_day"],
                source["expected_day_end"],
                as_of=day,
                is_reliable=source["is_reliable"],
                actual_day=actual["tx_date"] if actual else None,
            )
            if expected is not None:
                estimates.append(expected)
    return tuple(estimates)


async def _goals(repo) -> tuple[Goal, ...]:
    amounts = await goal_posting_totals(repo)
    goals = await repo.rows(
        one_off_goals,
        one_off_goals.c.status.in_(("active", "funded")),
        order_by=(one_off_goals.c.priority, one_off_goals.c.id),
    )
    result = []
    for goal in goals:
        funded, spent = amounts.get(goal["id"], (0, 0))
        result.append(
            Goal(
                id=goal["id"],
                year_month=goal["target_month"],
                target_minor=goal["target_amount_minor"],
                funded_minor=funded,
                spent_minor=spent,
                priority=goal["priority"],
                funding_mode=goal["funding_mode"],
                preferred_day=goal["preferred_day"],
                split_day=goal["stage_day"],
                first_stage_basis_points=(goal["stage_percent"] or 0) * 100,
            )
        )
    return tuple(result)


async def read_cashflow_snapshot(
    repo,
    as_of: date,
    receipts: tuple[Receipt, ...] = (),
    *,
    days: int = 45,
    prepare: bool = False,
    gateway_balance_adjustment_minor: int = 0,
    gateway_receipt_minor: int | None = None,
) -> BudgetSnapshot:
    months = _months_in_horizon(as_of, days)
    month_names = tuple(month_of(month) for month in months)
    definition = await read_envelopes(repo)
    health_id = next((item.id for item in definition if item.slug == "health_fixed"), None)
    overlays = await repo.rows(timeline_overrides, order_by=(timeline_overrides.c.event_key,))
    adjustments = []
    for row in overlays:
        if row["kind"] != "bill":
            continue
        _, envelope, month, *parts = row["event_key"].split(":")
        envelope_id = int(envelope)
        installment = int(parts[0]) if parts else 1
        adjustments.append(
            BillAdjustment(envelope_id, month, row["scheduled_date"], row["is_paid"], installment)
        )
        if envelope_id == health_id and not parts and row["is_paid"]:
            # An old monthly override marked the entire bill paid before installments existed.
            adjustments.append(BillAdjustment(envelope_id, month, is_paid=True, installment=2))
    bill_adjustments = tuple(adjustments)
    shifted_months = {
        adjustment.year_month
        for adjustment in bill_adjustments
        if adjustment.scheduled_date and as_of <= adjustment.scheduled_date <= as_of + days * DAY
    }
    state_months = tuple(sorted(set(month_names) | shifted_months))
    if prepare:
        await ensure_states(
            repo,
            tuple(
                sorted(
                    set(month_names)
                    | {month for month in shifted_months if month >= month_names[0]}
                )
            ),
        )
    states = await read_states(repo, state_months)
    closed_months = await repo.session.scalars(
        select(budget_periods.c.year_month)
        .where(budget_periods.c.year_month.in_(state_months), budget_periods.c.status == "closed")
        .order_by(budget_periods.c.year_month)
    )
    roles = await primary_accounts(repo)
    credit_card, debt, payoff_pending, budgeted = await read_credit_card(repo, as_of)
    if credit_card is not None:
        roles["credit_card_pool"] = credit_card
    else:
        roles.pop("credit_card_pool", None)
    gateway_id = roles.get("gateway")
    if gateway_id is None and prepare:
        raise ValueError("The primary gateway account is missing")
    gateway = await repo.get(accounts, id=gateway_id) if gateway_id is not None else None
    expense_reserves = await read_expense_reserves(repo)
    gap = await read_gap_reserve(repo, month_names[0])
    goals = await _goals(repo)
    net = await net_reimbursement(repo)
    pending = max(0, net)
    gateway_envelopes = {
        item.id: item
        for item in definition
        if gateway_id is not None and roles.get(item.account_role) == gateway_id
    }
    prior = await read_prior_rollover_balances(repo, month_names[0])
    carry = {
        envelope_id: prior.get(envelope_id, 0)
        for envelope_id, envelope in gateway_envelopes.items()
        if envelope.rollover
    }
    earmarked = 0
    for state in states:
        if state.envelope_id not in gateway_envelopes:
            continue
        if state.envelope_id in carry and state.year_month <= month_names[0]:
            if state.year_month == month_names[0]:
                carry[state.envelope_id] += state.available_minor
        else:
            earmarked += max(0, state.available_minor)
    earmarked += sum(max(0, amount) for amount in carry.values())
    shared_gateway = gateway_id is not None and gateway_id == roles.get("sinking_funds")
    if shared_gateway:
        earmarked += sum(goal.available_minor for goal in goals)
    current_income = sum(
        receipt.amount_minor for receipt in receipts if receipt.account_id == gateway_id
    )
    if gateway_receipt_minor is not None:
        current_income = gateway_receipt_minor
    balance = (
        gateway["current_balance_minor"] if gateway else 0
    ) + gateway_balance_adjustment_minor
    backing = balance - earmarked - current_income
    funded_gap = max(0, min(gap, backing))
    reimbursement_cash = max(0, backing - funded_gap) if shared_gateway else 0
    unassigned = backing - funded_gap - min(pending, reimbursement_cash)
    gateway_income_for_reimbursement = (
        min(current_income, max(0, balance - earmarked - funded_gap)) if shared_gateway else 0
    )
    reimbursement_deficits = {}
    if pending > reimbursement_cash and gateway_income_for_reimbursement:
        state_now = {
            state.envelope_id: state.available_minor
            for state in states
            if state.year_month == month_names[0]
        }
        deficits = {
            item.id: -available
            for item in gateway_envelopes.values()
            if item.layer == "sinking_fund"
            and (available := carry.get(item.id, state_now.get(item.id, 0))) < 0
        }
        if deficits:
            ledger = ledger_entries.c
            effect = func.coalesce(ledger.projection_entry_type, ledger.entry_type)
            accruals = await repo.session.execute(
                select(ledger.envelope_id, func.sum(ledger.amount_minor))
                .where(ledger.envelope_id.in_(deficits), effect == "reimbursement_accrued")
                .group_by(ledger.envelope_id)
            )
            reimbursement_deficits = {
                envelope_id: min(deficits[envelope_id], accrual)
                for envelope_id, accrual in accruals
                if accrual > 0
            }
    liquid = max(0, unassigned) if prepare else unassigned
    if prepare and gateway_id == roles.get("daily_card"):
        raise ValueError("Daily card and gateway must use separate physical accounts")

    return BudgetSnapshot(
        as_of=as_of,
        envelopes=definition,
        states=states,
        expected_income=await _expected_income(repo, as_of, months, overlays),
        role_accounts=roles,
        gateway_free_minor=liquid,
        gap_reserved_minor=funded_gap,
        prior_funds={
            e.id: prior[e.id] for e in definition if e.layer == "sinking_fund" and prior.get(e.id)
        },
        pending_reimbursement_minor=pending,
        net_reimbursement_minor=net,
        goals=goals,
        daily_reimbursement_in_flight_minor=await _reimbursement_in_flight(repo, as_of),
        bill_adjustments=bill_adjustments,
        forecast_expenses=tuple(
            ForecastExpense(
                row["event_key"],
                row["scheduled_date"],
                row["title"],
                row["amount_minor"],
                row["is_paid"],
            )
            for row in overlays
            if row["kind"] == "expense"
        ),
        closed_months=tuple(closed_months),
        reimbursement_cash_minor=reimbursement_cash,
        credit_card_debt_minor=debt,
        credit_card_in_flight_minor=payoff_pending,
        credit_card_budgeted_by_role=budgeted,
        gateway_income_for_reimbursement_minor=gateway_income_for_reimbursement,
        reimbursement_fund_deficits=reimbursement_deficits,
        scheduled_expense_reserves=expense_reserves,
    )


async def _live_snapshot(
    repo,
    as_of: date,
    receipts: tuple[Receipt, ...],
    *,
    gateway_adjustment: int = 0,
    gateway_receipt_minor: int | None = None,
) -> BudgetSnapshot:
    return await read_cashflow_snapshot(
        repo,
        as_of,
        receipts,
        prepare=True,
        gateway_balance_adjustment_minor=gateway_adjustment,
        gateway_receipt_minor=gateway_receipt_minor,
    )


async def _reimbursement_in_flight(repo, as_of: date) -> int:
    _, settled_plans = await recorded_reimbursements(repo)
    plans = await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
    )
    total = 0
    for row in plans:
        day = date.fromisoformat(row["transfer_summary"]["as_of"])
        if not day <= as_of <= day + MATCH_WINDOW:
            continue
        basis = row["basis"]
        if "expected_transfers" in basis:
            total += sum(
                movement.get("reimbursement_minor", 0)
                for index, movement in enumerate(basis["expected_transfers"])
                if str(index) not in basis.get("verified_transfers", {})
            )
        elif row["id"] not in settled_plans:
            summary = row["transfer_summary"]
            total += summary.get("reimbursement_minor", 0) - summary.get(
                "reimbursement_without_transfer_minor", 0
            )
    return total


async def _confirmed_receipts(repo, raw_ids: tuple[int, ...], as_of: date) -> tuple[Receipt, ...]:
    if not raw_ids:
        raise ValueError("At least one actual receipt is required")
    applied = await repo.rows(
        allocation_plans, allocation_plans.c.status.in_(("applied", "modified_and_applied"))
    )
    if any(set(plan["trigger_raw_tx_ids"]) & set(raw_ids) for plan in applied):
        raise ValueError("A receipt is already included in an applied plan")
    baseline = await read_baseline(repo)
    boundary = baseline_boundary(baseline) if baseline else None
    receipts = []
    for raw_id in raw_ids:
        row = await load_raw(repo, raw_id)
        if boundary is not None and boundary.excludes(row):
            raise ValueError("Поступление было до точки отсчёта бюджета")
        if row["income_minor"] <= 0 or row["review_status"] != "confirmed" or row["is_hold"]:
            raise ValueError("All plan receipts must be confirmed and settled income")
        if row["tx_date"] != as_of or row["missing_in_latest_sync"]:
            raise ValueError("All receipts must be present on the plan's accounting date")
        decisions = await repo.rows(
            audit_log,
            audit_log.c.entity_type == "raw_transaction",
            audit_log.c.entity_id == str(raw_id),
            audit_log.c.action.in_(("income", "refund", "ignore", "passive_income", "expense")),
            order_by=(audit_log.c.id.desc(),),
        )
        if not decisions or decisions[0]["action"] != "income":
            raise ValueError("Income must be explicitly confirmed as a receipt")
        account_id = row["account_to_id"]
        account = await repo.get(accounts, id=account_id)
        if not account["is_active"] or account["currency"] != "RUB":
            raise ValueError("Receipt must be in RUB on an active account")
        if not (await account_roles(repo, account_id)) - {"ignored"}:
            raise ValueError("Receipt account must be tracked")
        receipts.append(Receipt(raw_id, account_id, row["income_minor"]))
    return tuple(receipts)


def _fingerprint(snapshot: BudgetSnapshot, receipts: tuple[Receipt, ...]) -> str:
    data = asdict(snapshot)
    if not snapshot.prior_funds:
        del data["prior_funds"]
    if snapshot.net_reimbursement_minor >= 0:
        del data["net_reimbursement_minor"]
    if not snapshot.scheduled_expense_reserves:
        del data["scheduled_expense_reserves"]
    if not snapshot.reimbursement_fund_deficits:
        del data["reimbursement_fund_deficits"]
        del data["gateway_income_for_reimbursement_minor"]
    if not snapshot.credit_card_debt_minor:
        data["role_accounts"].pop("credit_card_pool", None)
        for field in (
            "credit_card_debt_minor",
            "credit_card_in_flight_minor",
            "credit_card_budgeted_by_role",
        ):
            del data[field]
    for envelope in data["envelopes"]:
        if envelope["fund_limit_minor"] is None:
            del envelope["fund_limit_minor"]
    for goal in data["goals"]:
        if goal["preferred_day"] is None:
            del goal["preferred_day"]
        if not goal["spent_minor"]:
            del goal["spent_minor"]
    payload = json.dumps(
        {"snapshot": data, "receipts": [asdict(item) for item in receipts]},
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(payload.encode()).hexdigest()


def _summary(plan) -> dict:
    return {
        "as_of": plan.as_of.isoformat(),
        "transfers": [asdict(item) for item in plan.transfers],
        "retained": [asdict(item) for item in plan.retained],
        "reimbursement_minor": plan.reimbursement_minor,
        "income_reimbursement_minor": plan.income_reimbursement_minor,
        "reimbursement_without_transfer_minor": plan.reimbursement_without_transfer_minor,
        "credit_card_payoff_minor": plan.credit_card_payoff_minor,
        "credit_card_diverted_by_tier": dict(plan.credit_card_diverted_by_tier),
    }


class PlanReconciliationRequired(ValueError):
    pass


@dataclass(frozen=True)
class PlanTransferMatch:
    origin: int
    destination: int
    amount_minor: int
    reimbursement_minor: int
    candidates: tuple[Mapping[str, Any], ...]
    via_accounts: tuple[int, ...] = ()
    ambiguous: bool = False

    @property
    def matched(self) -> bool:
        return bool(self.candidates) and not self.ambiguous


@dataclass
class PlanFunding:
    sources: dict[int, int]
    transfers: dict[int, int]
    spending: dict[int, int]

    def basis(self) -> dict:
        return {
            "transfers": {str(key): value for key, value in self.transfers.items()},
            "spending": {str(key): value for key, value in self.spending.items()},
            "sources": {str(key): value for key, value in self.sources.items() if value},
        }


def _bank_order(row):
    return row["tx_date"], row["tx_timestamp"] or row["created_at"]


async def _applied_transfers(repo, as_of, applications):
    tx = raw_transactions.c
    claimed: set[int] = set()
    for applied in await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
        allocation_plans.c.year_month.between(
            month_of(as_of - MATCH_WINDOW), month_of(as_of + MATCH_WINDOW)
        ),
        order_by=(allocation_plans.c.applied_at, allocation_plans.c.id),
    ):
        summary = applied["transfer_summary"]
        plan_day = date.fromisoformat(summary["as_of"])
        known = applications.get(applied["id"], ())
        for move in summary["transfers"]:
            candidates = await repo.rows(
                raw_transactions,
                tx.tx_type == "transfer",
                tx.account_from_id == move["account_from_id"],
                tx.account_to_id == move["account_to_id"],
                tx.income_minor == move["amount_minor"],
                tx.outcome_minor == move["amount_minor"],
                tx.created_at > applied["created_at"],
                tx.tx_date.between(plan_day, plan_day + MATCH_WINDOW),
                tx.is_hold.is_(False),
                tx.is_deleted.is_(False),
                tx.missing_in_latest_sync.is_(False),
                tx.id.not_in(claimed),
                order_by=(tx.tx_date, tx.created_at, tx.id),
            )
            if candidates:
                match = next((row for row in candidates if row["id"] in known), candidates[0])
                claimed.add(match["id"])
    return claimed


async def _trace_plan_funds(repo, plan, receipts, roles, *, transfer_ids=None) -> PlanFunding:
    tx = raw_transactions.c
    as_of = date.fromisoformat(plan["transfer_summary"]["as_of"])
    sources: dict[int, int] = defaultdict(int)
    receipt_order = {}
    for receipt in receipts:
        sources[receipt.account_id] += receipt.amount_minor
        row = await repo.get(raw_transactions, id=receipt.transaction_id)
        receipt_order[receipt.account_id] = max(
            receipt_order.get(receipt.account_id, (date.min, datetime.min.replace(tzinfo=UTC), 0)),
            (*_bank_order(row), row["id"]),
        )
    tracked = set(
        await repo.session.scalars(
            select(account_role_bindings.c.account_id)
            .join(accounts, accounts.c.id == account_role_bindings.c.account_id)
            .where(
                accounts.c.is_active.is_(True),
                accounts.c.currency == "RUB",
                account_role_bindings.c.role != "ignored",
            )
        )
    )
    excluded, _ = await recorded_reimbursements(repo)
    applications = {}
    for event in await repo.rows(audit_log, audit_log.c.action == "apply_plan"):
        excluded.update(event["after_state"].get("pre_plan_spending_raw_ids", ()))
        known = event["after_state"].get("bank_transfer_raw_ids", ())
        excluded.update(known)
        applications[int(event["entity_id"])] = known
    excluded |= await observed_transfer_ids(repo)
    excluded |= await _applied_transfers(repo, as_of, applications)
    rows = await repo.rows(
        raw_transactions,
        tx.tx_date.between(as_of, as_of + MATCH_WINDOW),
        (tx.account_from_id.in_(tracked) | tx.account_to_id.in_(tracked)),
        tx.id.not_in(excluded),
        tx.is_deleted.is_(False),
        tx.missing_in_latest_sync.is_(False),
    )
    effect = func.coalesce(ledger_entries.c.projection_entry_type, ledger_entries.c.entry_type)
    spending = dict(
        (
            await repo.session.execute(
                select(ledger_entries.c.raw_tx_id, func.sum(ledger_entries.c.amount_minor))
                .join(envelopes, envelopes.c.id == ledger_entries.c.envelope_id)
                .where(
                    ledger_entries.c.raw_tx_id.in_([row["id"] for row in rows]),
                    ledger_entries.c.year_month == month_of(as_of),
                    envelopes.c.layer == "daily",
                    effect.in_(("expense", "refund")),
                )
                .group_by(ledger_entries.c.raw_tx_id)
            )
        ).all()
    )
    spent_by_account: dict[int, int] = defaultdict(int)
    funding = PlanFunding(sources, {}, {})
    daily = roles.get("daily_card")
    credit = roles.get("credit_card_pool")
    # Zenmoney can return same-batch transactions without times in reverse bank order.
    for order, group in groupby(sorted(rows, key=_bank_order), key=_bank_order):
        remaining = sorted(group, key=lambda row: row["id"])
        while remaining:
            deferred = []
            for row in remaining:
                raw_id = row["id"]
                origin, destination = row["account_from_id"], row["account_to_id"]
                amount = int(spending.get(raw_id, 0))
                account = origin if amount > 0 else destination if amount < 0 else origin
                if account in receipt_order and (*order, raw_id) <= receipt_order[account]:
                    continue
                if amount and row["review_status"] in {"confirmed", "auto_processed", "split"}:
                    if account == credit or (account == daily and account in receipt_order):
                        continue
                    if amount > sources.get(account, 0) or -amount > spent_by_account[account]:
                        deferred.append(row)
                        continue
                    sources[account] -= amount
                    spent_by_account[account] += amount
                    funding.spending[raw_id] = amount
                elif (
                    row["tx_type"] == "transfer"
                    and not row["is_hold"]
                    and origin != credit
                    and origin != destination
                    and destination in tracked
                    and (transfer_ids is None or raw_id in transfer_ids)
                    and (amount := row["outcome_minor"]) > 0
                    and amount == row["income_minor"]
                ):
                    if amount > sources.get(origin, 0):
                        deferred.append(row)
                        continue
                    sources[origin] -= amount
                    sources[destination] += amount
                    funding.transfers[raw_id] = amount
            if len(deferred) == len(remaining):
                break
            remaining = deferred
    return funding


async def _funded_snapshot(repo, as_of, receipts, snapshot, funding, *, gateway_adjustment=0):
    gateway = snapshot.role_accounts["gateway"]
    snapshot = await _live_snapshot(
        repo,
        as_of,
        receipts,
        gateway_adjustment=gateway_adjustment,
        gateway_receipt_minor=funding.sources.get(gateway, 0),
    )
    credit_paid = funding.sources.get(snapshot.role_accounts.get("credit_card_pool"), 0)
    return replace(snapshot, credit_card_debt_minor=snapshot.credit_card_debt_minor + credit_paid)


async def _read_plan_basis(repo, plan, as_of, receipts, *, gateway_adjustment=0):
    snapshot = await _live_snapshot(repo, as_of, receipts, gateway_adjustment=gateway_adjustment)
    stored = plan["basis"].get("funding")
    if stored is None:
        return snapshot, None
    funding = await _trace_plan_funds(
        repo,
        plan,
        receipts,
        snapshot.role_accounts,
        transfer_ids={int(i) for i in stored["transfers"]},
    )
    if funding.basis() != stored:
        raise ValueError("Операции плана изменились. Пересчитайте план.")
    return await _funded_snapshot(
        repo, as_of, receipts, snapshot, funding, gateway_adjustment=gateway_adjustment
    ), funding


def _physical_plan(plan, snapshot, receipts, funding):
    if funding is None:
        return plan_bank_movements(plan, snapshot, receipts)
    return plan_bank_movements(
        plan,
        snapshot,
        receipts,
        funded_sources=funding.sources,
        daily_spent_minor=sum(funding.spending.values()),
    )


def _same_receipts(plan, receipts: tuple[Receipt, ...]) -> bool:
    original = plan["basis"].get("receipts")
    if original is not None:
        return original == [asdict(receipt) for receipt in receipts]
    expected, actual = defaultdict(int), defaultdict(int)
    for transfer in plan["transfer_summary"]["transfers"]:
        direction = 1 if transfer.get("reimbursement_netted") else -1
        expected[transfer["account_from_id"]] += transfer[
            "amount_minor"
        ] + direction * transfer.get("reimbursement_minor", 0)
    for retained in plan["transfer_summary"]["retained"]:
        expected[retained["account_id"]] += retained["amount_minor"]
    for receipt in receipts:
        actual[receipt.account_id] += receipt.amount_minor
    return expected == actual


def _transit_paths(match, outgoing, tracked, reserved, *, allow_unordered_batch=False):
    def follow(account, legs, visited):
        for order, row in outgoing.get(account, ()):
            target = row["account_to_id"]
            if legs and order <= legs[-1][0]:
                previous_order, previous_row = legs[-1]
                if not (
                    allow_unordered_batch
                    and order[:2] == previous_order[:2]
                    and row["tx_timestamp"] is None
                    and previous_row["tx_timestamp"] is None
                ):
                    continue
            if (
                target in visited
                or row["id"] in reserved
                or row["outcome_minor"] != row["income_minor"]
            ):
                continue
            amount = row["outcome_minor"]
            path = (*legs, (order, row))
            if target == match.destination:
                if legs and amount == match.amount_minor:
                    yield tuple(leg for _, leg in path)
            elif (
                target in tracked
                and len(path) < 4
                and (amount == match.amount_minor or (not legs and amount > match.amount_minor))
            ):
                yield from follow(target, path, visited | {target})

    yield from follow(match.origin, (), {match.origin})


async def _plan_transfer_matches(
    repo,
    plan,
    as_of: date,
    *,
    through: date | None = None,
    recorded_ids: set[int] | None = None,
    allow_unordered_batch: bool = False,
) -> tuple[PlanTransferMatch, ...]:
    movements = plan["transfer_summary"]["transfers"]
    if not movements:
        return ()
    reimbursement_ids, _ = await recorded_reimbursements(repo)
    previous_operation_ids = reimbursement_ids | await observed_transfer_ids(repo)
    previous_operation_ids.update(
        int(raw_id) for raw_id in plan["basis"].get("funding", {}).get("transfers", {})
    )
    tx = raw_transactions.c
    if recorded_ids is None:
        eligible = tx.id.not_in(previous_operation_ids)
    else:
        eligible = tx.id.in_(recorded_ids)
    if through is not None and recorded_ids is None:
        eligible &= tx.created_at > plan["created_at"]
    rows = await repo.rows(
        raw_transactions,
        tx.tx_type == "transfer",
        tx.tx_date.between(as_of, min(through or date.max, as_of + MATCH_WINDOW)),
        eligible,
        tx.is_hold.is_(False),
        tx.is_deleted.is_(False),
        tx.missing_in_latest_sync.is_(False),
        tx.account_from_id.is_not(None),
        tx.account_to_id.is_not(None),
    )
    outgoing = defaultdict(list)
    for row in sorted(rows, key=lambda row: (*_bank_order(row), row["id"])):
        outgoing[row["account_from_id"]].append(((*_bank_order(row), row["id"]), row))

    matches = []
    reserved = set()
    for movement in movements:
        origin = movement["account_from_id"]
        destination = movement["account_to_id"]
        amount = movement["amount_minor"]
        direct = tuple(
            row
            for _, row in outgoing[origin]
            if row["account_to_id"] == destination
            and row["outcome_minor"] == row["income_minor"] == amount
            and row["created_at"] > plan["created_at"]
        )
        reserved.update(row["id"] for row in direct)
        matches.append(
            PlanTransferMatch(
                origin,
                destination,
                amount,
                movement.get("reimbursement_minor", 0),
                direct,
                ambiguous=len(direct) > 1,
            )
        )

    if any(not match.candidates and not match.reimbursement_minor for match in matches):
        tracked = set(
            await repo.session.scalars(
                select(accounts.c.id)
                .join(account_role_bindings)
                .where(
                    accounts.c.is_active.is_(True),
                    accounts.c.currency == "RUB",
                    account_role_bindings.c.role != "ignored",
                )
            )
        )
        for index, match in enumerate(matches):
            if match.candidates or match.reimbursement_minor:
                continue
            paths = _transit_paths(
                match, outgoing, tracked, reserved, allow_unordered_batch=allow_unordered_batch
            )
            if (path := next(paths, None)) is not None:
                matches[index] = (
                    replace(match, ambiguous=True)
                    if next(paths, None) is not None
                    else replace(
                        match,
                        candidates=path,
                        via_accounts=tuple(row["account_to_id"] for row in path[:-1]),
                    )
                )

    claims = defaultdict(int)
    for match in matches:
        for row in match.candidates:
            claims[row["id"]] += 1
    return tuple(
        replace(match, ambiguous=True)
        if any(claims[row["id"]] > 1 for row in match.candidates)
        else match
        for match in matches
    )


async def passive_balances(repo):
    baseline = await read_baseline(repo)
    lines = ledger_entries.c
    EFFECT = func.coalesce(lines.projection_entry_type, lines.entry_type)
    passive = await repo.session.execute(
        select(raw_transactions.c.account_to_id, func.sum(ledger_entries.c.amount_minor))
        .select_from(
            ledger_entries.join(
                raw_transactions, raw_transactions.c.id == ledger_entries.c.raw_tx_id
            )
        )
        .where(
            EFFECT == "passive_income",
            ledger_entries.c.audit_log_id > (baseline["id"] if baseline else 0),
            raw_transactions.c.account_to_id.is_not(None),
        )
        .group_by(raw_transactions.c.account_to_id)
    )
    remaining = defaultdict(int, {account: int(value) for account, value in passive})
    used = await repo.session.execute(
        select(lines.note, func.sum(lines.amount_minor))
        .where(
            lines.note.startswith("passive_saved:", autoescape=True),
            EFFECT == "savings_in",
            lines.audit_log_id > (baseline["id"] if baseline else 0),
        )
        .group_by(lines.note)
    )
    for note, value in used:
        remaining[int(note.split(":")[1])] -= int(value)
    return dict(remaining)


async def _save_passive(repo, plan, snapshot, receipts, funding):
    roles = snapshot.role_accounts
    if (
        not roles.get("savings")
        or snapshot.net_reimbursement_minor
        or snapshot.credit_card_debt_minor
        or plan.reimbursement_minor
        or plan.income_reimbursement_minor
        or (funding and funding.spending)
    ):
        return plan, {}
    remaining = await passive_balances(repo)
    used = defaultdict(int)
    physical = []
    for item in plan.items:
        source = roles.get(item.account_role)
        if (
            item.target_type != "envelope"
            or source not in {roles.get("daily_card"), roles.get("gateway")}
            or source == roles["savings"]
            or remaining.get(source, 0) <= 0
        ):
            physical.append(item)
            continue
        amount = min(remaining[source], item.amount_minor)
        remaining[source] -= amount
        used[str(source)] += amount
        if item.amount_minor > amount:
            physical.append(replace(item, amount_minor=item.amount_minor - amount))
    if not used:
        return plan, {}
    physical.append(
        PlanItem(
            "P5", "savings", sum(used.values()), month_of(plan.as_of), "savings", "passive_saved"
        )
    )
    revised = _physical_plan(replace(plan, items=tuple(physical)), snapshot, receipts, funding)
    return replace(revised, items=plan.items), dict(used)


def _check_reservations(snapshot, items, *, matched_transfers=False):
    states = {(s.envelope_id, s.year_month): s for s in snapshot.states}
    envelopes = {e.id: e for e in snapshot.envelopes}
    goals = {g.id: g for g in snapshot.goals}
    planned = defaultdict(int)
    reserved = defaultdict(int)
    for item in items:
        if item.envelope_id is not None:
            planned[item.envelope_id, item.year_month] += item.amount_minor
        if item.goal_id is not None:
            reserved[item.goal_id] += item.amount_minor
    for goal_id, amount in reserved.items():
        goal = goals.get(goal_id)
        if goal is None and matched_transfers:
            continue
        if not goal or goal.funded_minor + amount > goal.target_minor:
            raise ValueError("Цель изменилась. Пересчитайте план.")
    for (eid, month), amount in planned.items():
        envelope = envelopes.get(eid)
        if envelope is None:
            raise ValueError("Категория отключена. Пересчитайте план.")
        if envelope.fund_limit_minor is not None:
            state = state_for(states, eid, month, envelope.monthly_plan_minor)
            if (
                state.available_minor + snapshot.prior_funds.get(eid, 0) + amount
                > envelope.fund_limit_minor
            ):
                raise ValueError("Взнос превышает предел фонда. Пересчитайте план.")
    end, confirmed = next_reliable_income(snapshot)
    through = end - DAY if confirmed else end
    due = defaultdict(int)
    for bill in bill_occurrences(snapshot, through):
        if not bill.is_paid and bill.year_month not in snapshot.closed_months:
            due[bill.envelope.id, bill.year_month] += bill.unpaid_minor
    shortage = 0
    for key, amount in due.items():
        state = state_for(states, *key, envelopes[key[0]].monthly_plan_minor)
        shortage += max(
            0,
            amount
            - max(
                0,
                state.available_minor
                + planned[key]
                + (
                    snapshot.prior_funds.get(key[0], 0) if key[1] == month_of(snapshot.as_of) else 0
                ),
            ),
        )
    return {"through": through.isoformat(), "due_count": len(due), "shortage_minor": shortage}


async def _save_plan(
    repo,
    plan,
    receipts,
    snapshot: BudgetSnapshot,
    key: str,
    *,
    supersedes: int | None = None,
    action: str = "propose_plan",
    funding: PlanFunding | None = None,
) -> int:
    if sum(
        i.amount_minor for i in plan.items
    ) != plan.total_income_minor or plan.total_income_minor != sum(
        r.amount_minor for r in receipts
    ):
        raise ValueError("Суммы плана и дохода не совпадают")
    checks = _check_reservations(snapshot, plan.items)
    plan, passive_saved = await _save_passive(repo, plan, snapshot, receipts, funding)
    raw_ids = [receipt.transaction_id for receipt in receipts]
    basis = {
        "fingerprint": _fingerprint(snapshot, receipts),
        "supersedes": supersedes,
        "receipts": [asdict(receipt) for receipt in receipts],
    }
    if funding is not None:
        basis["funding"] = funding.basis()
    if plan.credit_card_payoff_minor:
        basis["credit_card_debt_minor"] = snapshot.credit_card_debt_minor
        basis["credit_card_account_id"] = snapshot.role_accounts["credit_card_pool"]
    row = await repo.insert(
        allocation_plans,
        year_month=month_of(plan.as_of),
        trigger_raw_tx_id=raw_ids[0],
        trigger_raw_tx_ids=raw_ids,
        idempotency_key=key,
        total_income_minor=plan.total_income_minor,
        window_end_date=plan.window_end,
        future_gap_reserve_minor=plan.future_gap_reserve_minor,
        basis=basis,
        transfer_summary={
            **_summary(plan),
            "checks": checks,
            **({"passive_saved": passive_saved} if passive_saved else {}),
        },
    )
    await audit(
        repo,
        actor="user" if supersedes else "waterfall_engine",
        entity_type="allocation_plan",
        entity_id=row["id"],
        action=action,
        after={"receipt_ids": raw_ids, "supersedes": supersedes},
        key=key,
    )
    for item in plan.items:
        await repo.insert(
            allocation_plan_items,
            plan_id=row["id"],
            year_month=item.year_month,
            priority_tier=item.tier,
            target_type=item.target_type,
            envelope_id=item.envelope_id,
            one_off_goal_id=item.goal_id,
            amount_minor=item.amount_minor,
            account_role=item.account_role,
            reason=item.reason,
        )
    return row["id"]


class WaterfallService:
    def __init__(self, db, strategy: WaterfallStrategy | None = None) -> None:
        self.db = db
        self.strategy = strategy or WaterfallStrategy()

    async def propose(
        self, transaction_ids: Sequence[int], *, as_of: date, idempotency_key: str
    ) -> int:
        raw_ids = tuple(sorted(transaction_ids))
        if len(raw_ids) != len(set(raw_ids)):
            raise ValueError("A receipt may only be included once")
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if previous := await existing_action(repo, idempotency_key):
                if previous["action"] != "propose_plan" or previous["after_state"][
                    "receipt_ids"
                ] != list(raw_ids):
                    raise ValueError("Idempotency key is in use for a different action")
                return int(previous["entity_id"])
            receipts = await _confirmed_receipts(repo, raw_ids, as_of)
            snapshot = await _live_snapshot(repo, as_of, receipts)
            if (await repo.get(budget_periods, year_month=month_of(as_of)))["status"] != "open":
                raise ValueError("Plan period is closed")
            plan = self.strategy.compute_plan(snapshot, receipts)
            return await _save_plan(repo, plan, receipts, snapshot, idempotency_key)

    async def amend(self, plan_id: int, amounts: Mapping[int, int], *, idempotency_key: str) -> int:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if prior := await existing_action(repo, idempotency_key):
                if prior["action"] != "amend_plan" or prior["after_state"]["supersedes"] != plan_id:
                    raise ValueError("Idempotency key is in use for a different action")
                return int(prior["entity_id"])
            record = await repo.get(allocation_plans, id=plan_id)
            if record is None or record["status"] != "proposed":
                raise ValueError("Plan is missing or no longer proposed")
            as_of = date.fromisoformat(record["transfer_summary"]["as_of"])
            receipts = await _confirmed_receipts(repo, tuple(record["trigger_raw_tx_ids"]), as_of)
            snapshot, funding = await _read_plan_basis(repo, record, as_of, receipts)
            fingerprint = _fingerprint(snapshot, receipts)
            if any(
                match.candidates or match.ambiguous
                for match in await _plan_transfer_matches(repo, record, as_of)
            ):
                raise PlanReconciliationRequired
            if record["basis"]["fingerprint"] != fingerprint:
                raise ValueError("Plan is stale; calculate a new proposal")
            originals = await repo.rows(
                allocation_plan_items,
                allocation_plan_items.c.plan_id == plan_id,
                order_by=(allocation_plan_items.c.id,),
            )
            if amounts.keys() - {item["id"] for item in originals}:
                raise ValueError("Unknown plan item")
            items = []
            for item in originals:
                original = item["amount_minor"]
                adjusted = amounts.get(item["id"], original)
                if type(adjusted) is not int or adjusted < 0:
                    raise ValueError("A modified amount must be non-negative whole minor units")
                if item["priority_tier"] == "P0" and adjusted != original:
                    raise ValueError("Mandatory reserves are fixed")
                if adjusted:
                    items.append(
                        PlanItem(
                            item["priority_tier"],
                            item["target_type"],
                            adjusted,
                            item["year_month"],
                            item["account_role"],
                            item["reason"],
                            item["envelope_id"],
                            item["one_off_goal_id"],
                        )
                    )
            if sum(item.amount_minor for item in items) != record["total_income_minor"]:
                raise ValueError("A modified plan must allocate the entire receipt")
            _validate_modified_allocations(snapshot, items)
            computed = self.strategy.compute_plan(
                snapshot,
                receipts,
                funded_sources=funding.sources if funding else None,
            )
            amended = _physical_plan(
                replace(computed, items=tuple(items)), snapshot, receipts, funding
            )
            new_id = await _save_plan(
                repo,
                amended,
                receipts,
                snapshot,
                idempotency_key,
                supersedes=plan_id,
                action="amend_plan",
                funding=funding,
            )
            await repo.update(
                allocation_plans, allocation_plans.c.id == plan_id, status="superseded"
            )
            return new_id

    async def recalculate(self, plan_id: int, *, idempotency_key: str) -> int:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if prior := await existing_action(repo, idempotency_key):
                if (
                    prior["action"] != "recalculate_plan"
                    or prior["after_state"]["supersedes"] != plan_id
                ):
                    raise ValueError("Idempotency key is in use for a different action")
                return int(prior["entity_id"])
            record = await repo.get(allocation_plans, id=plan_id)
            if record is None or record["status"] != "proposed":
                raise ValueError("Plan is missing or no longer proposed")
            as_of = date.fromisoformat(record["transfer_summary"]["as_of"])
            if any(
                match.candidates and match.reimbursement_minor
                for match in await _plan_transfer_matches(repo, record, as_of)
            ):
                raise PlanReconciliationRequired
            receipts = await _confirmed_receipts(repo, tuple(record["trigger_raw_tx_ids"]), as_of)
            snapshot = await _live_snapshot(repo, as_of, receipts)
            funding = await _trace_plan_funds(repo, record, receipts, snapshot.role_accounts)
            snapshot = await _funded_snapshot(repo, as_of, receipts, snapshot, funding)
            if (await repo.get(budget_periods, year_month=month_of(as_of)))["status"] != "open":
                raise ValueError("Plan period is closed")
            replacement = await _save_plan(
                repo,
                self.strategy.compute_plan(
                    snapshot,
                    receipts,
                    funded_sources=funding.sources,
                    daily_spent_minor=sum(funding.spending.values()),
                ),
                receipts,
                snapshot,
                idempotency_key,
                supersedes=plan_id,
                action="recalculate_plan",
                funding=funding,
            )
            await repo.update(
                allocation_plans, allocation_plans.c.id == plan_id, status="superseded"
            )
            return replacement

    async def reconciliation(self, plan_id: int) -> tuple[PlanTransferMatch, ...]:
        async with self.db.transaction() as repo:
            plan = await repo.get(allocation_plans, id=plan_id)
            if plan is None or plan["status"] != "proposed":
                raise ValueError("Plan is missing or no longer proposed")
            as_of = date.fromisoformat(plan["transfer_summary"]["as_of"])
            return await _plan_transfer_matches(repo, plan, as_of)

    async def apply(
        self,
        plan_id: int,
        *,
        idempotency_key: str,
        reconcile: bool = False,
        reconcile_if_complete: bool = False,
        force: bool = False,
    ) -> bool:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if await existing_action(repo, idempotency_key):
                return False
            plan = await repo.get(allocation_plans, id=plan_id)
            if plan is None or plan["status"] != "proposed":
                raise ValueError("Plan is missing or no longer proposed")
            as_of = date.fromisoformat(plan["transfer_summary"]["as_of"])
            matches = await _plan_transfer_matches(repo, plan, as_of)
            if not force and any(match.ambiguous for match in matches):
                if reconcile:
                    raise ValueError("Several transactions match a planned transfer")
                raise PlanReconciliationRequired
            receipts = await _confirmed_receipts(repo, tuple(plan["trigger_raw_tx_ids"]), as_of)
            observed = [
                (row, match.reimbursement_minor)
                for match in matches
                if match.matched
                for row in match.candidates
            ]
            complete = bool(matches) and all(match.matched for match in matches)
            if not (reconcile or force):
                if reconcile_if_complete and observed and not complete:
                    raise PlanReconciliationRequired
                try:
                    await self._validate_live_basis(
                        repo,
                        plan,
                        as_of,
                        receipts,
                        observed,
                        allow_reconciliation=reconcile_if_complete and bool(matches),
                    )
                except PlanReconciliationRequired:
                    if not (reconcile_if_complete and complete):
                        raise
                    reconcile = True
            if reconcile or force:
                if not force and not complete:
                    raise ValueError("Not all planned transfers are present")
                if not _same_receipts(plan, receipts):
                    raise ValueError("Plan receipts changed after the transfers")
                if not force:
                    await _read_plan_basis(repo, plan, as_of, receipts)
            items = await repo.rows(
                allocation_plan_items,
                allocation_plan_items.c.plan_id == plan_id,
                order_by=(allocation_plan_items.c.id,),
            )
            periods = sorted({month_of(as_of), *(item["year_month"] for item in items)})
            await ensure_states(repo, periods)
            for month in periods:
                if (await repo.get(budget_periods, year_month=month))["status"] != "open":
                    raise ValueError("Cannot apply a plan to a closed period")
            if sum(item["amount_minor"] for item in items) != plan["total_income_minor"]:
                raise ValueError("Stored plan does not conserve income")
            if reconcile or force:
                live = await read_cashflow_snapshot(repo, as_of, receipts)
                _check_reservations(
                    live,
                    [
                        PlanItem(
                            i["priority_tier"],
                            i["target_type"],
                            i["amount_minor"],
                            i["year_month"],
                            i["account_role"],
                            i["reason"],
                            i["envelope_id"],
                            i["one_off_goal_id"],
                        )
                        for i in items
                    ],
                    matched_transfers=complete,
                )
            scheduled = [
                item
                for item in items
                if item["target_type"] == "gap_reserve" and item["reason"].startswith("expense:")
            ]
            if scheduled:
                booked = await read_expense_reserves(repo)
                for item in scheduled:
                    event = await repo.get(timeline_overrides, event_key=item["reason"])
                    if (
                        event is None
                        or event["is_paid"]
                        or booked.get(item["reason"], 0) + item["amount_minor"]
                        > event["amount_minor"]
                    ):
                        raise ValueError("Разовый расход изменился. Пересчитайте план.")

            without_transfer = plan["transfer_summary"].get(
                "reimbursement_without_transfer_minor", 0
            )
            if without_transfer:
                available = await net_reimbursement(repo) - await _reimbursement_in_flight(
                    repo, as_of
                )
                if without_transfer > max(0, available):
                    raise ValueError("Plan is stale; calculate a new proposal")
            status = "modified_and_applied" if plan["basis"].get("supersedes") else "applied"
            funding = plan["basis"].get("funding", {})
            verification = {
                "expected_transfers": plan["transfer_summary"]["transfers"],
                "needs_transfer_verification": any(not match.matched for match in matches),
                "verified_transfers": {
                    str(index): [row["id"] for row in match.candidates]
                    for index, match in enumerate(matches)
                    if match.matched
                },
            }
            audit_id = await audit(
                repo,
                actor="user",
                entity_type="allocation_plan",
                entity_id=plan_id,
                action="apply_plan",
                before={"status": plan["status"]},
                after={
                    "status": status,
                    "bank_transfer_raw_ids": [
                        *(int(i) for i in funding.get("transfers", {})),
                        *(row["id"] for row, _ in observed),
                    ],
                    "pre_plan_spending_raw_ids": [int(i) for i in funding.get("spending", {})],
                    "reconciled_original_plan": reconcile,
                    "force_applied": force,
                    **verification,
                },
                key=idempotency_key,
            )
            passive_saved = plan["transfer_summary"].get("passive_saved", {})
            if passive_saved:
                available = await passive_balances(repo)
                for account, amount in passive_saved.items():
                    if available.get(int(account), 0) < amount:
                        raise ValueError("Проценты или кешбэк уже распределены. Пересчитайте план.")
                    await write_postings(
                        repo,
                        (Posting("savings_in", amount),),
                        audit_id=audit_id,
                        day=as_of,
                        plan_id=plan_id,
                        note=f"passive_saved:{account}",
                        batch=f"passive:{account}",
                    )
            for raw_id in map(int, funding.get("spending", {})):
                cross_account = sum(
                    entry["amount_minor"]
                    for entry in await active_postings(repo, raw_id)
                    if entry["note"] == "gateway_paid_daily" and entry["allocation_plan_id"] is None
                )
                if cross_account:
                    settlement_audit_id = await audit(
                        repo,
                        actor="waterfall_engine",
                        entity_type="raw_transaction",
                        entity_id=raw_id,
                        action="offset_pre_plan_daily_spending",
                        after={"plan_id": plan_id, "amount_minor": -cross_account},
                        key=f"pre-plan-daily-spending:{plan_id}:{raw_id}",
                    )
                    await write_postings(
                        repo,
                        (
                            Posting(
                                "adjustment",
                                -cross_account,
                                projection_entry_type="reimbursement_settled",
                                note="pre_plan_daily_spending",
                            ),
                        ),
                        audit_id=settlement_audit_id,
                        day=as_of,
                        plan_id=plan_id,
                        raw_tx_id=raw_id,
                    )
            for item in items:
                kind = item["target_type"]
                if kind == "credit_card_payoff":
                    continue
                note = "gateway_gap_reserve" if kind == "gap_reserve" else item["reason"]
                entry_type = {
                    "savings": "savings_in",
                    "gap_reserve": "gap_reserve",
                }.get(kind, "allocation")
                posting = Posting(
                    entry_type,
                    item["amount_minor"],
                    item["envelope_id"],
                    item["year_month"],
                    goal_id=item["one_off_goal_id"],
                )
                await write_postings(
                    repo,
                    (posting,),
                    audit_id=audit_id,
                    day=as_of,
                    plan_id=plan_id,
                    note=note,
                    batch=str(item["id"]),
                )
                if item["one_off_goal_id"] is not None:
                    goal_id = item["one_off_goal_id"]
                    goal = await repo.get(one_off_goals, id=goal_id)
                    funded, _ = (await goal_posting_totals(repo, goal_id))[goal_id]
                    if goal["status"] == "active" and funded >= goal["target_amount_minor"]:
                        await repo.update(
                            one_off_goals, one_off_goals.c.id == goal_id, status="funded"
                        )
                        await audit(
                            repo,
                            actor="waterfall_engine",
                            entity_type="one_off_goal",
                            entity_id=goal_id,
                            action="fund_goal",
                            before={"status": "active"},
                            after={"status": "funded", "plan_id": plan_id},
                        )
            payoff = plan["transfer_summary"].get("credit_card_payoff_minor", 0)
            if payoff:
                await write_postings(
                    repo,
                    (Posting("credit_card_payoff", payoff),),
                    audit_id=audit_id,
                    day=as_of,
                    plan_id=plan_id,
                )
            await repo.update(
                allocation_plans,
                allocation_plans.c.id == plan_id,
                status=status,
                applied_at=datetime.now(UTC),
                basis={**plan["basis"], **verification},
            )
            if without_transfer:
                settlement_audit_id = await audit(
                    repo,
                    actor="user",
                    entity_type="allocation_plan",
                    entity_id=plan_id,
                    action="confirm_reimbursement",
                    after={"settled_minor": without_transfer, "plan_id": plan_id},
                    reason="reimbursement_netted_without_transfer",
                    key=f"plan-reimbursement-netted:{plan_id}",
                )
                await write_postings(
                    repo,
                    (Posting("reimbursement_settled", -without_transfer),),
                    audit_id=settlement_audit_id,
                    day=as_of,
                    plan_id=plan_id,
                )
            for row, reimbursement in observed:
                if reimbursement:
                    await ensure_states(repo, [month_of(row["tx_date"])])
                    await post_settlement(
                        repo,
                        row,
                        key=f"plan-reimbursement:{plan_id}",
                        plan_id=plan_id,
                        maximum_minor=reimbursement,
                        actor="system_sync",
                    )
            return True

    @staticmethod
    async def _validate_live_basis(
        repo, plan, as_of, receipts, observed, *, allow_reconciliation=False
    ) -> None:
        snapshot, _ = await _read_plan_basis(repo, plan, as_of, receipts)
        fingerprint = plan["basis"]["fingerprint"]
        if fingerprint == _fingerprint(snapshot, receipts):
            return
        gateway = snapshot.role_accounts["gateway"]
        adjustment = sum(
            row["outcome_minor"] * (row["account_from_id"] == gateway)
            - row["income_minor"] * (row["account_to_id"] == gateway)
            for row, _ in observed
        )
        if adjustment:
            adjusted, _ = await _read_plan_basis(
                repo, plan, as_of, receipts, gateway_adjustment=adjustment
            )
            if fingerprint == _fingerprint(adjusted, receipts):
                return
        if observed or allow_reconciliation:
            raise PlanReconciliationRequired
        raise ValueError("Plan is stale; calculate a new proposal")

    async def reject(
        self, plan_id: int, *, idempotency_key: str, reason: str | None = None
    ) -> bool:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if await existing_action(repo, idempotency_key):
                return False
            plan = await repo.get(allocation_plans, id=plan_id)
            if plan is None or plan["status"] != "proposed":
                raise ValueError("Plan is missing or no longer proposed")
            await repo.update(allocation_plans, allocation_plans.c.id == plan_id, status="rejected")
            await audit(
                repo,
                actor="user",
                entity_type="allocation_plan",
                entity_id=plan_id,
                action="reject_plan",
                before={"status": "proposed"},
                after={"status": "rejected"},
                reason=reason,
                key=idempotency_key,
            )
            return True


def _validate_modified_allocations(snapshot: BudgetSnapshot, items: Sequence[PlanItem]) -> None:
    state_by_key = {(state.envelope_id, state.year_month): state for state in snapshot.states}
    goal_by_id = {item.id: item for item in snapshot.goals}
    envelope_totals: dict[tuple[int, str], int] = defaultdict(int)
    goal_totals: dict[int, int] = defaultdict(int)
    for item in items:
        if item.envelope_id is not None and item.reason != REIMBURSEMENT_DEFICIT:
            envelope_totals[item.envelope_id, item.year_month] += item.amount_minor
        if item.goal_id is not None:
            goal_totals[item.goal_id] += item.amount_minor
    for key, amount in envelope_totals.items():
        state = state_by_key[key]
        envelope = next(e for e in snapshot.envelopes if e.id == key[0])
        if (
            envelope.fund_limit_minor is not None
            and state.available_minor + snapshot.prior_funds.get(key[0], 0) + amount
            > envelope.fund_limit_minor
        ):
            raise ValueError("Взнос превышает предел накопления фонда")
        if amount + state.allocated_minor > state.plan_minor:
            raise ValueError("A modified allocation exceeds the envelope's monthly plan")
    for goal_id, amount in goal_totals.items():
        goal = goal_by_id[goal_id]
        if amount + goal.funded_minor > goal.target_minor:
            raise ValueError("A modified allocation exceeds the goal")
