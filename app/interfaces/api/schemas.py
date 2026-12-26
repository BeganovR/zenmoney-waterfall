from datetime import date
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

MAX_MONEY_MINOR = 10**14
MoneyMinor = Annotated[int, Field(strict=True, ge=0, le=MAX_MONEY_MINOR)]
PositiveMoneyMinor = Annotated[int, Field(strict=True, ge=1, le=MAX_MONEY_MINOR)]
EntityId = Annotated[int, Field(strict=True, gt=0, le=9_007_199_254_740_991)]
DayOfMonth = Annotated[int, Field(strict=True, ge=1, le=31)]
Percentage = Annotated[int, Field(strict=True, ge=0, le=100)]
Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=150, pattern=r"^[^\x00-\x1F\x7F]+$"
    ),
]
YearMonth = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")]
Role = Literal["gateway", "daily_card", "sinking_funds", "savings", "credit_card_pool", "ignored"]
FundingMode = Literal["asap", "split_by_income"]


def _date(value: object) -> date:
    if isinstance(value, str) and len(value) == 10:
        return date.fromisoformat(value)
    raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД")


CalendarDate = Annotated[date, BeforeValidator(_date)]


class GoalBalance(BaseModel):
    model_config = ConfigDict(extra="allow")

    funded_minor: int
    gross_spent_minor: int
    refunded_minor: int
    spent_minor: int


class AccountBalanceCheck(BaseModel):
    model_config = ConfigDict(extra="allow")

    mirror_discrepancy: bool


class BudgetAccount(BaseModel):
    model_config = ConfigDict(extra="allow")

    balance_audit: AccountBalanceCheck | None = None


class BudgetPeriodMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    year_month: YearMonth
    week_end_date: date
    month_end_date: date
    next_income_date: date | None
    next_income_name: str | None
    net_reimbursement_minor: int
    goals: list[GoalBalance]


class BudgetPlanMetadata(BudgetPeriodMetadata):
    accounts: list[BudgetAccount]


class RequestData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Reschedule(RequestData):
    date: CalendarDate


class AccountReconciliation(RequestData):
    mode: Literal["allocate_envelope", "adjust_buffer"]
    envelope_id: EntityId | None = None

    @model_validator(mode="after")
    def validate_envelope(self):
        if self.mode == "allocate_envelope" and self.envelope_id is None:
            raise ValueError("Выберите повседневный конверт")
        if self.mode == "adjust_buffer" and self.envelope_id is not None:
            raise ValueError("Для буфера конверт не нужен")
        return self


class NewExpense(RequestData):
    name: Name
    date: CalendarDate
    amount_minor: PositiveMoneyMinor


class NonEmptyPatch(RequestData):
    @model_validator(mode="after")
    def has_changes(self):
        if not self.model_fields_set:
            raise ValueError("Нет изменений")
        return self


class ExpensePatch(NonEmptyPatch):
    name: Name | None = None
    date: CalendarDate | None = None
    amount_minor: PositiveMoneyMinor | None = None

    @model_validator(mode="after")
    def non_null_changes(self):
        if None in self.model_dump(exclude_unset=True).values():
            raise ValueError("Укажите значения изменённых полей")
        return self


class FundCreate(RequestData):
    name: Name
    monthly_plan_minor: PositiveMoneyMinor
    fund_limit_minor: PositiveMoneyMinor | None = None


class EnvelopePatch(NonEmptyPatch):
    fund_limit_minor: PositiveMoneyMinor | None = None
    monthly_plan_minor: MoneyMinor | None = None
    due_day: DayOfMonth | None = None
    is_active: bool | None = None

    @model_validator(mode="after")
    def non_null_changes(self):
        if any(
            self.model_dump(exclude_unset=True).get(field, True) is None
            for field in ("monthly_plan_minor", "is_active")
        ):
            raise ValueError("Укажите сумму или статус")
        return self


class FundContribution(RequestData):
    fund_id: EntityId
    amount_minor: PositiveMoneyMinor


class GoalCreate(RequestData):
    from_fund: FundContribution | None = None
    name: Name
    target_month: YearMonth
    target_amount_minor: PositiveMoneyMinor
    funding_mode: FundingMode = "asap"
    preferred_day: DayOfMonth | None = None
    stage_day: DayOfMonth | None = None
    stage_percent: Percentage | None = 50


class GoalPatch(NonEmptyPatch):
    from_fund: FundContribution | None = None
    name: Name | None = None
    target_month: YearMonth | None = None
    target_amount_minor: PositiveMoneyMinor | None = None
    funding_mode: FundingMode | None = None
    preferred_day: DayOfMonth | None = None
    stage_day: DayOfMonth | None = None
    stage_percent: Percentage | None = None
    status: Literal["completed"] | None = None

    @model_validator(mode="after")
    def non_null_changes(self):
        if any(
            self.model_dump(exclude_unset=True).get(field, True) is None
            for field in ("name", "target_month", "target_amount_minor", "funding_mode", "status")
        ):
            raise ValueError("Укажите имя, месяц, сумму, режим или статус цели")
        return self


class Binding(RequestData):
    account_id: EntityId
    role: Role
    is_primary: bool = False


class BindingsReplace(RequestData):
    bindings: Annotated[list[Binding], Field(max_length=2048)]


class RulePatch(NonEmptyPatch):
    auto_approve: bool | None = None
    is_active: bool | None = None
    target_envelope_id: EntityId | None = None
    min_amount_minor: MoneyMinor | None = None
    max_amount_minor: MoneyMinor | None = None
    day_start: DayOfMonth | None = None
    day_end: DayOfMonth | None = None

    @model_validator(mode="after")
    def non_null_changes(self):
        if any(
            self.model_dump(exclude_unset=True).get(field, True) is None
            for field in ("auto_approve", "is_active")
        ):
            raise ValueError("Укажите статус правила")
        return self


class Reimbursement(RequestData):
    expense_raw_tx_id: EntityId | None = None
    previous_minor: PositiveMoneyMinor | None = None
    raw_tx_id: EntityId
    amount_minor: PositiveMoneyMinor | None = None


class DailyPart(RequestData):
    source_id: EntityId
    amount_minor: PositiveMoneyMinor


class DailyCoverage(RequestData):
    target_envelope_id: EntityId
    parts: list[DailyPart] = Field(min_length=1, max_length=32)


class Reallocation(RequestData):
    target_envelope_id: EntityId
    source_kind: Literal["goal", "fund", "daily"]
    source_id: EntityId
    amount_minor: PositiveMoneyMinor
