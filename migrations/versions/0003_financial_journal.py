"""Allocation plans and immutable financial journal."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_financial_journal"
down_revision = "0002_zenmoney"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "allocation_plans",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("year_month", sa.CHAR(length=7), nullable=False),
        sa.Column("trigger_raw_tx_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "trigger_raw_tx_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("total_income_minor", sa.BigInteger(), nullable=False),
        sa.Column("window_end_date", sa.Date(), nullable=False),
        sa.Column(
            "future_gap_reserve_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("status", sa.Text(), server_default="proposed", nullable=False),
        sa.Column(
            "basis",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("transfer_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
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
            "(status IN ('applied', 'modified_and_applied')) = (applied_at IS NOT NULL)",
            name=op.f("ck_allocation_plans_applied_at"),
        ),
        sa.CheckConstraint(
            "status IN ('proposed', 'applied', 'modified_and_applied', 'rejected', 'superseded')",
            name=op.f("ck_allocation_plans_status"),
        ),
        sa.CheckConstraint(
            "future_gap_reserve_minor >= 0", name=op.f("ck_allocation_plans_reserve_nonnegative")
        ),
        sa.CheckConstraint(
            "total_income_minor >= 0", name=op.f("ck_allocation_plans_income_nonnegative")
        ),
        sa.ForeignKeyConstraint(
            ["trigger_raw_tx_id"],
            ["raw_transactions.id"],
            name=op.f("fk_allocation_plans_trigger_raw_tx_id_raw_transactions"),
        ),
        sa.ForeignKeyConstraint(
            ["year_month"],
            ["budget_periods.year_month"],
            name=op.f("fk_allocation_plans_year_month_budget_periods"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_allocation_plans")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_allocation_plans_idempotency_key")),
    )
    op.create_index(
        "ix_allocation_plans_period_status",
        "allocation_plans",
        ["year_month", "status"],
        unique=False,
    )
    op.create_table(
        "allocation_plan_items",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("plan_id", sa.BigInteger(), nullable=False),
        sa.Column("year_month", sa.CHAR(length=7), nullable=False),
        sa.Column("priority_tier", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("envelope_id", sa.BigInteger(), nullable=True),
        sa.Column("one_off_goal_id", sa.BigInteger(), nullable=True),
        sa.Column("account_role", sa.Text(), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(target_type = 'envelope') = (envelope_id IS NOT NULL)",
            name=op.f("ck_allocation_plan_items_envelope_target"),
        ),
        sa.CheckConstraint(
            "(target_type = 'one_off_goal') = (one_off_goal_id IS NOT NULL)",
            name=op.f("ck_allocation_plan_items_goal_target"),
        ),
        sa.CheckConstraint(
            "account_role IN ('gateway', 'daily_card', 'sinking_funds', 'savings')",
            name=op.f("ck_allocation_plan_items_account_role"),
        ),
        sa.CheckConstraint(
            "priority_tier IN ('P0', 'P1', 'P2', 'P3', 'P4', 'P5')",
            name=op.f("ck_allocation_plan_items_priority_tier"),
        ),
        sa.CheckConstraint(
            "target_type IN ('envelope', 'one_off_goal', 'gap_reserve', 'savings')",
            name=op.f("ck_allocation_plan_items_target_type"),
        ),
        sa.CheckConstraint(
            "amount_minor > 0", name=op.f("ck_allocation_plan_items_amount_positive")
        ),
        sa.ForeignKeyConstraint(
            ["envelope_id"],
            ["envelopes.id"],
            name=op.f("fk_allocation_plan_items_envelope_id_envelopes"),
        ),
        sa.ForeignKeyConstraint(
            ["one_off_goal_id"],
            ["one_off_goals.id"],
            name=op.f("fk_allocation_plan_items_one_off_goal_id_one_off_goals"),
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["allocation_plans.id"],
            name=op.f("fk_allocation_plan_items_plan_id_allocation_plans"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["year_month"],
            ["budget_periods.year_month"],
            name=op.f("fk_allocation_plan_items_year_month_budget_periods"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_allocation_plan_items")),
    )
    op.create_index(
        "ix_allocation_plan_items_plan_id", "allocation_plan_items", ["plan_id"], unique=False
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("year_month", sa.CHAR(length=7), nullable=False),
        sa.Column("raw_tx_id", sa.BigInteger(), nullable=True),
        sa.Column("allocation_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("envelope_id", sa.BigInteger(), nullable=True),
        sa.Column("one_off_goal_id", sa.BigInteger(), nullable=True),
        sa.Column("audit_log_id", sa.BigInteger(), nullable=False),
        sa.Column("entry_type", sa.Text(), nullable=False),
        sa.Column("projection_entry_type", sa.Text(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("reverses_entry_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "entry_type <> 'reversal' OR reverses_entry_id IS NOT NULL",
            name=op.f("ck_ledger_entries_reversal_target"),
        ),
        sa.CheckConstraint(
            "entry_type IN ('allocation', 'expense', 'refund', 'rollover_in', 'rollover_out', 'savings_in', 'reimbursement_accrued', 'reimbursement_settled', 'passive_income', 'gap_reserve', 'adjustment', 'reversal')",
            name=op.f("ck_ledger_entries_entry_type"),
        ),
        sa.CheckConstraint(
            "entry_type NOT IN ('allocation', 'expense', 'rollover_in', 'savings_in', 'reimbursement_accrued', 'passive_income', 'gap_reserve') OR amount_minor > 0",
            name=op.f("ck_ledger_entries_positive_entry"),
        ),
        sa.CheckConstraint(
            "entry_type NOT IN ('refund', 'rollover_out', 'reimbursement_settled') OR amount_minor < 0",
            name=op.f("ck_ledger_entries_negative_entry"),
        ),
        sa.CheckConstraint(
            "entry_type NOT IN ('reversal', 'adjustment') OR projection_entry_type IS NOT NULL",
            name=op.f("ck_ledger_entries_correction_projection"),
        ),
        sa.CheckConstraint(
            "projection_entry_type IN ('allocation', 'expense', 'refund', 'rollover_in', 'rollover_out', 'savings_in', 'reimbursement_accrued', 'reimbursement_settled', 'passive_income', 'gap_reserve')",
            name=op.f("ck_ledger_entries_projection_entry_type"),
        ),
        sa.CheckConstraint("amount_minor <> 0", name=op.f("ck_ledger_entries_amount_nonzero")),
        sa.CheckConstraint(
            "envelope_id IS NULL OR one_off_goal_id IS NULL",
            name=op.f("ck_ledger_entries_single_target"),
        ),
        sa.ForeignKeyConstraint(
            ["allocation_plan_id"],
            ["allocation_plans.id"],
            name=op.f("fk_ledger_entries_allocation_plan_id_allocation_plans"),
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_log.id"],
            name=op.f("fk_ledger_entries_audit_log_id_audit_log"),
        ),
        sa.ForeignKeyConstraint(
            ["envelope_id"], ["envelopes.id"], name=op.f("fk_ledger_entries_envelope_id_envelopes")
        ),
        sa.ForeignKeyConstraint(
            ["one_off_goal_id"],
            ["one_off_goals.id"],
            name=op.f("fk_ledger_entries_one_off_goal_id_one_off_goals"),
        ),
        sa.ForeignKeyConstraint(
            ["raw_tx_id"],
            ["raw_transactions.id"],
            name=op.f("fk_ledger_entries_raw_tx_id_raw_transactions"),
        ),
        sa.ForeignKeyConstraint(
            ["reverses_entry_id"],
            ["ledger_entries.id"],
            name=op.f("fk_ledger_entries_reverses_entry_id_ledger_entries"),
        ),
        sa.ForeignKeyConstraint(
            ["year_month"],
            ["budget_periods.year_month"],
            name=op.f("fk_ledger_entries_year_month_budget_periods"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_entries")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_ledger_entries_idempotency_key")),
    )
    op.create_index(
        "ix_ledger_entries_created_at",
        "ledger_entries",
        [sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_ledger_entries_month_envelope",
        "ledger_entries",
        ["year_month", "envelope_id"],
        unique=False,
    )
    op.create_index("ix_ledger_entries_raw_tx_id", "ledger_entries", ["raw_tx_id"], unique=False)
    op.create_index(
        "uq_ledger_entries_single_reversal",
        "ledger_entries",
        ["reverses_entry_id"],
        unique=True,
        postgresql_where=sa.text("entry_type = 'reversal'"),
    )
    op.execute("""
        CREATE FUNCTION reject_ledger_rewrite()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'ledger_entries is append-only' USING ERRCODE = '55000';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER prevent_ledger_row_rewrite
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION reject_ledger_rewrite()
    """)
    op.execute("""
        CREATE TRIGGER prevent_ledger_truncate
        BEFORE TRUNCATE ON ledger_entries
        FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_rewrite()
    """)
    op.execute("""
        CREATE FUNCTION validate_ledger_reversal()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          original ledger_entries%ROWTYPE;
        BEGIN
          SELECT * INTO original FROM ledger_entries WHERE id = NEW.reverses_entry_id;
          IF NOT FOUND OR original.entry_type = 'reversal'
             OR NEW.amount_minor <> -original.amount_minor
             OR NEW.projection_entry_type <> COALESCE(original.projection_entry_type, original.entry_type)
             OR NEW.year_month <> original.year_month
             OR NEW.envelope_id IS DISTINCT FROM original.envelope_id
             OR NEW.one_off_goal_id IS DISTINCT FROM original.one_off_goal_id THEN
            RAISE EXCEPTION 'reversal must offset the original ledger entry'
              USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER check_ledger_reversal
        BEFORE INSERT ON ledger_entries
        FOR EACH ROW WHEN (NEW.entry_type = 'reversal')
        EXECUTE FUNCTION validate_ledger_reversal()
    """)


def downgrade():
    op.drop_table("ledger_entries")
    op.drop_table("allocation_plan_items")
    op.drop_table("allocation_plans")
    op.execute("DROP FUNCTION validate_ledger_reversal()")
    op.execute("DROP FUNCTION reject_ledger_rewrite()")
