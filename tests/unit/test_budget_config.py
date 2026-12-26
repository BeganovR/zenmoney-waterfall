from datetime import date

import pytest

from app.budget_config import incomes, subscription_plan
from app.infrastructure.db.historical_replay import _likely_source
from app.infrastructure.db.seed import _bindings


@pytest.mark.parametrize("bad", ["1", "4", "5", "6", "0", "-1", "x", ""])
def test_reject_duplicate_missing_foreign_or_archived_accounts(monkeypatch, bad):
    rows = [
        {"id": i, "is_archived": i == 5, "is_active": True, "currency": "RUB" if i != 4 else "EUR"}
        for i in range(1, 6)
    ]
    for key, value in (("DAILY", "1"), ("GATEWAY", bad), ("SAVINGS", "3")):
        monkeypatch.setenv(f"BUDGET_{key}_ID", value)
    with pytest.raises(ValueError, match="BUDGET_GATEWAY_ID"):
        _bindings(rows)


@pytest.mark.parametrize(
    "bad",
    [
        '[{"name":"Demo","slug":"pay","day":20,"until":3,"rub":500}]',
        '[{"name":"Demo","slug":"pay","day":20,"rub":-1}]',
        '[{"name":"Demo","slug":"pay","day":1,"rub":5},{"name":"Other","slug":"pay","day":2,"rub":5}]',
    ],
)
def test_invalid_incomes_hide_values(monkeypatch, bad):
    monkeypatch.setenv("BUDGET_INCOMES", bad)
    with pytest.raises(ValueError, match="BUDGET_INCOMES") as error:
        incomes()
    assert "Demo" not in str(error.value)


def test_no_subscriptions(monkeypatch):
    monkeypatch.setenv("BUDGET_SUBSCRIPTIONS", "{}")
    monkeypatch.setenv("BUDGET_ANNUAL_RESERVE_RUB", "0")
    assert subscription_plan() == (0, 1)


def test_replay_does_not_guess_between_two_sources():
    row = {
        "tx_type": "income",
        "tx_date": date(2028, 4, 1),
        "income_minor": 40000,
        "is_hold": False,
        "is_deleted": False,
    }
    source = {
        "slug": "first",
        "expected_day": 1,
        "expected_day_end": 5,
        "expected_amount_minor": 40000,
    }
    assert _likely_source(row, [source, {**source, "slug": "second"}]) is None
