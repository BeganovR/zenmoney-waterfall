"""Persist fund ceilings and optional preferred goal dates."""

import sqlalchemy as sa
from alembic import op

revision = "0009_fund_limits"
down_revision = "0008_credit_card_payoff"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("envelopes", sa.Column("fund_limit_minor", sa.BigInteger()))
    op.add_column("one_off_goals", sa.Column("preferred_day", sa.SmallInteger()))
    op.create_check_constraint(
        "fund_limit",
        "envelopes",
        "fund_limit_minor IS NULL OR (layer='sinking_fund' AND fund_limit_minor>0)",
    )
    op.create_check_constraint("preferred_day", "one_off_goals", "preferred_day BETWEEN 1 AND 31")


def downgrade():
    op.drop_column("one_off_goals", "preferred_day")
    op.drop_column("envelopes", "fund_limit_minor")
