from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.application.ports import AccountSnapshot, TransactionSnapshot


def minor(value: Any) -> int:
    try:
        amount = Decimal(str(value)) * 100
        if amount.is_finite() and amount == amount.to_integral_value():
            return int(amount)
    except InvalidOperation:
        pass
    raise ValueError("Zenmoney amount cannot be represented in minor units")


def account_snapshot(raw: dict) -> AccountSnapshot:
    institution = raw.get("institution")
    return AccountSnapshot(
        external_id=raw["id"],
        title=raw["name"],
        institution=institution["name"] if institution else None,
        account_type=raw["type"],
        currency=raw["instrument"],
        balance_minor=minor(raw["balance"]),
        is_archived=raw["isArchived"],
        is_in_balance=raw["isInBalance"],
        raw=raw,
    )


def transaction_snapshot(raw: dict, references: dict) -> TransactionSnapshot:
    expense = raw.get("expense")
    income = raw.get("income")
    merchant = references.get("merchants", {}).get(raw.get("merchantId"), {})
    categories = references.get("categories", {})
    category = categories.get(raw.get("categoryId"), {})
    parent = categories.get(category.get("parentId"), {})
    tags = [categories.get(tag_id, {}).get("name") for tag_id in (raw.get("tagIds") or ())]
    labels = [category.get("name"), parent.get("name"), *tags]
    context = {
        key: value
        for key, value in (
            ("merchantType", merchant.get("merchantType") or merchant.get("type")),
            ("counterpartyType", merchant.get("counterpartyType")),
        )
        if isinstance(value, str) and value
    }
    labels = list(dict.fromkeys(label for label in labels if isinstance(label, str) and label))
    if labels:
        context["categoryLabels"] = labels
    timestamp = raw.get("timestamp")
    return TransactionSnapshot(
        external_id=raw["id"],
        tx_date=date.fromisoformat(raw["date"]),
        expense_account_id=expense["accountId"] if expense is not None else None,
        expense_minor=minor(expense["amount"]) if expense is not None else 0,
        income_account_id=income["accountId"] if income is not None else None,
        income_minor=minor(income["amount"]) if income is not None else 0,
        payee=merchant.get("name") or raw.get("originalPayee"),
        category=raw.get("categoryId"),
        comment=raw.get("comment"),
        is_hold=raw.get("hold", False),
        is_deleted=raw.get("deleted", False),
        raw={**raw, "_zenmoney_references": context} if context else raw,
        tx_timestamp=datetime.fromisoformat(timestamp) if timestamp else None,
    )
