"""Keep private Telegram pins separately for each authorized participant."""

import sqlalchemy as sa
from alembic import op

revision = "0007_telegram_chats"
down_revision = "0006_timeline_overrides"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_chats",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("display_name", sa.Text()),
        sa.Column("pinned_message_id", sa.BigInteger()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.execute(
        """
        INSERT INTO telegram_chats (chat_id, user_id, pinned_message_id)
        SELECT pinned_chat_id, pinned_chat_id, pinned_message_id
        FROM sync_state
        WHERE pinned_chat_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_table("telegram_chats")
