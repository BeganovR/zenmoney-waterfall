"""Persist manual calendar changes independently of bank transactions."""

import sqlalchemy as sa
from alembic import op

revision = "0006_timeline_overrides"
down_revision = "0005_live_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "timeline_overrides",
        sa.Column("event_key", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("scheduled_date", sa.Date(), nullable=False),
        sa.Column("is_paid", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("title", sa.Text()),
        sa.Column("amount_minor", sa.BigInteger()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("kind IN ('income', 'bill', 'expense')", name="kind"),
        sa.CheckConstraint("split_part(event_key, ':', 1) = kind", name="key_kind"),
        sa.CheckConstraint(
            "(kind = 'expense' AND title IS NOT NULL AND amount_minor > 0 AND amount_minor IS NOT NULL) "
            "OR (kind <> 'expense' AND title IS NULL AND amount_minor IS NULL)",
            name="expense_details",
        ),
    )
    op.create_index(
        "ix_timeline_overrides_scheduled_date", "timeline_overrides", ["scheduled_date"]
    )


def downgrade() -> None:
    op.drop_table("timeline_overrides")
