from sqlalchemy import String, and_, cast, exists, select

from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    audit_log,
    raw_transactions,
)

RECEIPT_REVISION_ACTION = "applied_receipt_revision_requires_review"
RECEIPT_REVISION_ACK_ACTION = "acknowledge_applied_receipt_revision"


def tracked_account(account_id):
    return exists(
        select(1)
        .select_from(accounts.join(account_role_bindings))
        .where(
            accounts.c.id == account_id,
            accounts.c.is_active.is_(True),
            accounts.c.is_archived.is_(False),
            account_role_bindings.c.role != "ignored",
        )
        .correlate(raw_transactions)
    )


def tracked_operation():
    origin = tracked_account(raw_transactions.c.account_from_id)
    destination = tracked_account(raw_transactions.c.account_to_id)
    return and_(
        raw_transactions.c.is_deleted.is_(False),
        origin != destination,
    )


def pending_review_operation():
    return and_(
        raw_transactions.c.review_status == "pending_review",
        raw_transactions.c.ingested_live.is_(True),
        tracked_operation(),
    )


def receipt_revision():
    return and_(
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.action == RECEIPT_REVISION_ACTION,
    )


def pending_receipt_revision():
    acknowledgement = audit_log.alias("receipt_revision_ack")
    return and_(
        receipt_revision(),
        ~exists(
            select(1)
            .where(
                acknowledgement.c.entity_type == "receipt_revision",
                acknowledgement.c.entity_id == cast(audit_log.c.id, String),
                acknowledgement.c.action == RECEIPT_REVISION_ACK_ACTION,
            )
            .correlate(audit_log)
        ),
    )
