"""Zenmoney synchronization and transaction revisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_zenmoney"
down_revision = "0001_configuration"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sync_state",
        sa.Column(
            "id",
            sa.SmallInteger(),
            server_default=sa.text("1"),
            autoincrement=False,
            nullable=False,
        ),
        sa.Column(
            "last_server_timestamp", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_status", sa.Text(), nullable=True),
        sa.Column("timezone", sa.Text(), server_default="Europe/Moscow", nullable=False),
        sa.Column("pinned_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("pinned_message_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_sync_state_singleton")),
        sa.CheckConstraint(
            "last_server_timestamp >= 0", name=op.f("ck_sync_state_timestamp_nonnegative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sync_state")),
    )
    op.create_table(
        "raw_transactions",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("zenmoney_tx_id", sa.Text(), nullable=False),
        sa.Column("tx_date", sa.Date(), nullable=False),
        sa.Column("tx_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tx_type", sa.Text(), nullable=False),
        sa.Column("outcome_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("income_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("account_from_id", sa.BigInteger(), nullable=True),
        sa.Column("account_to_id", sa.BigInteger(), nullable=True),
        sa.Column("income_source_id", sa.BigInteger(), nullable=True),
        sa.Column("payee", sa.Text(), nullable=True),
        sa.Column("payee_normalized", sa.Text(), nullable=True),
        sa.Column("merchant_id", sa.Text(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("zenmoney_category", sa.Text(), nullable=True),
        sa.Column("is_hold", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "missing_in_latest_sync", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("review_status", sa.Text(), server_default="pending_review", nullable=False),
        sa.Column("raw_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "\n        (tx_type = 'expense' AND account_from_id IS NOT NULL AND account_to_id IS NULL AND income_minor = 0)\n        OR (tx_type = 'income' AND account_to_id IS NOT NULL AND account_from_id IS NULL AND outcome_minor = 0)\n        OR (tx_type = 'transfer' AND account_from_id IS NOT NULL AND account_to_id IS NOT NULL)\n    ",
            name=op.f("ck_raw_transactions_account_sides"),
        ),
        sa.CheckConstraint(
            "review_status IN ('pending_review', 'confirmed', 'auto_processed', 'ignored', 'split')",
            name=op.f("ck_raw_transactions_review_status"),
        ),
        sa.CheckConstraint(
            "tx_type IN ('expense', 'income', 'transfer')", name=op.f("ck_raw_transactions_tx_type")
        ),
        sa.CheckConstraint(
            "outcome_minor >= 0 AND income_minor >= 0",
            name=op.f("ck_raw_transactions_amount_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["account_from_id"],
            ["accounts.id"],
            name=op.f("fk_raw_transactions_account_from_id_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["account_to_id"],
            ["accounts.id"],
            name=op.f("fk_raw_transactions_account_to_id_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["income_source_id"],
            ["income_sources.id"],
            name=op.f("fk_raw_transactions_income_source_id_income_sources"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_raw_transactions")),
        sa.UniqueConstraint("zenmoney_tx_id", name=op.f("uq_raw_transactions_zenmoney_tx_id")),
    )
    op.create_index(
        "ix_raw_transactions_normalized_payee",
        "raw_transactions",
        ["payee_normalized"],
        unique=False,
    )
    op.create_index(
        "ix_raw_transactions_review",
        "raw_transactions",
        ["review_status", sa.literal_column("tx_date DESC")],
        unique=False,
    )
    op.create_index(
        "ix_raw_transactions_sequence",
        "raw_transactions",
        [sa.literal_column("tx_date DESC"), "created_at", "zenmoney_tx_id"],
        unique=False,
    )
    op.create_table(
        "raw_transaction_revisions",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("raw_tx_id", sa.BigInteger(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("changed_fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("raw_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "revision_no > 0", name=op.f("ck_raw_transaction_revisions_revision_positive")
        ),
        sa.ForeignKeyConstraint(
            ["raw_tx_id"],
            ["raw_transactions.id"],
            name=op.f("fk_raw_transaction_revisions_raw_tx_id_raw_transactions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_raw_transaction_revisions")),
        sa.UniqueConstraint(
            "raw_tx_id", "revision_no", name=op.f("uq_raw_transaction_revisions_raw_tx_id")
        ),
    )


def downgrade():
    op.drop_table("raw_transaction_revisions")
    op.drop_table("raw_transactions")
    op.drop_table("sync_state")
