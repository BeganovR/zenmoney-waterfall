from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    external_id: str
    title: str
    institution: str | None
    account_type: str
    currency: str
    balance_minor: int
    is_archived: bool
    is_in_balance: bool
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TransactionSnapshot:
    external_id: str
    tx_date: date
    expense_account_id: str | None
    expense_minor: int
    income_account_id: str | None
    income_minor: int
    payee: str | None
    category: str | None
    comment: str | None
    is_hold: bool
    is_deleted: bool
    raw: dict[str, Any]
    tx_timestamp: datetime | None = None

    @property
    def tx_type(self) -> str:
        if self.expense_account_id is not None:
            return "transfer" if self.income_account_id is not None else "expense"
        if self.income_account_id is not None:
            return "income"
        raise ValueError("An operation must have an expense or income side")


@dataclass(frozen=True, slots=True)
class TransactionPage:
    data: tuple[TransactionSnapshot, ...]
    next_cursor: str | None


class ZenmoneyGateway(Protocol):
    async def list_accounts(self) -> Sequence[AccountSnapshot]: ...

    async def list_categories(self) -> Mapping[str, Any]: ...

    async def list_transactions(
        self, start: date, end: date, cursor: str | None = None
    ) -> TransactionPage: ...
