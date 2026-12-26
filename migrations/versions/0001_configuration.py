"""Financial configuration and account roles."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_configuration"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "accounts",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("zenmoney_account_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("institution", sa.Text(), nullable=True),
        sa.Column("account_type", sa.Text(), nullable=True),
        sa.Column("currency", sa.CHAR(length=3), server_default="RUB", nullable=False),
        sa.Column(
            "opening_balance_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "current_balance_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_in_balance", sa.Boolean(), server_default=sa.text("true"), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_accounts")),
        sa.UniqueConstraint("zenmoney_account_id", name=op.f("uq_accounts_zenmoney_account_id")),
    )
    op.create_table(
        "account_role_bindings",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.text("false"), nullable=False),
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
            "role <> 'ignored' OR NOT is_primary",
            name=op.f("ck_account_role_bindings_ignored_not_primary"),
        ),
        sa.CheckConstraint(
            "role IN ('gateway', 'daily_card', 'sinking_funds', 'savings', 'credit_card_pool', 'ignored')",
            name=op.f("ck_account_role_bindings_role"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_account_role_bindings_account_id_accounts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_role_bindings")),
        sa.UniqueConstraint("account_id", "role", name=op.f("uq_account_role_bindings_account_id")),
    )
    op.create_index(
        "uq_account_role_bindings_primary_role",
        "account_role_bindings",
        ["role"],
        unique=True,
        postgresql_where="is_primary",
    )
    op.create_table(
        "envelopes",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("layer", sa.Text(), nullable=False),
        sa.Column("account_role", sa.Text(), nullable=False),
        sa.Column("monthly_plan_minor", sa.BigInteger(), nullable=False),
        sa.Column("due_day", sa.SmallInteger(), nullable=True),
        sa.Column("date_flexibility", sa.Text(), nullable=True),
        sa.Column("rollover", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("control_mode", sa.Text(), nullable=False),
        sa.Column("weekly_fixed_minor", sa.BigInteger(), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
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
            "account_role IN ('gateway', 'daily_card', 'sinking_funds')",
            name=op.f("ck_envelopes_account_role"),
        ),
        sa.CheckConstraint(
            "control_mode <> 'strict_weekly_fixed' OR weekly_fixed_minor IS NOT NULL",
            name=op.f("ck_envelopes_weekly_fixed_set"),
        ),
        sa.CheckConstraint(
            "control_mode IN ('by_date', 'monthly', 'monthly_soft_weekly', 'strict_weekly', 'strict_weekly_fixed', 'accumulating')",
            name=op.f("ck_envelopes_control_mode"),
        ),
        sa.CheckConstraint(
            "layer <> 'mandatory' OR due_day IS NOT NULL",
            name=op.f("ck_envelopes_mandatory_due_day"),
        ),
        sa.CheckConstraint(
            "layer IN ('mandatory', 'daily', 'sinking_fund')", name=op.f("ck_envelopes_layer")
        ),
        sa.CheckConstraint("due_day BETWEEN 1 AND 31", name=op.f("ck_envelopes_due_day")),
        sa.CheckConstraint("monthly_plan_minor >= 0", name=op.f("ck_envelopes_plan_nonnegative")),
        sa.CheckConstraint(
            "weekly_fixed_minor >= 0", name=op.f("ck_envelopes_weekly_fixed_nonnegative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_envelopes")),
        sa.UniqueConstraint("slug", name=op.f("uq_envelopes_slug")),
    )
    op.create_table(
        "income_sources",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("expected_day", sa.SmallInteger(), nullable=False),
        sa.Column("expected_day_end", sa.SmallInteger(), nullable=True),
        sa.Column("expected_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("is_reliable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "match_criteria",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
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
            "expected_amount_minor > 0", name=op.f("ck_income_sources_amount_positive")
        ),
        sa.CheckConstraint(
            "expected_day BETWEEN 1 AND 31", name=op.f("ck_income_sources_expected_day")
        ),
        sa.CheckConstraint(
            "expected_day_end BETWEEN expected_day AND 31",
            name=op.f("ck_income_sources_expected_window"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_income_sources")),
        sa.UniqueConstraint("slug", name=op.f("uq_income_sources_slug")),
    )
    op.create_table(
        "one_off_goals",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("target_month", sa.CHAR(length=7), nullable=False),
        sa.Column("target_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("funding_mode", sa.Text(), server_default="asap", nullable=False),
        sa.Column("stage_day", sa.SmallInteger(), nullable=True),
        sa.Column("stage_percent", sa.SmallInteger(), server_default=sa.text("50"), nullable=True),
        sa.Column("priority", sa.Integer(), server_default=sa.text("20"), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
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
            "funding_mode <> 'split_by_income' OR (stage_day IS NOT NULL AND stage_percent IS NOT NULL)",
            name=op.f("ck_one_off_goals_split_stage"),
        ),
        sa.CheckConstraint(
            "funding_mode IN ('asap', 'split_by_income')",
            name=op.f("ck_one_off_goals_funding_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'funded', 'completed', 'cancelled')",
            name=op.f("ck_one_off_goals_status"),
        ),
        sa.CheckConstraint(
            "target_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name=op.f("ck_one_off_goals_target_month"),
        ),
        sa.CheckConstraint("stage_day BETWEEN 1 AND 31", name=op.f("ck_one_off_goals_stage_day")),
        sa.CheckConstraint(
            "stage_percent BETWEEN 0 AND 100", name=op.f("ck_one_off_goals_stage_percent")
        ),
        sa.CheckConstraint(
            "target_amount_minor > 0", name=op.f("ck_one_off_goals_amount_positive")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_one_off_goals")),
        sa.UniqueConstraint("slug", name=op.f("uq_one_off_goals_slug")),
    )
    op.create_table(
        "budget_periods",
        sa.Column("year_month", sa.CHAR(length=7), nullable=False),
        sa.Column("strategy_name", sa.Text(), server_default="waterfall", nullable=False),
        sa.Column(
            "pending_reimbursement_minor",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), server_default="open", nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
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
            "(status = 'closed') = (closed_at IS NOT NULL)",
            name=op.f("ck_budget_periods_closed_at"),
        ),
        sa.CheckConstraint("status IN ('open', 'closed')", name=op.f("ck_budget_periods_status")),
        sa.CheckConstraint(
            "year_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name=op.f("ck_budget_periods_year_month")
        ),
        sa.CheckConstraint(
            "pending_reimbursement_minor >= 0",
            name=op.f("ck_budget_periods_reimbursement_nonnegative"),
        ),
        sa.PrimaryKeyConstraint("year_month", name=op.f("pk_budget_periods")),
    )
    op.create_table(
        "envelope_period_state",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("year_month", sa.CHAR(length=7), nullable=False),
        sa.Column("envelope_id", sa.BigInteger(), nullable=False),
        sa.Column("plan_snapshot_minor", sa.BigInteger(), nullable=False),
        sa.Column(
            "rollover_in_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("allocated_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("spent_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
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
            "plan_snapshot_minor >= 0", name=op.f("ck_envelope_period_state_plan_nonnegative")
        ),
        sa.ForeignKeyConstraint(
            ["envelope_id"],
            ["envelopes.id"],
            name=op.f("fk_envelope_period_state_envelope_id_envelopes"),
        ),
        sa.ForeignKeyConstraint(
            ["year_month"],
            ["budget_periods.year_month"],
            name=op.f("fk_envelope_period_state_year_month_budget_periods"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_envelope_period_state")),
        sa.UniqueConstraint(
            "year_month", "envelope_id", name=op.f("uq_envelope_period_state_year_month")
        ),
    )
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("before_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor IN ('user', 'system_sync', 'waterfall_engine', 'ai_proposal')",
            name=op.f("ck_audit_log_actor"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_audit_log_idempotency_key")),
    )
    op.create_index(
        "ix_audit_log_entity",
        "audit_log",
        ["entity_type", "entity_id", sa.literal_column("created_at DESC")],
        unique=False,
    )


def downgrade():
    op.drop_table("audit_log")
    op.drop_table("envelope_period_state")
    op.drop_table("budget_periods")
    op.drop_table("one_off_goals")
    op.drop_table("income_sources")
    op.drop_table("envelopes")
    op.drop_table("account_role_bindings")
    op.drop_table("accounts")
