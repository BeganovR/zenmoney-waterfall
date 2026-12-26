"""Classification and interaction history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_classification_and_history"
down_revision = "0003_financial_journal"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "merchant_rules",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("pattern", sa.Text(), nullable=False),
        sa.Column("match_type", sa.Text(), nullable=False),
        sa.Column("min_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("max_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("day_start", sa.SmallInteger(), nullable=True),
        sa.Column("day_end", sa.SmallInteger(), nullable=True),
        sa.Column("target_envelope_id", sa.BigInteger(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("auto_approve", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "never_auto_approve", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("confirmed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("override_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("priority", sa.Integer(), server_default=sa.text("100"), nullable=False),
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
            "action <> 'classify' OR target_envelope_id IS NOT NULL",
            name=op.f("ck_merchant_rules_classify_target"),
        ),
        sa.CheckConstraint(
            "action IN ('classify', 'ignore', 'internal_transfer', 'passive_income')",
            name=op.f("ck_merchant_rules_action"),
        ),
        sa.CheckConstraint(
            "match_type IN ('exact', 'contains', 'regex')",
            name=op.f("ck_merchant_rules_match_type"),
        ),
        sa.CheckConstraint(
            "NOT (auto_approve AND never_auto_approve)",
            name=op.f("ck_merchant_rules_auto_approval"),
        ),
        sa.CheckConstraint(
            "confirmed_count >= 0 AND override_count >= 0",
            name=op.f("ck_merchant_rules_counts_nonnegative"),
        ),
        sa.CheckConstraint("day_start <= day_end", name=op.f("ck_merchant_rules_day_order")),
        sa.CheckConstraint(
            "day_start BETWEEN 1 AND 31 AND day_end BETWEEN 1 AND 31",
            name=op.f("ck_merchant_rules_day_range"),
        ),
        sa.CheckConstraint(
            "max_amount_minor >= min_amount_minor", name=op.f("ck_merchant_rules_amount_range")
        ),
        sa.CheckConstraint(
            "min_amount_minor >= 0 AND max_amount_minor >= 0",
            name=op.f("ck_merchant_rules_amount_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["target_envelope_id"],
            ["envelopes.id"],
            name=op.f("fk_merchant_rules_target_envelope_id_envelopes"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_merchant_rules")),
    )
    op.create_index(
        "ix_merchant_rules_priority",
        "merchant_rules",
        ["is_active", "priority", "id"],
        unique=False,
    )
    op.create_table(
        "system_tx_rules",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("rule_type", sa.Text(), nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "criteria",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("priority", sa.Integer(), server_default=sa.text("100"), nullable=False),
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
            "jsonb_typeof(criteria) = 'object'", name=op.f("ck_system_tx_rules_criteria_object")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], name=op.f("fk_system_tx_rules_account_id_accounts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_system_tx_rules")),
    )
    op.create_index(
        "ix_system_tx_rules_priority",
        "system_tx_rules",
        ["is_active", "priority", "id"],
        unique=False,
    )
    op.create_table(
        "classification_events",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("raw_tx_id", sa.BigInteger(), nullable=False),
        sa.Column("predicted_envelope_id", sa.BigInteger(), nullable=True),
        sa.Column("prediction_source", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("chosen_envelope_id", sa.BigInteger(), nullable=True),
        sa.Column("chosen_action", sa.Text(), nullable=False),
        sa.Column("was_override", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("user_note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 1", name=op.f("ck_classification_events_confidence_range")
        ),
        sa.ForeignKeyConstraint(
            ["chosen_envelope_id"],
            ["envelopes.id"],
            name=op.f("fk_classification_events_chosen_envelope_id_envelopes"),
        ),
        sa.ForeignKeyConstraint(
            ["predicted_envelope_id"],
            ["envelopes.id"],
            name=op.f("fk_classification_events_predicted_envelope_id_envelopes"),
        ),
        sa.ForeignKeyConstraint(
            ["raw_tx_id"],
            ["raw_transactions.id"],
            name=op.f("fk_classification_events_raw_tx_id_raw_transactions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_classification_events")),
    )
    op.create_index(
        "ix_classification_events_raw_tx_id",
        "classification_events",
        ["raw_tx_id", "id"],
        unique=False,
    )
    op.create_table(
        "telegram_messages",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True),
        sa.Column("message_type", sa.Text(), nullable=False),
        sa.Column("text_content", sa.Text(), nullable=True),
        sa.Column("voice_transcript", sa.Text(), nullable=True),
        sa.Column("related_raw_tx_id", sa.BigInteger(), nullable=True),
        sa.Column("related_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "direction IN ('inbound', 'outbound', 'edited')",
            name=op.f("ck_telegram_messages_direction"),
        ),
        sa.CheckConstraint(
            "message_type IN ('text', 'voice', 'dashboard', 'review_card', 'waterfall_plan', 'ai_reply')",
            name=op.f("ck_telegram_messages_message_type"),
        ),
        sa.ForeignKeyConstraint(
            ["related_plan_id"],
            ["allocation_plans.id"],
            name=op.f("fk_telegram_messages_related_plan_id_allocation_plans"),
        ),
        sa.ForeignKeyConstraint(
            ["related_raw_tx_id"],
            ["raw_transactions.id"],
            name=op.f("fk_telegram_messages_related_raw_tx_id_raw_transactions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telegram_messages")),
    )
    op.create_index(
        "ix_telegram_messages_chat_message",
        "telegram_messages",
        ["chat_id", "telegram_message_id"],
        unique=False,
    )
    op.create_table(
        "telegram_callbacks",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("callback_query_id", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("callback_data", sa.Text(), nullable=False),
        sa.Column("handled_result", sa.Text(), nullable=True),
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telegram_callbacks")),
        sa.UniqueConstraint(
            "callback_query_id", name=op.f("uq_telegram_callbacks_callback_query_id")
        ),
    )
    op.create_table(
        "ai_interactions",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("user_prompt", sa.Text(), nullable=False),
        sa.Column(
            "tool_calls",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "tool_results",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("assistant_reply", sa.Text(), nullable=False),
        sa.Column("tokens_in", sa.Integer(), nullable=True),
        sa.Column("tokens_out", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "tokens_in >= 0 AND tokens_out >= 0 AND latency_ms >= 0",
            name=op.f("ck_ai_interactions_usage_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["telegram_message_id"],
            ["telegram_messages.id"],
            name=op.f("fk_ai_interactions_telegram_message_id_telegram_messages"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_interactions")),
    )
    op.create_index(
        "ix_ai_interactions_session_created",
        "ai_interactions",
        ["session_id", "created_at"],
        unique=False,
    )


def downgrade():
    op.drop_table("ai_interactions")
    op.drop_table("telegram_callbacks")
    op.drop_table("telegram_messages")
    op.drop_table("classification_events")
    op.drop_table("system_tx_rules")
    op.drop_table("merchant_rules")
