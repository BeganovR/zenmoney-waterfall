from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

DEFAULT_FUND_LIMITS_MINOR = {
    "pharmacy": 1_000_000,
    "clothes_care": 2_500_000,
    "gifts_flowers": 1_000_000,
    "tech_big": 5_000_000,
    "travel": 10_000_000,
}


def daily_balance(allocated_minor: int, spent_minor: int) -> int:
    return allocated_minor - spent_minor


@dataclass(frozen=True, slots=True)
class Envelope:
    id: int
    slug: str
    name: str
    layer: str
    account_role: str
    monthly_plan_minor: int
    priority: int = 100
    due_day: int | None = None
    rollover: bool = False
    control_mode: str = "monthly"
    weekly_fixed_minor: int | None = None
    date_flexibility: str | None = None
    fund_limit_minor: int | None = None


@dataclass(frozen=True, slots=True)
class EnvelopeState:
    envelope_id: int
    year_month: str
    plan_minor: int
    allocated_minor: int = 0
    spent_minor: int = 0
    rollover_minor: int = 0

    @property
    def available_minor(self) -> int:
        return self.rollover_minor + self.allocated_minor - self.spent_minor


@dataclass(frozen=True, slots=True)
class ExpectedIncome:
    source_id: int
    date: date
    amount_minor: int
    is_reliable: bool = True
    is_confirmed: bool = False
    year_month: str | None = None


@dataclass(frozen=True, slots=True)
class BillAdjustment:
    envelope_id: int
    year_month: str
    scheduled_date: date | None = None
    is_paid: bool = False
    installment: int = 1


@dataclass(frozen=True, slots=True)
class ForecastExpense:
    key: str
    day: date
    name: str
    amount_minor: int
    is_paid: bool = False


@dataclass(frozen=True, slots=True)
class Receipt:
    transaction_id: int
    account_id: int
    amount_minor: int


@dataclass(frozen=True, slots=True)
class Goal:
    id: int
    year_month: str
    target_minor: int
    funded_minor: int = 0
    priority: int = 20
    funding_mode: str = "asap"
    split_day: int | None = None
    first_stage_basis_points: int = 5000
    account_role: str = "sinking_funds"
    preferred_day: int | None = None
    spent_minor: int = 0

    @property
    def available_minor(self) -> int:
        return max(0, self.funded_minor - self.spent_minor)


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    as_of: date
    envelopes: tuple[Envelope, ...]
    states: tuple[EnvelopeState, ...]
    expected_income: tuple[ExpectedIncome, ...]
    role_accounts: Mapping[str, int]
    gateway_free_minor: int = 0
    gap_reserved_minor: int = 0
    pending_reimbursement_minor: int = 0
    goals: tuple[Goal, ...] = ()
    daily_reimbursement_in_flight_minor: int = 0
    bill_adjustments: tuple[BillAdjustment, ...] = ()
    forecast_expenses: tuple[ForecastExpense, ...] = ()
    closed_months: tuple[str, ...] = ()
    reimbursement_cash_minor: int | None = None
    credit_card_debt_minor: int = 0
    credit_card_in_flight_minor: int = 0
    credit_card_budgeted_by_role: Mapping[str, int] = field(default_factory=dict)
    gateway_income_for_reimbursement_minor: int = 0
    reimbursement_fund_deficits: Mapping[int, int] = field(default_factory=dict)
    scheduled_expense_reserves: Mapping[str, int] = field(default_factory=dict)
    prior_funds: Mapping[int, int] = field(default_factory=dict)
    net_reimbursement_minor: int = 0

    @property
    def outstanding_reimbursement_minor(self) -> int:
        return max(0, self.pending_reimbursement_minor - self.daily_reimbursement_in_flight_minor)

    @property
    def reimbursement_for_transfer_minor(self) -> int:
        outstanding = self.outstanding_reimbursement_minor
        if self.reimbursement_cash_minor is None:
            return outstanding
        return min(outstanding, self.reimbursement_cash_minor)

    @property
    def credit_card_outstanding_minor(self) -> int:
        return max(0, self.credit_card_debt_minor - self.credit_card_in_flight_minor)

    @property
    def credit_card_unbudgeted_minor(self) -> int:
        return max(
            0, self.credit_card_outstanding_minor - sum(self.credit_card_budgeted_by_role.values())
        )


@dataclass(frozen=True, slots=True)
class PlanItem:
    tier: str
    target_type: str
    amount_minor: int
    year_month: str
    account_role: str
    reason: str
    envelope_id: int | None = None
    goal_id: int | None = None


@dataclass(frozen=True, slots=True)
class Transfer:
    account_from_id: int
    account_to_id: int
    amount_minor: int
    reimbursement_minor: int = 0
    reimbursement_netted: bool = False


@dataclass(frozen=True, slots=True)
class Retained:
    account_id: int
    account_role: str
    amount_minor: int


@dataclass(frozen=True, slots=True)
class Plan:
    as_of: date
    window_end: date
    items: tuple[PlanItem, ...]
    transfers: tuple[Transfer, ...]
    retained: tuple[Retained, ...]
    reimbursement_minor: int
    future_gap_reserve_minor: int
    total_income_minor: int
    credit_card_payoff_minor: int = 0
    credit_card_diverted_by_tier: Mapping[str, int] = field(default_factory=dict)
    income_reimbursement_minor: int = 0

    @property
    def reimbursement_without_transfer_minor(self) -> int:
        return self.reimbursement_minor - sum(
            transfer.reimbursement_minor for transfer in self.transfers
        )
