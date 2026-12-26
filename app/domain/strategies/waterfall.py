from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date

from app.domain.cashflow import (
    FORECAST_DAYS,
    bill_installments,
    bill_occurrences,
    next_reliable_income,
    projected_cashflow,
    state_for,
)
from app.domain.models import (
    BudgetSnapshot,
    Envelope,
    Plan,
    PlanItem,
    Receipt,
    Retained,
    Transfer,
)
from app.domain.money import round_ratio
from app.domain.strategies.base import AllocationStrategy
from app.domain.weekly import DAY, month_end, month_key, month_start, window_target

REIMBURSEMENT_DEFICIT = "fund_reimbursement_deficit"


def _months(start: date, end: date) -> Iterable[date]:
    month = month_start(start)
    while month <= end:
        yield month
        month = month_end(month) + DAY


def bank_movements(
    items: Sequence[PlanItem],
    receipts: Sequence[Receipt],
    roles: Mapping[str, int],
    outstanding_reimbursement: int,
    *,
    forward_reimbursement_minor: int | None = None,
    credit_card_diversions: Sequence[int] | None = None,
    funded_sources: Mapping[int, int] | None = None,
    daily_spent_minor: int = 0,
) -> tuple[tuple[Transfer, ...], tuple[Retained, ...], int]:
    sources: dict[int, int] = defaultdict(int)
    if funded_sources is None:
        for receipt in receipts:
            sources[receipt.account_id] += receipt.amount_minor
    else:
        sources.update(funded_sources)

    retained: dict[tuple[int, str], int] = defaultdict(int)
    destinations: dict[int, int] = defaultdict(int)
    gateway = roles.get("gateway")
    preferred = roles.get("daily_card")
    sinking = roles.get("sinking_funds")
    income_reimbursement = sum(
        item.amount_minor for item in items if item.reason == REIMBURSEMENT_DEFICIT
    )
    if income_reimbursement:
        if gateway is None or gateway != sinking or preferred is None or gateway == preferred:
            raise ValueError("A reimbursement deficit needs a shared gateway and a daily card")
        if income_reimbursement > sources[gateway]:
            raise ValueError("Reimbursement funding exceeds the receipts on the gateway")
        sources[gateway] -= income_reimbursement

    def distribute(role: str, amount: int) -> None:
        if not amount:
            return
        destination = roles.get(role)
        if destination is None:
            raise ValueError(f"Missing primary account for {role}")
        same_account = min(sources.get(destination, 0), amount)
        if same_account:
            sources[destination] -= same_account
            retained[destination, role] += same_account
        destinations[destination] += amount - same_account

    for index, item in enumerate(items):
        if item.reason == REIMBURSEMENT_DEFICIT:
            continue
        diverted = credit_card_diversions[index] if credit_card_diversions is not None else 0
        distribute("credit_card_pool", diverted)
        amount = item.amount_minor - diverted
        if item.account_role == "daily_card":
            spent = min(amount, daily_spent_minor)
            amount -= spent
            daily_spent_minor -= spent
        distribute(item.account_role, amount)
    if daily_spent_minor:
        raise ValueError("Уже потраченная сумма превышает выделение на повседневные траты")

    transfers = []
    reimbursement = 0
    forward_limit = forward_reimbursement_minor
    if income_reimbursement and forward_limit is not None:
        forward_limit += income_reimbursement
    for destination, needed in destinations.items():
        for source in sorted(sources):
            amount = min(sources[source], needed)
            if amount == 0:
                continue
            sources[source] -= amount
            needed -= amount
            remaining_reimbursement = outstanding_reimbursement - reimbursement
            reverse = (
                not income_reimbursement
                and source == preferred
                and destination == gateway == sinking
            )
            if reverse:
                offset = min(amount, remaining_reimbursement)
                amount -= offset
            elif source == gateway == sinking and destination == preferred:
                offset = remaining_reimbursement
                if forward_limit is not None:
                    offset = min(offset, forward_limit)
                amount += offset
            else:
                offset = 0
            reimbursement += offset
            if amount:
                transfers.append(
                    Transfer(
                        source,
                        destination,
                        amount,
                        offset,
                        reimbursement_netted=reverse and offset > 0,
                    )
                )
        if needed:
            raise ValueError("Allocated funds exceed receipts")
    if not reimbursement and gateway is not None and gateway == sinking and preferred != gateway:
        offset = min(outstanding_reimbursement, forward_limit or income_reimbursement)
        if offset and preferred is not None:
            transfers.append(Transfer(gateway, preferred, offset, offset))
            reimbursement = offset
    if any(sources.values()):
        raise ValueError("Some receipt funds remain unallocated")
    return (
        tuple(transfers),
        tuple(Retained(account, role, amount) for (account, role), amount in retained.items()),
        reimbursement,
    )


def _credit_card_diversions(
    snapshot: BudgetSnapshot, items: Sequence[PlanItem]
) -> tuple[tuple[int, ...], int]:
    remaining = dict(snapshot.credit_card_budgeted_by_role)
    direct = sum(item.amount_minor for item in items if item.target_type == "credit_card_payoff")
    unpaid = max(0, snapshot.credit_card_outstanding_minor - direct)
    diversions = []
    for item in items:
        diverted = 0
        if (
            item.target_type in {"envelope", "one_off_goal"}
            and item.reason != REIMBURSEMENT_DEFICIT
        ):
            diverted = min(unpaid, item.amount_minor, remaining.get(item.account_role, 0))
            if diverted:
                unpaid -= diverted
                remaining[item.account_role] -= diverted
        diversions.append(diverted)
    return tuple(diversions), direct + sum(diversions)


def plan_bank_movements(
    plan: Plan,
    snapshot: BudgetSnapshot,
    receipts: Sequence[Receipt],
    *,
    funded_sources: Mapping[int, int] | None = None,
    daily_spent_minor: int = 0,
) -> Plan:
    diversions, payoff = _credit_card_diversions(snapshot, plan.items)
    by_tier: dict[str, int] = defaultdict(int)
    for item, diverted in zip(plan.items, diversions, strict=True):
        if diverted:
            by_tier[item.tier] += diverted
    transfers, retained, reimbursement = bank_movements(
        plan.items,
        receipts,
        snapshot.role_accounts,
        snapshot.outstanding_reimbursement_minor,
        forward_reimbursement_minor=snapshot.reimbursement_for_transfer_minor,
        credit_card_diversions=diversions,
        funded_sources=funded_sources,
        daily_spent_minor=daily_spent_minor,
    )
    return replace(
        plan,
        transfers=transfers,
        retained=retained,
        reimbursement_minor=reimbursement,
        credit_card_payoff_minor=payoff,
        credit_card_diverted_by_tier=dict(by_tier),
        income_reimbursement_minor=sum(
            item.amount_minor for item in plan.items if item.reason == REIMBURSEMENT_DEFICIT
        ),
    )


class _Allocation:
    def __init__(self, snapshot: BudgetSnapshot, total_minor: int):
        self.snapshot = snapshot
        self.remaining = total_minor
        self.items: list[PlanItem] = []
        self.states = {(state.envelope_id, state.year_month): state for state in snapshot.states}
        self.funded: dict[tuple[int, str], int] = defaultdict(int)

    def add(
        self,
        tier: str,
        kind: str,
        target: int,
        month: str,
        role: str,
        reason: str,
        *,
        envelope_id: int | None = None,
        goal_id: int | None = None,
    ) -> int:
        amount = min(self.remaining, max(0, target))
        if amount:
            self.items.append(
                PlanItem(tier, kind, amount, month, role, reason, envelope_id, goal_id)
            )
            self.remaining -= amount
        return amount

    def fund(
        self,
        envelope: Envelope,
        month: date,
        tier: str,
        reason: str,
        *,
        through: date | None = None,
        target_minor: int | None = None,
    ) -> None:
        key = month_key(month)
        state = state_for(self.states, envelope.id, key, envelope.monthly_plan_minor)
        if tier == "P0" and state.spent_minor >= state.plan_minor:
            return
        target = target_minor
        if target is None:
            target = (
                state.plan_minor
                if through is None
                else window_target(envelope, state.plan_minor, through)
            )
        already = state.allocated_minor + self.funded[envelope.id, key]
        if tier == "P4" and (limit := envelope.fund_limit_minor) is not None:
            balance = state.available_minor + self.snapshot.prior_funds.get(envelope.id, 0)
            target = min(target, state.allocated_minor + max(0, limit - balance))
        funded = self.add(
            tier,
            "envelope",
            target - already,
            key,
            envelope.account_role,
            reason,
            envelope_id=envelope.id,
        )
        self.funded[envelope.id, key] += funded


class WaterfallStrategy(AllocationStrategy):
    def compute_plan(
        self,
        snapshot: BudgetSnapshot,
        receipts: Sequence[Receipt],
        *,
        funded_sources: Mapping[int, int] | None = None,
        daily_spent_minor: int = 0,
    ) -> Plan:
        if not receipts or any(
            type(receipt.amount_minor) is not int or receipt.amount_minor <= 0
            for receipt in receipts
        ):
            raise ValueError("A plan requires positive actual receipts in integer minor units")
        if len({receipt.transaction_id for receipt in receipts}) != len(receipts):
            raise ValueError("A receipt can be included only once")

        total = sum(receipt.amount_minor for receipt in receipts)
        today = snapshot.as_of
        current_month = month_key(today)
        window_end, next_is_confirmed = next_reliable_income(snapshot)
        last_day = window_end - DAY
        payment_end = last_day if next_is_confirmed else window_end
        groups = {
            layer: sorted(
                (envelope for envelope in snapshot.envelopes if envelope.layer == layer),
                key=lambda envelope: (envelope.priority, envelope.id),
            )
            for layer in ("mandatory", "daily", "sinking_fund")
        }
        mandatory = sorted(
            groups["mandatory"],
            key=lambda envelope: (envelope.due_day or 31, envelope.priority, envelope.id),
        )
        if any(envelope.due_day is None for envelope in mandatory):
            raise ValueError("Every mandatory envelope needs a due day")

        urgent = _Allocation(snapshot, total)
        if "credit_card_pool" in snapshot.role_accounts:
            urgent.add(
                "P0",
                "credit_card_payoff",
                snapshot.credit_card_unbudgeted_minor,
                current_month,
                "credit_card_pool",
                "credit_card_payoff",
            )
        bills = sorted(
            bill_occurrences(snapshot, payment_end),
            key=lambda bill: (
                bill.due_on,
                bill.envelope.priority,
                bill.envelope.id,
                bill.year_month,
            ),
        )
        unpaid_due: dict[tuple[int, str], int] = defaultdict(int)
        for bill in bills:
            if not bill.is_paid and bill.year_month not in snapshot.closed_months:
                month = date.fromisoformat(f"{bill.year_month}-01")
                envelope = bill.envelope
                key = (envelope.id, bill.year_month)
                state = state_for(urgent.states, *key, envelope.monthly_plan_minor)
                unpaid_due[key] += bill.unpaid_minor
                urgent.fund(
                    envelope,
                    month,
                    "P0",
                    "mandatory_due",
                    target_minor=state.spent_minor + unpaid_due[key],
                )

        reserved_for_expenses = 0
        for expense in sorted(snapshot.forecast_expenses, key=lambda item: (item.day, item.key)):
            if expense.is_paid or expense.day > today + FORECAST_DAYS * DAY:
                continue
            reserved_for_expenses += urgent.add(
                "P0",
                "gap_reserve",
                expense.amount_minor - snapshot.scheduled_expense_reserves.get(expense.key, 0),
                current_month,
                "gateway",
                expense.key,
            )

        marked_paid: dict[int, set[int]] = defaultdict(set)
        for bill in snapshot.bill_adjustments:
            if bill.is_paid and bill.year_month == current_month:
                marked_paid[bill.envelope_id].add(bill.installment)
        paid_bills = {
            envelope.id
            for envelope in mandatory
            if envelope.id in marked_paid
            and (
                0 in marked_paid[envelope.id]
                or all(
                    installment in marked_paid[envelope.id]
                    for installment, _ in enumerate(
                        bill_installments(envelope, envelope.monthly_plan_minor), 1
                    )
                )
            )
        }

        def candidate(reserve: int) -> tuple[_Allocation, int]:
            allocation = _Allocation(snapshot, urgent.remaining)
            allocation.items.extend(urgent.items)
            allocation.funded.update(urgent.funded)
            allocation.add(
                "P0", "gap_reserve", reserve, current_month, "gateway", "future_cash_gap"
            )
            self._fund_reimbursement_deficit(allocation, groups["sinking_fund"], current_month)
            self._fund_daily_window(allocation, groups["daily"], last_day)
            self._fund_goals(allocation, window_end)
            for envelope in (*mandatory, *groups["daily"]):
                if envelope.id not in paid_bills:
                    allocation.fund(envelope, today, "P3", "monthly_budget")
            for envelope in groups["sinking_fund"]:
                allocation.fund(envelope, today, "P4", "fund_contribution")
            forecast = projected_cashflow(
                snapshot,
                (
                    (envelope, month, amount)
                    for (envelope, month), amount in allocation.funded.items()
                ),
                credit_card_funded_minor=_credit_card_diversions(snapshot, allocation.items)[1],
            )
            return allocation, max(0, forecast.gap_minor - reserved_for_expenses - reserve)

        allocation, uncovered = candidate(0)
        gap_funded = 0
        if uncovered and urgent.remaining:
            high = urgent.remaining
            max_reserve, best_uncovered = candidate(high)
            if best_uncovered < uncovered:
                # One more kopeck reserved can displace at most one kopeck of envelope funding.
                # Find the smallest generic reserve that achieves the best coverage.
                low = 1
                allocation = max_reserve
                while low < high:
                    middle = (low + high) // 2
                    attempt, remainder = candidate(middle)
                    if remainder <= best_uncovered:
                        high = middle
                        allocation = attempt
                    else:
                        low = middle + 1
                gap_funded = high

        allocation.add(
            "P5", "savings", allocation.remaining, current_month, "savings", "remaining_income"
        )

        return plan_bank_movements(
            Plan(
                today,
                window_end,
                tuple(allocation.items),
                (),
                (),
                0,
                gap_funded + reserved_for_expenses,
                total,
            ),
            snapshot,
            receipts,
            funded_sources=funded_sources,
            daily_spent_minor=daily_spent_minor,
        )

    @staticmethod
    def _fund_reimbursement_deficit(
        allocation: _Allocation, funds: Sequence[Envelope], current_month: str
    ) -> None:
        snapshot = allocation.snapshot
        remaining = min(
            snapshot.gateway_income_for_reimbursement_minor,
            snapshot.outstanding_reimbursement_minor - snapshot.reimbursement_for_transfer_minor,
        )
        for fund in funds:
            target = min(remaining, snapshot.reimbursement_fund_deficits.get(fund.id, 0))
            amount = allocation.add(
                "P0",
                "envelope",
                target,
                current_month,
                fund.account_role,
                REIMBURSEMENT_DEFICIT,
                envelope_id=fund.id,
            )
            remaining -= amount
            allocation.funded[fund.id, current_month] += amount

    @staticmethod
    def _fund_goals(allocation: _Allocation, window_end: date) -> None:
        today = allocation.snapshot.as_of
        current_month = month_key(today)

        def preferred(goal):
            if not goal.preferred_day:
                return date.max
            return date.fromisoformat(f"{goal.year_month}-{goal.preferred_day:02d}")

        for goal in sorted(
            allocation.snapshot.goals, key=lambda goal: (preferred(goal), goal.priority, goal.id)
        ):
            deadline = preferred(goal)
            if goal.year_month != current_month and deadline > window_end:
                continue
            target = goal.target_minor
            if (
                goal.funding_mode == "split_by_income"
                and goal.split_day
                and today.day < goal.split_day
                and deadline > window_end
                and window_end <= month_end(today)
            ):
                target = round_ratio(target * goal.first_stage_basis_points, 10_000)
            allocation.add(
                "P2",
                "one_off_goal",
                target - goal.funded_minor,
                current_month,
                goal.account_role,
                "one_off_goal",
                goal_id=goal.id,
            )

    @staticmethod
    def _fund_daily_window(
        allocation: _Allocation, daily: Sequence[Envelope], last_day: date
    ) -> None:
        for month in _months(allocation.snapshot.as_of, last_day):
            through = min(last_day, month_end(month))
            for envelope in daily:
                allocation.fund(envelope, month, "P1", "daily_window", through=through)
