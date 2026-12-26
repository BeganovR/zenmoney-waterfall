from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)

ROLES = ("gateway", "daily_card", "sinking_funds", "savings", "credit_card_pool", "ignored")
ENTRY_TYPES = (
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
    "credit_card_payoff",
)
POSITIVE_ENTRY_TYPES = tuple(
    kind for kind in ENTRY_TYPES if kind not in {"refund", "rollover_out", "reimbursement_settled"}
)


def id_column():
    return Column("id", BigInteger, primary_key=True)


def created_at():
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


def updated_at():
    return Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.clock_timestamp(),
    )


def flag(name, default=False):
    return Column(
        name, Boolean, nullable=False, server_default=text("true" if default else "false")
    )


def money(name, default=None):
    return Column(
        name,
        BigInteger,
        nullable=False,
        server_default=text(str(default)) if default is not None else None,
    )


def json_column(name, default=None):
    return Column(
        name,
        JSONB,
        nullable=False,
        server_default=text(f"'{default}'::jsonb") if default is not None else None,
    )


def choice(column, values):
    return CheckConstraint(f"{column} IN {values!r}", name=column)


def year_month(column):
    return CheckConstraint(f"{column} ~ '^[0-9]{{4}}-(0[1-9]|1[0-2])$'", name=column)


accounts = Table(
    "accounts",
    metadata,
    id_column(),
    Column("zenmoney_account_id", Text, nullable=False, unique=True),
    Column("title", Text, nullable=False),
    Column("institution", Text),
    Column("account_type", Text),
    Column("currency", CHAR(3), nullable=False, server_default="RUB"),
    money("opening_balance_minor", 0),
    money("current_balance_minor", 0),
    flag("is_active", True),
    flag("is_archived"),
    flag("is_in_balance", True),
    created_at(),
    updated_at(),
)

account_role_bindings = Table(
    "account_role_bindings",
    metadata,
    id_column(),
    Column("account_id", BigInteger, ForeignKey("accounts.id"), nullable=False),
    Column("role", Text, nullable=False),
    flag("is_primary"),
    created_at(),
    updated_at(),
    UniqueConstraint("account_id", "role"),
    choice("role", ROLES),
    CheckConstraint("role <> 'ignored' OR NOT is_primary", name="ignored_not_primary"),
)
Index(
    "uq_account_role_bindings_primary_role",
    account_role_bindings.c.role,
    unique=True,
    postgresql_where=account_role_bindings.c.is_primary,
)

envelopes = Table(
    "envelopes",
    metadata,
    id_column(),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("layer", Text, nullable=False),
    Column("account_role", Text, nullable=False),
    money("monthly_plan_minor"),
    Column("fund_limit_minor", BigInteger),
    CheckConstraint(
        "fund_limit_minor IS NULL OR (layer='sinking_fund' AND fund_limit_minor>0)",
        name="fund_limit",
    ),
    Column("due_day", SmallInteger),
    Column("date_flexibility", Text),
    flag("rollover"),
    Column("control_mode", Text, nullable=False),
    Column("weekly_fixed_minor", BigInteger),
    Column("priority", Integer, nullable=False),
    flag("is_active", True),
    created_at(),
    updated_at(),
    choice("layer", ("mandatory", "daily", "sinking_fund")),
    choice("account_role", ("gateway", "daily_card", "sinking_funds")),
    choice(
        "control_mode",
        (
            "by_date",
            "monthly",
            "monthly_soft_weekly",
            "strict_weekly",
            "strict_weekly_fixed",
            "accumulating",
        ),
    ),
    CheckConstraint("monthly_plan_minor >= 0", name="plan_nonnegative"),
    CheckConstraint("due_day BETWEEN 1 AND 31", name="due_day"),
    CheckConstraint("layer <> 'mandatory' OR due_day IS NOT NULL", name="mandatory_due_day"),
    CheckConstraint("weekly_fixed_minor >= 0", name="weekly_fixed_nonnegative"),
    CheckConstraint(
        "control_mode <> 'strict_weekly_fixed' OR weekly_fixed_minor IS NOT NULL",
        name="weekly_fixed_set",
    ),
)

income_sources = Table(
    "income_sources",
    metadata,
    id_column(),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("expected_day", SmallInteger, nullable=False),
    Column("expected_day_end", SmallInteger),
    money("expected_amount_minor"),
    flag("is_reliable", True),
    json_column("match_criteria", "{}"),
    flag("is_active", True),
    created_at(),
    updated_at(),
    CheckConstraint("expected_day BETWEEN 1 AND 31", name="expected_day"),
    CheckConstraint("expected_day_end BETWEEN expected_day AND 31", name="expected_window"),
    CheckConstraint("expected_amount_minor > 0", name="amount_positive"),
)

one_off_goals = Table(
    "one_off_goals",
    metadata,
    id_column(),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("target_month", CHAR(7), nullable=False),
    money("target_amount_minor"),
    Column("funding_mode", Text, nullable=False, server_default="asap"),
    Column("preferred_day", SmallInteger),
    CheckConstraint("preferred_day BETWEEN 1 AND 31", name="preferred_day"),
    Column("stage_day", SmallInteger),
    Column("stage_percent", SmallInteger, server_default=text("50")),
    Column("priority", Integer, nullable=False, server_default=text("20")),
    Column("status", Text, nullable=False, server_default="active"),
    created_at(),
    updated_at(),
    year_month("target_month"),
    choice("funding_mode", ("asap", "split_by_income")),
    choice("status", ("active", "funded", "completed", "cancelled")),
    CheckConstraint("target_amount_minor > 0", name="amount_positive"),
    CheckConstraint("stage_day BETWEEN 1 AND 31", name="stage_day"),
    CheckConstraint("stage_percent BETWEEN 0 AND 100", name="stage_percent"),
    CheckConstraint(
        "funding_mode <> 'split_by_income' OR (stage_day IS NOT NULL AND stage_percent IS NOT NULL)",
        name="split_stage",
    ),
)

budget_periods = Table(
    "budget_periods",
    metadata,
    Column("year_month", CHAR(7), primary_key=True),
    Column("strategy_name", Text, nullable=False, server_default="waterfall"),
    money("pending_reimbursement_minor", 0),
    Column("status", Text, nullable=False, server_default="open"),
    Column("closed_at", DateTime(timezone=True)),
    created_at(),
    updated_at(),
    year_month("year_month"),
    choice("status", ("open", "closed")),
    CheckConstraint("pending_reimbursement_minor >= 0", name="reimbursement_nonnegative"),
    CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name="closed_at"),
)

envelope_period_state = Table(
    "envelope_period_state",
    metadata,
    id_column(),
    Column("year_month", CHAR(7), ForeignKey("budget_periods.year_month"), nullable=False),
    Column("envelope_id", BigInteger, ForeignKey("envelopes.id"), nullable=False),
    money("plan_snapshot_minor"),
    money("rollover_in_minor", 0),
    money("allocated_minor", 0),
    money("spent_minor", 0),
    created_at(),
    updated_at(),
    UniqueConstraint("year_month", "envelope_id"),
    CheckConstraint("plan_snapshot_minor >= 0", name="plan_nonnegative"),
)

audit_log = Table(
    "audit_log",
    metadata,
    id_column(),
    Column("actor", Text, nullable=False),
    Column("entity_type", Text, nullable=False),
    Column("entity_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("idempotency_key", Text, unique=True),
    Column("before_state", JSONB),
    Column("after_state", JSONB),
    Column("reason", Text),
    created_at(),
    choice("actor", ("user", "system_sync", "waterfall_engine", "ai_proposal")),
)
Index(
    "ix_audit_log_entity",
    audit_log.c.entity_type,
    audit_log.c.entity_id,
    audit_log.c.created_at.desc(),
)

sync_state = Table(
    "sync_state",
    metadata,
    Column("id", SmallInteger, primary_key=True, autoincrement=False, server_default=text("1")),
    Column("last_server_timestamp", BigInteger, nullable=False, server_default=text("0")),
    Column("last_sync_at", DateTime(timezone=True)),
    Column("last_sync_status", Text),
    Column("timezone", Text, nullable=False, server_default="Europe/Moscow"),
    Column("pinned_chat_id", BigInteger),
    Column("pinned_message_id", BigInteger),
    created_at(),
    updated_at(),
    CheckConstraint("id = 1", name="singleton"),
    CheckConstraint("last_server_timestamp >= 0", name="timestamp_nonnegative"),
)

raw_transactions = Table(
    "raw_transactions",
    metadata,
    id_column(),
    Column("zenmoney_tx_id", Text, nullable=False, unique=True),
    Column("tx_date", Date, nullable=False),
    Column("tx_timestamp", DateTime(timezone=True)),
    Column("tx_type", Text, nullable=False),
    money("outcome_minor", 0),
    money("income_minor", 0),
    Column("account_from_id", BigInteger, ForeignKey("accounts.id")),
    Column("account_to_id", BigInteger, ForeignKey("accounts.id")),
    Column("income_source_id", BigInteger, ForeignKey("income_sources.id")),
    Column("payee", Text),
    Column("payee_normalized", Text),
    Column("merchant_id", Text),
    Column("comment", Text),
    Column("zenmoney_category", Text),
    flag("is_hold"),
    flag("is_deleted"),
    flag("missing_in_latest_sync"),
    flag("ingested_live"),
    Column("review_status", Text, nullable=False, server_default="pending_review"),
    json_column("raw_json"),
    created_at(),
    updated_at(),
    choice("tx_type", ("expense", "income", "transfer")),
    choice("review_status", ("pending_review", "confirmed", "auto_processed", "ignored", "split")),
    CheckConstraint("outcome_minor >= 0 AND income_minor >= 0", name="amount_nonnegative"),
    CheckConstraint(
        """
        (tx_type = 'expense' AND account_from_id IS NOT NULL AND account_to_id IS NULL AND income_minor = 0)
        OR (tx_type = 'income' AND account_to_id IS NOT NULL AND account_from_id IS NULL AND outcome_minor = 0)
        OR (tx_type = 'transfer' AND account_from_id IS NOT NULL AND account_to_id IS NOT NULL)
    """,
        name="account_sides",
    ),
)
Index(
    "ix_raw_transactions_review",
    raw_transactions.c.review_status,
    raw_transactions.c.tx_date.desc(),
)
Index("ix_raw_transactions_normalized_payee", raw_transactions.c.payee_normalized)
Index(
    "ix_raw_transactions_sequence",
    raw_transactions.c.tx_date.desc(),
    raw_transactions.c.created_at,
    raw_transactions.c.zenmoney_tx_id,
)

raw_transaction_revisions = Table(
    "raw_transaction_revisions",
    metadata,
    id_column(),
    Column("raw_tx_id", BigInteger, ForeignKey("raw_transactions.id"), nullable=False),
    Column("revision_no", Integer, nullable=False),
    json_column("changed_fields"),
    json_column("raw_json"),
    created_at(),
    UniqueConstraint("raw_tx_id", "revision_no"),
    CheckConstraint("revision_no > 0", name="revision_positive"),
)

allocation_plans = Table(
    "allocation_plans",
    metadata,
    id_column(),
    Column("year_month", CHAR(7), ForeignKey("budget_periods.year_month"), nullable=False),
    Column("trigger_raw_tx_id", BigInteger, ForeignKey("raw_transactions.id")),
    json_column("trigger_raw_tx_ids", "[]"),
    Column("idempotency_key", Text, unique=True),
    money("total_income_minor"),
    Column("window_end_date", Date, nullable=False),
    money("future_gap_reserve_minor", 0),
    Column("status", Text, nullable=False, server_default="proposed"),
    json_column("basis", "{}"),
    json_column("transfer_summary"),
    Column("applied_at", DateTime(timezone=True)),
    created_at(),
    updated_at(),
    choice("status", ("proposed", "applied", "modified_and_applied", "rejected", "superseded")),
    CheckConstraint("total_income_minor >= 0", name="income_nonnegative"),
    CheckConstraint("future_gap_reserve_minor >= 0", name="reserve_nonnegative"),
    CheckConstraint(
        "(status IN ('applied', 'modified_and_applied')) = (applied_at IS NOT NULL)",
        name="applied_at",
    ),
)
Index("ix_allocation_plans_period_status", allocation_plans.c.year_month, allocation_plans.c.status)

allocation_plan_items = Table(
    "allocation_plan_items",
    metadata,
    id_column(),
    Column(
        "plan_id", BigInteger, ForeignKey("allocation_plans.id", ondelete="CASCADE"), nullable=False
    ),
    Column("year_month", CHAR(7), ForeignKey("budget_periods.year_month"), nullable=False),
    Column("priority_tier", Text, nullable=False),
    Column("target_type", Text, nullable=False),
    Column("envelope_id", BigInteger, ForeignKey("envelopes.id")),
    Column("one_off_goal_id", BigInteger, ForeignKey("one_off_goals.id")),
    Column("account_role", Text),
    money("amount_minor"),
    Column("reason", Text, nullable=False),
    created_at(),
    choice("priority_tier", ("P0", "P1", "P2", "P3", "P4", "P5")),
    choice(
        "target_type", ("envelope", "one_off_goal", "gap_reserve", "savings", "credit_card_payoff")
    ),
    choice(
        "account_role", ("gateway", "daily_card", "sinking_funds", "savings", "credit_card_pool")
    ),
    CheckConstraint("amount_minor > 0", name="amount_positive"),
    CheckConstraint(
        "(target_type = 'envelope') = (envelope_id IS NOT NULL)", name="envelope_target"
    ),
    CheckConstraint(
        "(target_type = 'one_off_goal') = (one_off_goal_id IS NOT NULL)", name="goal_target"
    ),
    CheckConstraint(
        "(target_type = 'credit_card_payoff') = (account_role IS NOT DISTINCT FROM 'credit_card_pool')",
        name="credit_card_target",
    ),
)
Index("ix_allocation_plan_items_plan_id", allocation_plan_items.c.plan_id)

ledger_entries = Table(
    "ledger_entries",
    metadata,
    id_column(),
    Column("idempotency_key", Text, nullable=False, unique=True),
    Column("year_month", CHAR(7), ForeignKey("budget_periods.year_month"), nullable=False),
    Column("raw_tx_id", BigInteger, ForeignKey("raw_transactions.id")),
    Column("allocation_plan_id", BigInteger, ForeignKey("allocation_plans.id")),
    Column("envelope_id", BigInteger, ForeignKey("envelopes.id")),
    Column("one_off_goal_id", BigInteger, ForeignKey("one_off_goals.id")),
    Column("audit_log_id", BigInteger, ForeignKey("audit_log.id"), nullable=False),
    Column("entry_type", Text, nullable=False),
    Column("projection_entry_type", Text),
    Column("effective_date", Date),
    money("amount_minor"),
    Column("note", Text),
    Column("reverses_entry_id", BigInteger, ForeignKey("ledger_entries.id")),
    created_at(),
    choice("entry_type", (*ENTRY_TYPES, "adjustment", "reversal")),
    choice("projection_entry_type", ENTRY_TYPES),
    CheckConstraint("amount_minor <> 0", name="amount_nonzero"),
    CheckConstraint(
        f"entry_type NOT IN {POSITIVE_ENTRY_TYPES!r} OR amount_minor > 0", name="positive_entry"
    ),
    CheckConstraint(
        "entry_type NOT IN ('refund', 'rollover_out', 'reimbursement_settled') OR amount_minor < 0",
        name="negative_entry",
    ),
    CheckConstraint(
        "entry_type <> 'reversal' OR reverses_entry_id IS NOT NULL", name="reversal_target"
    ),
    CheckConstraint(
        "entry_type NOT IN ('reversal', 'adjustment') OR projection_entry_type IS NOT NULL",
        name="correction_projection",
    ),
    CheckConstraint("envelope_id IS NULL OR one_off_goal_id IS NULL", name="single_target"),
)
Index("ix_ledger_entries_month_envelope", ledger_entries.c.year_month, ledger_entries.c.envelope_id)
Index("ix_ledger_entries_raw_tx_id", ledger_entries.c.raw_tx_id)
Index("ix_ledger_entries_created_at", ledger_entries.c.created_at.desc())
Index(
    "uq_ledger_entries_single_reversal",
    ledger_entries.c.reverses_entry_id,
    unique=True,
    postgresql_where=ledger_entries.c.entry_type == "reversal",
)

timeline_overrides = Table(
    "timeline_overrides",
    metadata,
    Column("event_key", Text, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("scheduled_date", Date, nullable=False),
    flag("is_paid"),
    Column("title", Text),
    Column("amount_minor", BigInteger),
    created_at(),
    updated_at(),
    choice("kind", ("income", "bill", "expense")),
    CheckConstraint("split_part(event_key, ':', 1) = kind", name="key_kind"),
    CheckConstraint(
        "(kind = 'expense' AND title IS NOT NULL AND amount_minor > 0 AND amount_minor IS NOT NULL) "
        "OR (kind <> 'expense' AND title IS NULL AND amount_minor IS NULL)",
        name="expense_details",
    ),
)
Index("ix_timeline_overrides_scheduled_date", timeline_overrides.c.scheduled_date)

merchant_rules = Table(
    "merchant_rules",
    metadata,
    id_column(),
    Column("pattern", Text, nullable=False),
    Column("match_type", Text, nullable=False),
    Column("min_amount_minor", BigInteger),
    Column("max_amount_minor", BigInteger),
    Column("day_start", SmallInteger),
    Column("day_end", SmallInteger),
    Column("target_envelope_id", BigInteger, ForeignKey("envelopes.id")),
    Column("action", Text, nullable=False),
    flag("auto_approve"),
    flag("never_auto_approve"),
    Column("confirmed_count", Integer, nullable=False, server_default=text("0")),
    Column("override_count", Integer, nullable=False, server_default=text("0")),
    Column("priority", Integer, nullable=False, server_default=text("100")),
    flag("is_active", True),
    created_at(),
    updated_at(),
    choice("match_type", ("exact", "contains", "regex")),
    choice("action", ("classify", "ignore", "internal_transfer", "passive_income")),
    CheckConstraint("NOT (auto_approve AND never_auto_approve)", name="auto_approval"),
    CheckConstraint(
        "action <> 'classify' OR target_envelope_id IS NOT NULL", name="classify_target"
    ),
    CheckConstraint("min_amount_minor >= 0 AND max_amount_minor >= 0", name="amount_nonnegative"),
    CheckConstraint("max_amount_minor >= min_amount_minor", name="amount_range"),
    CheckConstraint("day_start BETWEEN 1 AND 31 AND day_end BETWEEN 1 AND 31", name="day_range"),
    CheckConstraint("day_start <= day_end", name="day_order"),
    CheckConstraint("confirmed_count >= 0 AND override_count >= 0", name="counts_nonnegative"),
)
Index(
    "ix_merchant_rules_priority",
    merchant_rules.c.is_active,
    merchant_rules.c.priority,
    merchant_rules.c.id,
)

system_tx_rules = Table(
    "system_tx_rules",
    metadata,
    id_column(),
    Column("rule_type", Text, nullable=False),
    Column("account_id", BigInteger, ForeignKey("accounts.id")),
    json_column("criteria", "{}"),
    Column("action", Text, nullable=False),
    flag("is_active", True),
    Column("priority", Integer, nullable=False, server_default=text("100")),
    created_at(),
    updated_at(),
    CheckConstraint("jsonb_typeof(criteria) = 'object'", name="criteria_object"),
)
Index(
    "ix_system_tx_rules_priority",
    system_tx_rules.c.is_active,
    system_tx_rules.c.priority,
    system_tx_rules.c.id,
)

classification_events = Table(
    "classification_events",
    metadata,
    id_column(),
    Column("raw_tx_id", BigInteger, ForeignKey("raw_transactions.id"), nullable=False),
    Column("predicted_envelope_id", BigInteger, ForeignKey("envelopes.id")),
    Column("prediction_source", Text, nullable=False),
    Column("confidence", Numeric(4, 3)),
    Column("chosen_envelope_id", BigInteger, ForeignKey("envelopes.id")),
    Column("chosen_action", Text, nullable=False),
    flag("was_override"),
    Column("user_note", Text),
    created_at(),
    CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence_range"),
)
Index(
    "ix_classification_events_raw_tx_id",
    classification_events.c.raw_tx_id,
    classification_events.c.id,
)

telegram_chats = Table(
    "telegram_chats",
    metadata,
    Column("chat_id", BigInteger, primary_key=True, autoincrement=False),
    Column("user_id", BigInteger, nullable=False),
    Column("display_name", Text),
    Column("pinned_message_id", BigInteger),
    created_at(),
    updated_at(),
)

telegram_messages = Table(
    "telegram_messages",
    metadata,
    id_column(),
    Column("direction", Text, nullable=False),
    Column("chat_id", BigInteger, nullable=False),
    Column("telegram_message_id", BigInteger),
    Column("reply_to_message_id", BigInteger),
    Column("message_type", Text, nullable=False),
    Column("text_content", Text),
    Column("voice_transcript", Text),
    Column("related_raw_tx_id", BigInteger, ForeignKey("raw_transactions.id")),
    Column("related_plan_id", BigInteger, ForeignKey("allocation_plans.id")),
    json_column("raw_payload"),
    created_at(),
    choice("direction", ("inbound", "outbound", "edited")),
    choice(
        "message_type", ("text", "voice", "dashboard", "review_card", "waterfall_plan", "ai_reply")
    ),
)
Index(
    "ix_telegram_messages_chat_message",
    telegram_messages.c.chat_id,
    telegram_messages.c.telegram_message_id,
)

telegram_callbacks = Table(
    "telegram_callbacks",
    metadata,
    id_column(),
    Column("callback_query_id", Text, nullable=False, unique=True),
    Column("chat_id", BigInteger, nullable=False),
    Column("message_id", BigInteger),
    Column("callback_data", Text, nullable=False),
    Column("handled_result", Text),
    Column("related_raw_tx_id", BigInteger, ForeignKey("raw_transactions.id")),
    Column("related_plan_id", BigInteger, ForeignKey("allocation_plans.id")),
    json_column("raw_payload"),
    created_at(),
    updated_at(),
)

ai_interactions = Table(
    "ai_interactions",
    metadata,
    id_column(),
    Column("session_id", Uuid, nullable=False),
    Column("telegram_message_id", BigInteger, ForeignKey("telegram_messages.id")),
    Column("model_name", Text, nullable=False),
    Column("system_prompt", Text, nullable=False),
    Column("user_prompt", Text, nullable=False),
    json_column("tool_calls", "[]"),
    json_column("tool_results", "[]"),
    Column("assistant_reply", Text, nullable=False),
    Column("tokens_in", Integer),
    Column("tokens_out", Integer),
    Column("latency_ms", Integer),
    created_at(),
    CheckConstraint(
        "tokens_in >= 0 AND tokens_out >= 0 AND latency_ms >= 0", name="usage_nonnegative"
    ),
)
Index(
    "ix_ai_interactions_session_created", ai_interactions.c.session_id, ai_interactions.c.created_at
)
