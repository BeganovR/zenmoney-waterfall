from collections import defaultdict
from datetime import date

from sqlalchemy import case, func, select

from app.application.ledger_store import month_of
from app.application.reimbursement_matches import MATCH_WINDOW
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plans,
    budget_periods,
    envelopes,
    ledger_entries,
    raw_transactions,
)


async def read_credit_card(repo, as_of: date) -> tuple[int | None, int, int, dict[str, int]]:
    account, balance = (
        await repo.session.execute(
            select(accounts.c.id, accounts.c.current_balance_minor)
            .join(account_role_bindings)
            .where(
                account_role_bindings.c.role == "credit_card_pool",
                accounts.c.is_active.is_(True),
                accounts.c.is_archived.is_(False),
                accounts.c.currency == "RUB",
            )
            .order_by(
                accounts.c.current_balance_minor,
                account_role_bindings.c.is_primary.desc(),
                accounts.c.id,
            )
            .limit(1)
        )
    ).one_or_none() or (None, 0)
    debt = max(0, -balance)
    if not debt:
        return account, 0, 0, {}

    net_spending, payments = await _unpaid_spending(repo, account, as_of)
    pending, pending_budgeted = await _payments_in_flight(repo, account, debt, as_of, payments)
    _consume(net_spending, pending_budgeted)
    outstanding = max(0, debt - pending)
    budgeted = {}
    for role, amount in net_spending.items():
        portion = min(outstanding, max(0, amount))
        if portion:
            budgeted[role] = portion
            outstanding -= portion
    return account, debt, min(debt, pending), budgeted


def _consume(spending: dict[str, int], payment: int) -> None:
    for role, amount in spending.items():
        reduction = min(payment, amount)
        spending[role] = amount - reduction
        payment -= reduction
        if not payment:
            break


async def _unpaid_spending(repo, account: int, as_of: date):
    # Bank payments consume existing spending, not purchases made after the payment.
    tx = raw_transactions.c
    entries = ledger_entries.c
    effect = func.coalesce(entries.projection_entry_type, entries.entry_type)
    role = func.coalesce(envelopes.c.account_role, "sinking_funds")
    events = (
        await repo.session.execute(
            select(tx.tx_date, tx.created_at, tx.id, role, func.sum(entries.amount_minor))
            .select_from(
                ledger_entries.join(raw_transactions, entries.raw_tx_id == tx.id)
                .join(budget_periods, entries.year_month == budget_periods.c.year_month)
                .outerjoin(envelopes, entries.envelope_id == envelopes.c.id)
            )
            .where(
                budget_periods.c.status == "open",
                tx.tx_date <= as_of,
                tx.is_deleted.is_(False),
                (entries.envelope_id.is_not(None) | entries.one_off_goal_id.is_not(None)),
                (
                    (effect == "expense") & (tx.account_from_id == account)
                    | (effect == "refund") & (tx.account_to_id == account)
                ),
            )
            .group_by(tx.tx_date, tx.created_at, tx.id, role)
        )
    ).all()
    first_open = await repo.session.scalar(
        select(func.min(budget_periods.c.year_month)).where(budget_periods.c.status == "open")
    )
    oldest = date.fromisoformat(f"{first_open or month_of(as_of)}-01")
    payment_rows = await repo.rows(
        raw_transactions,
        tx.tx_type == "transfer",
        tx.account_to_id == account,
        tx.account_from_id != account,
        tx.income_minor > 0,
        tx.tx_date.between(oldest - MATCH_WINDOW, as_of + MATCH_WINDOW),
        tx.is_hold.is_(False),
        tx.is_deleted.is_(False),
        tx.missing_in_latest_sync.is_(False),
        order_by=(tx.tx_date, tx.created_at, tx.id),
    )
    refunded_transfer_ids = {raw_id for _, _, raw_id, _, amount in events if amount < 0}
    payments = [row for row in payment_rows if row["id"] not in refunded_transfer_ids]
    events = list(events) + [
        (row["tx_date"], row["created_at"], row["id"], "", int(row["income_minor"]))
        for row in payments
        if oldest <= row["tx_date"] <= as_of
    ]
    spending: dict[str, int] = defaultdict(int)
    for _, _, _, account_role, amount in sorted(events):
        if account_role:
            spending[account_role] = max(0, spending[account_role] + int(amount))
        else:
            _consume(spending, int(amount))
    return spending, payments


async def _payments_in_flight(
    repo, card_id: int, debt: int, as_of: date, payments
) -> tuple[int, int]:
    plans = await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
        allocation_plans.c.transfer_summary["credit_card_payoff_minor"].as_integer() > 0,
        allocation_plans.c.year_month.between(month_of(as_of - MATCH_WINDOW), month_of(as_of)),
        order_by=(allocation_plans.c.applied_at, allocation_plans.c.id),
    )
    pending = pending_budgeted = 0
    used = set()
    for plan in plans:
        if plan["basis"].get("credit_card_account_id") != card_id:
            continue
        summary = plan["transfer_summary"]
        plan_day = date.fromisoformat(summary["as_of"])
        if not plan_day <= as_of <= plan_day + MATCH_WINDOW:
            continue
        unobserved = observed = 0
        verification = plan["basis"].get("verified_transfers", {})
        for index, movement in enumerate(summary["transfers"]):
            if movement["account_to_id"] != card_id:
                continue
            amount = movement["amount_minor"]
            if str(index) in verification:
                verified_ids = set(verification[str(index)])
                for row in payments:
                    if row["id"] in verified_ids and row["id"] not in used:
                        used.add(row["id"])
                        observed += row["income_minor"]
                continue
            match = next(
                (
                    row
                    for row in payments
                    if row["id"] not in used
                    and row["account_from_id"] == movement["account_from_id"]
                    and row["income_minor"] == row["outcome_minor"] == amount
                    and row["created_at"] > plan["created_at"]
                    and plan_day <= row["tx_date"] <= min(as_of, plan_day + MATCH_WINDOW)
                ),
                None,
            )
            if match:
                used.add(match["id"])
                observed += amount
            else:
                unobserved += amount
        total_budgeted = sum(summary["credit_card_diverted_by_tier"].values())
        pending += unobserved + await _balance_settlement_lag(
            repo, card_id, debt, as_of, plan_day, plan, observed
        )
        pending_budgeted += min(unobserved, max(0, total_budgeted - observed))
    return pending, pending_budgeted


async def _balance_settlement_lag(repo, card_id, debt, as_of, plan_day, plan, observed) -> int:
    original_debt = plan["basis"].get("credit_card_debt_minor")
    if not observed or original_debt is None:
        return 0
    tx = raw_transactions.c
    debt_change = await repo.session.scalar(
        select(
            func.coalesce(
                func.sum(
                    case((tx.account_from_id == card_id, tx.outcome_minor), else_=0)
                    - case((tx.account_to_id == card_id, tx.income_minor), else_=0)
                ),
                0,
            )
        ).where(
            tx.created_at > plan["created_at"],
            tx.tx_date.between(plan_day, as_of),
            ~tx.is_deleted,
            ~tx.missing_in_latest_sync,
            (tx.account_from_id == card_id) | (tx.account_to_id == card_id),
        )
    )
    expected = max(0, original_debt + int(debt_change))
    return min(max(0, debt - expected), observed)
