"""Record debt payments alongside conserved Waterfall allocations."""

from alembic import op

revision = "0008_credit_card_payoff"
down_revision = "0007_telegram_chats"
branch_labels = None
depends_on = None

_ITEMS = "allocation_plan_items"
_LEDGER = "ledger_entries"
_TARGETS = ("envelope", "one_off_goal", "gap_reserve", "savings")
_ROLES = ("gateway", "daily_card", "sinking_funds", "savings")
_ENTRY_TYPES = (
    "allocation",
    "expense",
    "refund",
    "rollover_in",
    "rollover_out",
    "savings_in",
    "reimbursement_accrued",
    "reimbursement_settled",
    "passive_income",
    "gap_reserve",
)


def _checks(*, credit_card: bool) -> None:
    targets = (*_TARGETS, "credit_card_payoff") if credit_card else _TARGETS
    roles = (*_ROLES, "credit_card_pool") if credit_card else _ROLES
    entries = (*_ENTRY_TYPES, "credit_card_payoff") if credit_card else _ENTRY_TYPES
    positive = tuple(
        kind for kind in entries if kind not in {"refund", "rollover_out", "reimbursement_settled"}
    )
    for table, column, rule in (
        (_ITEMS, "target_type", f"target_type IN {targets!r}"),
        (_ITEMS, "account_role", f"account_role IN {roles!r}"),
        (_LEDGER, "entry_type", f"entry_type IN {(*entries, 'adjustment', 'reversal')!r}"),
        (_LEDGER, "projection_entry_type", f"projection_entry_type IN {entries!r}"),
        (_LEDGER, "positive_entry", f"entry_type NOT IN {positive!r} OR amount_minor > 0"),
    ):
        name = op.f(f"ck_{table}_{column}")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, rule)


def upgrade() -> None:
    _checks(credit_card=True)
    op.create_check_constraint(
        op.f("ck_allocation_plan_items_credit_card_target"),
        _ITEMS,
        "(target_type = 'credit_card_payoff') = (account_role IS NOT DISTINCT FROM 'credit_card_pool')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_allocation_plan_items_credit_card_target"), _ITEMS, type_="check")
    _checks(credit_card=False)
