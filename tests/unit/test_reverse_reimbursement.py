from datetime import date

import pytest
from test_waterfall import ROLES, fund, mandatory, snapshot

from app.domain.models import ExpectedIncome, Receipt
from app.domain.strategies.waterfall import WaterfallStrategy
from app.interfaces.telegram.formatting import visible_text, waterfall_card


@pytest.mark.parametrize(("outstanding", "transfer_minor"), [(60_000, 10_000), (70_000, 0)])
def test_income_on_card_nets_pending_reimbursement_against_shared_account_transfer(
    outstanding, transfer_minor
):
    day = date(2026, 11, 17)
    budget = snapshot(
        day,
        (mandatory(1, 20_000, 18), fund(2, 50_000)),
        (ExpectedIncome(1, date(2026, 11, 18), 500_000),),
        gateway_free_minor=500_000,
        pending_reimbursement_minor=outstanding,
        reimbursement_cash_minor=0,
    )
    plan = WaterfallStrategy().compute_plan(budget, [Receipt(1, ROLES["daily_card"], 150_000)])
    assert plan.reimbursement_minor == outstanding
    assert sum(item.amount_minor for item in plan.items) == plan.total_income_minor
    transfers = [move for move in plan.transfers if move.account_to_id == ROLES["gateway"]]
    if transfer_minor:
        (move,) = transfers
        assert move.account_from_id == ROLES["daily_card"]
        assert move.amount_minor == transfer_minor
        assert move.reimbursement_minor == outstanding
        assert move.reimbursement_netted
        assert plan.reimbursement_without_transfer_minor == 0
    else:
        assert not transfers
        assert plan.reimbursement_without_transfer_minor == outstanding
    assert (
        sum(move.amount_minor for move in plan.transfers) + outstanding == plan.total_income_minor
    )


def test_waterfall_text_distinguishes_reverse_netting_from_included_forward_reimbursement():
    summary = {
        "as_of": "2026-11-17",
        "retained": [],
        "transfers": [
            {
                "account_from_id": 2,
                "account_to_id": 1,
                "amount_minor": 1_000,
                "reimbursement_minor": 5_000,
                "reimbursement_netted": True,
            }
        ],
    }
    plan = {"total_income_minor": 6_000, "transfer_summary": summary}
    assert "учтён встречный долг · 50 ₽" in visible_text(str(waterfall_card(plan, {}, ())))
    summary.update(transfers=[], reimbursement_without_transfer_minor=6_000)
    rendered = visible_text(str(waterfall_card(plan, {}, ())))
    assert "Возврат на карту уже учтён · 60 ₽" in rendered
    assert "Какие переводы сделать в банке" not in rendered
