from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date
from itertools import groupby

from sqlalchemy import select

from app.domain.cashflow import expected_month_income
from app.domain.models import BudgetSnapshot, Envelope, EnvelopeState, Goal, Receipt
from app.domain.strategies.waterfall import WaterfallStrategy
from app.domain.weekly import DAY, month_end, month_key, month_start

from .models import (
    account_role_bindings,
    accounts,
    envelopes,
    income_sources,
    one_off_goals,
    raw_transactions,
)
from .uow import Database


def _envelope(row):
    return Envelope(**{field: row[field] for field in Envelope.__dataclass_fields__})


def _likely_source(row, sources):
    if row["tx_type"] != "income" or row["is_hold"] or row["is_deleted"]:
        return None
    day = row["tx_date"].day
    matches = [
        item["slug"]
        for item in sources
        if item["expected_amount_minor"] == row["income_minor"]
        and item["expected_day"] <= day <= (item["expected_day_end"] or item["expected_day"])
    ]
    return matches[0] if len(matches) == 1 else None


def _forecast(on, sources, matched):
    current_month = month_start(on)
    expected = []
    while current_month <= on + 45 * DAY:
        for source in sources:
            hit = matched.get((month_key(current_month), source["slug"]))
            actual_day = hit["tx_date"] if hit and hit["tx_date"] <= on else None
            candidate = expected_month_income(
                source["id"],
                current_month,
                source["expected_amount_minor"],
                source["expected_day"],
                source["expected_day_end"],
                as_of=on,
                is_reliable=source["is_reliable"],
                actual_day=actual_day,
            )
            if candidate is not None:
                expected.append(candidate)
        current_month = month_end(current_month) + DAY
    return tuple(expected)


def replay(envelope_rows, sources, goals, roles, tracked, transactions):
    matched = defaultdict(list)
    for row in transactions:
        if row["account_to_id"] not in tracked:
            continue
        slug = _likely_source(row, sources)
        if slug:
            matched[month_key(row["tx_date"]), slug].append(row)
    selected = {key: rows[0] for key, rows in matched.items() if len(rows) == 1}
    activity = [(row, "receipt") for row in selected.values()]
    loan_id = next((e["id"] for e in envelope_rows if e["slug"] == "loans"), None)
    activity.extend(
        (row, "loan")
        for row in transactions
        if row["tx_type"] == "expense"
        and not row["is_deleted"]
        and not row["is_hold"]
        and row["account_from_id"] in tracked
        and loan_id is not None
        and (row["comment"] or "").strip().casefold() == "погашение кредита"
    )
    activity.sort(key=lambda event: event[0]["tx_date"])

    definitions = tuple(_envelope(row) for row in envelope_rows)
    by_id = {envelope.id: envelope for envelope in definitions}
    states = {}
    funded_goals = Counter()
    monthly = defaultdict(Counter)
    reserves = Counter()
    strategy = WaterfallStrategy()

    for on, events in groupby(activity, key=lambda event: event[0]["tx_date"]):
        month = month_key(on)
        receipts = []
        for row, kind in events:
            if kind == "receipt":
                receipts.append(Receipt(row["id"], row["account_to_id"], row["income_minor"]))
            else:
                key = loan_id, month
                state = states.get(
                    key, EnvelopeState(loan_id, month, by_id[loan_id].monthly_plan_minor)
                )
                states[key] = replace(state, spent_minor=state.spent_minor + row["outcome_minor"])
                monthly[month].update(loan_payments=1, loan_minor=row["outcome_minor"])
        if not receipts:
            continue
        snapshot = BudgetSnapshot(
            on,
            definitions,
            tuple(states.values()),
            _forecast(on, sources, selected),
            roles,
            gap_reserved_minor=reserves[month],
            goals=tuple(
                Goal(
                    row["id"],
                    row["target_month"],
                    row["target_amount_minor"],
                    funded_goals[row["id"]],
                    row["priority"],
                    row["funding_mode"],
                    row["stage_day"],
                    (row["stage_percent"] or 0) * 100,
                )
                for row in goals
            ),
        )
        plan = strategy.compute_plan(snapshot, receipts)
        assert sum(item.amount_minor for item in plan.items) == plan.total_income_minor
        assert all(item.account_from_id != item.account_to_id for item in plan.transfers)
        assert (
            sum(t.amount_minor for t in plan.transfers) + sum(r.amount_minor for r in plan.retained)
            == plan.total_income_minor
        )
        reserves[month] += plan.future_gap_reserve_minor
        monthly[month].update(
            grouped_plans=1,
            receipts=len(receipts),
            income_minor=plan.total_income_minor,
            gap_reserve_minor=plan.future_gap_reserve_minor,
        )
        for item in plan.items:
            if item.envelope_id is not None:
                key = item.envelope_id, item.year_month
                state = states.get(
                    key, EnvelopeState(*key, by_id[item.envelope_id].monthly_plan_minor)
                )
                states[key] = replace(
                    state, allocated_minor=state.allocated_minor + item.amount_minor
                )
            elif item.goal_id is not None:
                funded_goals[item.goal_id] += item.amount_minor
            elif item.target_type == "savings":
                monthly[month]["waterfall_savings_minor"] += item.amount_minor
    totals = Counter()
    for value in monthly.values():
        totals.update(value)
    counts = Counter(slug for _, slug in selected)
    return {
        "operations_read": len(transactions),
        "ambiguous_income_source_months": len(matched) - len(selected),
        "unmatched_completed_income_operations": sum(
            row["tx_type"] == "income" and not row["is_hold"] and not row["is_deleted"]
            for row in transactions
        )
        - sum(counts.values()),
        "matched_receipts": dict(sorted(counts.items())),
        "totals": dict(totals),
        "by_month": dict(sorted(monthly.items())),
    }


async def run_historical_replay(db: Database, start: date, end: date) -> dict:
    if start > end:
        raise ValueError("Start must be on or before end")
    async with db.transaction() as repo:
        session = repo.session
        queries = (
            select(envelopes).where(envelopes.c.is_active).order_by(envelopes.c.id),
            select(income_sources).where(income_sources.c.is_active).order_by(income_sources.c.id),
            select(one_off_goals)
            .where(one_off_goals.c.status == "active")
            .order_by(one_off_goals.c.id),
            select(raw_transactions)
            .where(raw_transactions.c.tx_date.between(start, end))
            .order_by(
                raw_transactions.c.tx_date,
                raw_transactions.c.created_at,
                raw_transactions.c.zenmoney_tx_id,
            ),
        )
        definitions, sources, goals, transactions = [
            (await session.execute(query)).mappings().all() for query in queries
        ]
        bindings = (
            (
                await session.execute(
                    select(account_role_bindings)
                    .join(accounts, accounts.c.id == account_role_bindings.c.account_id)
                    .where(accounts.c.is_active, ~accounts.c.is_archived)
                )
            )
            .mappings()
            .all()
        )
        roles = {row["role"]: row["account_id"] for row in bindings if row["is_primary"]}
        tracked = {row["account_id"] for row in bindings if row["role"] != "ignored"}
    if not transactions:
        raise ValueError("No operations for the interval. Run MCP backfill first.")
    if not {"gateway", "daily_card", "sinking_funds", "savings"}.issubset(roles):
        raise ValueError("Seed account bindings before replay")
    return replay(definitions, sources, goals, roles, tracked, transactions)
