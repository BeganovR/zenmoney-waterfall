"""Track live ingestion and link Telegram callbacks."""

import sqlalchemy as sa
from alembic import op

revision = "0005_live_metadata"
down_revision = "0004_classification_and_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "raw_transactions",
        sa.Column("ingested_live", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("telegram_callbacks", sa.Column("related_raw_tx_id", sa.BigInteger()))
    op.add_column("telegram_callbacks", sa.Column("related_plan_id", sa.BigInteger()))
    op.create_foreign_key(
        op.f("fk_telegram_callbacks_related_raw_tx_id_raw_transactions"),
        "telegram_callbacks",
        "raw_transactions",
        ["related_raw_tx_id"],
        ["id"],
    )
    op.create_foreign_key(
        op.f("fk_telegram_callbacks_related_plan_id_allocation_plans"),
        "telegram_callbacks",
        "allocation_plans",
        ["related_plan_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_column("telegram_callbacks", "related_plan_id")
    op.drop_column("telegram_callbacks", "related_raw_tx_id")
    op.drop_column("raw_transactions", "ingested_live")
