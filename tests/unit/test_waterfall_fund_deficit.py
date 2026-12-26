from datetime import date

import pytest

from app.domain.models import BudgetSnapshot, Envelope, EnvelopeState, ExpectedIncome, Receipt
from app.domain.strategies.waterfall import REIMBURSEMENT_DEFICIT, WaterfallStrategy


@pytest.mark.parametrize(
    ("receipt", "old_cash", "deficit", "reimbursement"),
    ((250_000, 0, 120_000, 120_000), (100_000, 0, 120_000, 13_000), (250_000, 120_000, 0, 120_000)),
)
def test_empty_fund_reimbursement_is_paid_from_cash_left_after_urgent_bill(
    receipt, old_cash, deficit, reimbursement
):
    day = date(2026, 12, 5)
    bill = Envelope(1, "vps", "VPS", "mandatory", "gateway", 87_000, due_day=5)
    fund = Envelope(2, "pharmacy", "Аптека", "sinking_fund", "sinking_funds", 0)
    snapshot = BudgetSnapshot(
        day,
        (bill, fund),
        (EnvelopeState(2, "2026-12", 0, spent_minor=deficit),),
        (ExpectedIncome(1, date(2026, 12, 20), 3_000_000),),
        {"gateway": 1, "sinking_funds": 1, "daily_card": 2, "savings": 3},
        pending_reimbursement_minor=120_000,
        reimbursement_cash_minor=old_cash,
        gateway_income_for_reimbursement_minor=receipt,
        reimbursement_fund_deficits={2: deficit},
    )
    plan = WaterfallStrategy().compute_plan(snapshot, (Receipt(1, 1, receipt),))
    covered = plan.income_reimbursement_minor
    assert covered == reimbursement - old_cash
    assert plan.items[0].envelope_id == bill.id and plan.items[0].amount_minor == 87_000
    assert sum(i.amount_minor for i in plan.items if i.reason == REIMBURSEMENT_DEFICIT) == covered
    assert sum(i.amount_minor for i in plan.items if i.target_type == "savings") == (
        receipt - 87_000 - covered
    )
    assert plan.reimbursement_minor == reimbursement
    movement = next(t for t in plan.transfers if t.account_to_id == 2)
    assert movement.amount_minor == reimbursement == movement.reimbursement_minor
    assert sum(i.amount_minor for i in plan.items) == receipt
    assert sum(x.amount_minor for x in (*plan.retained, *plan.transfers)) == receipt + old_cash
