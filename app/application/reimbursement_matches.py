from datetime import timedelta

from app.infrastructure.db.models import audit_log

MATCH_WINDOW = timedelta(days=21)


async def recorded_reimbursements(repo) -> tuple[set[int], set[int]]:
    # A zero-amount confirmation still identifies the bank transfer advertised in a plan.
    matches = await repo.rows(
        audit_log,
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.action.in_(("confirm_reimbursement", "record_cross_account_advance")),
    )
    return (
        {int(event["entity_id"]) for event in matches},
        {
            event["after_state"]["plan_id"]
            for event in matches
            if event["after_state"].get("plan_id") is not None
        },
    )


async def observed_transfer_ids(repo) -> set[int]:
    applications = await repo.rows(
        audit_log,
        audit_log.c.entity_type == "allocation_plan",
        audit_log.c.action.in_(("apply_plan", "verify_plan_transfer", "accept_plan_transfer")),
    )
    return {
        raw_id
        for application in applications
        for raw_id in (application["after_state"] or {}).get("bank_transfer_raw_ids", ())
    }
