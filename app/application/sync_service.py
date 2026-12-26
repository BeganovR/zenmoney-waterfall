from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, delete, or_, select, true

from app.application.baseline_service import (
    baseline_boundary,
    ignore_pre_baseline,
    pre_baseline_decision,
    read_baseline,
)
from app.application.classification_service import predict_operation, transaction_facts
from app.application.ledger_store import (
    account_roles,
    active_postings,
    as_posting,
    audit,
    ensure_states,
    month_of,
    write_postings,
)
from app.application.month_reconciliation import (
    lock_reconciliation_periods,
    reconcile_closed_months,
)
from app.application.ports import AccountSnapshot, TransactionSnapshot, ZenmoneyGateway
from app.application.reimbursement_matches import (
    MATCH_WINDOW,
    observed_transfer_ids,
    recorded_reimbursements,
)
from app.application.review_queries import RECEIPT_REVISION_ACTION
from app.application.review_service import classify_confirmed, post_settlement
from app.application.scheduled_expenses import expense_matches, linked_expense
from app.application.transfer_controller import (
    auto_settle_card_returns,
    record_unexpected_transfers,
    scan_transfers,
)
from app.domain.cashflow import income_occurrence_month
from app.domain.classifier import (
    SystemRule,
    classify_system,
    confident_income_match,
    normalize_payee,
)
from app.domain.ledger import (
    Posting,
    apportion,
    is_reimbursable_envelope,
    reverse_posting,
    spend_postings,
)
from app.domain.weekly import month_start
from app.infrastructure.db.models import (
    account_role_bindings,
    accounts,
    allocation_plans,
    audit_log,
    envelopes,
    income_sources,
    ledger_entries,
    raw_transaction_revisions,
    raw_transactions,
    sync_state,
    system_tx_rules,
    timeline_overrides,
)

SYNC_DAYS = 21


@dataclass(frozen=True, slots=True)
class SyncResult:
    accounts: int
    categories: int
    inserted: int
    revised: int
    missing: int


def _raw_changes(before: Mapping, after: Mapping) -> dict:
    return {
        key: {"before": before.get(key), "after": after.get(key)}
        for key in sorted(before.keys() | after.keys())
        if key not in before or key not in after or before[key] != after[key]
    }


def _json_scalar(value):
    return value.isoformat() if isinstance(value, date) else value


async def _match_income_source(repo, row, facts) -> int | None:
    sources = await repo.rows(income_sources, income_sources.c.is_active.is_(True))
    exact = [
        source["id"]
        for source in sources
        if confident_income_match(facts, source["match_criteria"])
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    original_payee = row["raw_json"].get("originalPayee")
    if row["payee_normalized"]:
        same_payer = raw_transactions.c.payee_normalized == row["payee_normalized"]
    elif isinstance(original_payee, str) and original_payee.strip():
        same_payer = raw_transactions.c.raw_json["originalPayee"].astext == original_payee
    elif row["comment"] and row["comment"].strip():
        same_payer = raw_transactions.c.comment == row["comment"]
    else:
        return None
    amount = row["income_minor"]
    evidence = await repo.session.execute(
        select(raw_transactions.c.income_source_id, raw_transactions.c.tx_date)
        .where(
            raw_transactions.c.income_source_id.is_not(None),
            raw_transactions.c.review_status == "confirmed",
            raw_transactions.c.account_to_id == row["account_to_id"],
            same_payer,
            raw_transactions.c.income_minor.between(
                (4 * amount + 4) // 5, min(4 * amount // 3, 2**63 - 1)
            ),
            raw_transactions.c.is_deleted.is_(False),
            raw_transactions.c.is_hold.is_(False),
            raw_transactions.c.missing_in_latest_sync.is_(False),
            raw_transactions.c.tx_date < row["tx_date"],
        )
        .distinct()
    )
    prior_dates = defaultdict(list)
    for source_id, day in evidence:
        prior_dates[source_id].append(day)
    candidates = []
    for source in sources:
        source_id = source["id"]
        expected = (source["expected_day"], source["expected_day_end"])
        period = income_occurrence_month(row["tx_date"], *expected)
        if period and any(
            (income_occurrence_month(day, *expected) or month_start(day)) < period
            for day in prior_dates[source_id]
        ):
            candidates.append(source_id)
    return candidates[0] if len(candidates) == 1 else None


async def _save_account(repo, snapshot: AccountSnapshot) -> int:
    key = snapshot.external_id
    values = {
        "title": snapshot.title,
        "institution": snapshot.institution,
        "account_type": snapshot.account_type,
        "currency": snapshot.currency,
        "current_balance_minor": snapshot.balance_minor,
        "is_archived": snapshot.is_archived,
        "is_in_balance": snapshot.is_in_balance,
        "is_active": not snapshot.is_archived,
    }
    old = await repo.get(accounts, zenmoney_account_id=key)
    if old is None:
        row = await repo.insert(
            accounts,
            zenmoney_account_id=key,
            opening_balance_minor=snapshot.balance_minor,
            **values,
        )
    else:
        row = old
        if any(old[field] != value for field, value in values.items()):
            (row,) = await repo.update(accounts, accounts.c.id == old["id"], **values)
    if snapshot.is_archived:
        roles = await account_roles(repo, row["id"])
        if roles != {"ignored"}:
            await repo.session.execute(
                delete(account_role_bindings).where(account_role_bindings.c.account_id == row["id"])
            )
            await repo.insert(
                account_role_bindings, account_id=row["id"], role="ignored", is_primary=False
            )
            await audit(
                repo,
                actor="system_sync",
                entity_type="account",
                entity_id=row["id"],
                action="archive_account",
                before={"roles": sorted(roles)},
                after={"roles": ["ignored"]},
            )
    return row["id"]


async def _save_transaction(
    repo, snapshot: TransactionSnapshot, account_ids: dict[str, int], *, is_live: bool
):
    account_from_id = (
        account_ids[snapshot.expense_account_id] if snapshot.expense_account_id else None
    )
    account_to_id = account_ids[snapshot.income_account_id] if snapshot.income_account_id else None
    values = {
        "tx_date": snapshot.tx_date,
        "tx_timestamp": snapshot.tx_timestamp,
        "tx_type": snapshot.tx_type,
        "outcome_minor": snapshot.expense_minor,
        "income_minor": snapshot.income_minor,
        "account_from_id": account_from_id,
        "account_to_id": account_to_id,
        "payee": snapshot.payee,
        "payee_normalized": normalize_payee(snapshot.payee) or None,
        "merchant_id": snapshot.raw.get("merchantId"),
        "zenmoney_category": snapshot.category,
        "comment": snapshot.comment,
        "is_hold": snapshot.is_hold,
        "is_deleted": snapshot.is_deleted,
        "raw_json": snapshot.raw,
    }
    old = await repo.get(raw_transactions, zenmoney_tx_id=snapshot.external_id)
    if old is None:
        row = await repo.insert(
            raw_transactions,
            zenmoney_tx_id=snapshot.external_id,
            ingested_live=is_live,
            review_status="ignored" if snapshot.is_deleted else "pending_review",
            **values,
        )
        await repo.insert(
            raw_transaction_revisions,
            raw_tx_id=row["id"],
            revision_no=1,
            changed_fields={},
            raw_json=snapshot.raw,
        )
        return row, None, 1
    if not any(old[k] != v for k, v in values.items()):
        if old["missing_in_latest_sync"]:
            await repo.update(
                raw_transactions, raw_transactions.c.id == old["id"], missing_in_latest_sync=False
            )
        return old, old, 0
    revisions = await repo.rows(
        raw_transaction_revisions,
        raw_transaction_revisions.c.raw_tx_id == old["id"],
        order_by=(raw_transaction_revisions.c.revision_no.desc(),),
    )
    revision = revisions[0]["revision_no"] + 1 if revisions else 1
    (row,) = await repo.update(
        raw_transactions,
        raw_transactions.c.id == old["id"],
        missing_in_latest_sync=False,
        **values,
    )
    changed = _raw_changes(old["raw_json"], snapshot.raw)
    derived = {
        field: {"before": _json_scalar(old[field]), "after": _json_scalar(value)}
        for field, value in values.items()
        if field != "raw_json" and old[field] != value
    }
    if derived:
        changed["_normalized"] = derived
    await repo.insert(
        raw_transaction_revisions,
        raw_tx_id=old["id"],
        revision_no=revision,
        changed_fields=changed,
        raw_json=snapshot.raw,
    )
    return row, old, revision


async def _desired_postings(repo, entries, old, new):
    month = month_of(new["tx_date"])
    if new["is_deleted"]:
        return ()
    active = defaultdict(int)
    for row in entries:
        effect = row["projection_entry_type"] or row["entry_type"]
        active[effect, row["envelope_id"], row["one_off_goal_id"]] += row["amount_minor"]
    confirmations = await repo.rows(
        audit_log,
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.entity_id == str(new["id"]),
        audit_log.c.action.in_(
            ("expense", "refund", "ignore", "income", "passive_income", "undo_review")
        ),
        order_by=(audit_log.c.id.desc(),),
    )
    confirmation = confirmations[0] if confirmations else None
    desired = []
    for effect, is_refund, amount_field, account_field in (
        ("expense", False, "outcome_minor", "account_from_id"),
        ("refund", True, "income_minor", "account_to_id"),
    ):
        if confirmation and confirmation["action"] == effect:
            after = confirmation["after_state"]
            weights = {
                (is_goal, int(target)): weight
                for is_goal, field in ((False, "parts"), (True, "goal_parts"))
                for target, weight in after.get(field, {}).items()
            }
        else:
            weights = {
                (goal_id is not None, goal_id if goal_id is not None else envelope_id): abs(amount)
                for (kind, envelope_id, goal_id), amount in active.items()
                if kind == effect and (envelope_id is not None or goal_id is not None) and amount
            }
        if not weights or not new[amount_field]:
            continue
        apportioned = apportion(new[amount_field], weights)
        parts = {
            target: amount
            for (is_goal, target), amount in apportioned.items()
            if not is_goal and amount
        }
        goal_parts = {
            target: amount
            for (is_goal, target), amount in apportioned.items()
            if is_goal and amount
        }
        gateway_paid_daily = set()
        roles = await account_roles(repo, new[account_field])
        reimbursable = set()
        for envelope_id in parts:
            envelope = await repo.get(envelopes, id=envelope_id)
            if is_reimbursable_envelope(envelope["layer"], envelope["account_role"]):
                reimbursable.add(envelope_id)
            if (
                envelope["account_role"] == "daily_card"
                and "daily_card" not in roles
                and roles & {"gateway", "sinking_funds"}
            ):
                gateway_paid_daily.add(envelope_id)
        is_daily = "daily_card" in roles
        if old[account_field] == new[account_field] and any(
            kind == "reimbursement_accrued" and amount and target not in gateway_paid_daily
            for (kind, target, _), amount in active.items()
        ):
            is_daily = True
        desired.extend(
            spend_postings(
                parts,
                reimbursable,
                is_daily_card=is_daily,
                gateway_paid_daily_ids=gateway_paid_daily,
                is_refund=is_refund,
                year_month=month,
                goal_parts=goal_parts,
            ),
        )
    if new["tx_type"] == "transfer" and not new["is_hold"]:
        advances = await repo.rows(
            audit_log,
            audit_log.c.entity_type == "raw_transaction",
            audit_log.c.entity_id == str(new["id"]),
            audit_log.c.action == "record_cross_account_advance",
        )
        for entry in advances:
            originals = await repo.rows(
                ledger_entries, ledger_entries.c.audit_log_id == entry["id"]
            )
            if (old["account_from_id"], old["account_to_id"]) != (
                new["account_from_id"],
                new["account_to_id"],
            ):
                continue
            for original in originals:
                amount = -original["amount_minor"]
                if (
                    original["note"] == "gateway_paid_daily"
                    and 0 < amount == new["outcome_minor"] == new["income_minor"]
                ):
                    desired.append(
                        Posting(
                            "adjustment",
                            -amount,
                            original["envelope_id"],
                            month,
                            projection_entry_type="reimbursement_accrued",
                            note="gateway_paid_daily",
                        )
                    )
    was_passive_income = active.get(("passive_income", None, None)) or (
        confirmation and confirmation["action"] == "passive_income"
    )
    if was_passive_income and not new["is_hold"] and new["income_minor"]:
        desired.append(Posting("passive_income", new["income_minor"], year_month=month))
    return tuple(desired)


async def _revised_reimbursement(repo, old, new) -> tuple[Posting, ...]:
    if new["tx_type"] != "transfer" or new["is_deleted"] or new["is_hold"]:
        return ()
    rows = await repo.rows(
        audit_log,
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.entity_id == str(new["id"]),
        audit_log.c.action == "confirm_reimbursement",
        order_by=(audit_log.c.id,),
    )
    partials = [item["after_state"] for item in rows if item["after_state"].get("partial")]
    if partials:
        records = [item["after_state"] for item in rows if not item["after_state"].get("plan_id")]
        if any(
            record.get(field) != new[field]
            for record in records
            for field in ("account_from_id", "account_to_id")
        ):
            return ()
        amount = min(
            sum(record["settled_minor"] for record in records),
            new["income_minor"],
            new["outcome_minor"],
        )
        if not amount:
            return ()
        if records[0].get("direction") == "card_to_gateway":
            return (
                Posting(
                    "adjustment",
                    amount,
                    year_month=month_of(new["tx_date"]),
                    projection_entry_type="reimbursement_settled",
                    note="card_to_gateway",
                ),
            )
        return (Posting("reimbursement_settled", -amount, year_month=month_of(new["tx_date"])),)
    for row in rows:
        recorded = row["after_state"]
        if any(
            recorded.get(field, old[field]) != new[field]
            for field in ("account_from_id", "account_to_id")
        ):
            continue
        if recorded.get("reimbursement_netted"):
            if recorded["transfer_amount_minor"] != new["outcome_minor"] or (
                new["outcome_minor"] != new["income_minor"]
            ):
                continue
            amount = recorded["settled_minor"]
        else:
            amount = min(recorded["settled_minor"], new["outcome_minor"], new["income_minor"])
        if amount:
            if recorded.get("direction") == "card_to_gateway":
                return (
                    Posting(
                        "adjustment",
                        amount,
                        year_month=month_of(new["tx_date"]),
                        projection_entry_type="reimbursement_settled",
                        note="card_to_gateway",
                    ),
                )
            return (Posting("reimbursement_settled", -amount, year_month=month_of(new["tx_date"])),)
    return ()


async def _revise_scheduled_expense(repo, expense, old, new, revision, *, reopen: bool) -> None:
    old_date, new_date = old["tx_date"], new["tx_date"]
    if (
        not reopen
        and old_date == new_date
        and old["outcome_minor"] == new["outcome_minor"]
        and old["account_from_id"] == new["account_from_id"]
    ):
        return
    entries = [
        entry
        for entry in await active_postings(repo, new["id"])
        if (entry["projection_entry_type"] or entry["entry_type"]) == "reimbursement_accrued"
        or reopen
        and entry["projection_entry_type"] == "gap_reserve"
    ]
    postings = [
        reverse_posting(entry["id"], replace(as_posting(entry), note=entry["note"]))
        for entry in entries
    ]
    month = month_of(new_date)
    if not reopen and "daily_card" in await account_roles(repo, new["account_from_id"]):
        postings.append(Posting("reimbursement_accrued", new["outcome_minor"], year_month=month))
    if not postings and not reopen:
        return
    closed = await lock_reconciliation_periods(
        repo, {month, *(entry["year_month"] for entry in entries)}
    )
    event_key = expense["event_key"]
    audit_id = await audit(
        repo,
        actor="system_sync",
        entity_type="raw_transaction",
        entity_id=new["id"],
        action="reopen_scheduled_expense" if reopen else "revise_provider_transaction",
        before={"amount_minor": old["outcome_minor"], "is_paid": True},
        after={
            "amount_minor": new["outcome_minor"],
            "event_key": event_key,
            "is_paid": not reopen,
            "closed_periods_checked": list(closed),
        },
        key=f"provider-revision:{new['id']}:{revision}",
    )
    await write_postings(
        repo,
        postings,
        audit_id=audit_id,
        day=new_date,
        raw_tx_id=new["id"],
        reversal_dates={entry["id"]: entry["effective_date"] or old_date for entry in entries},
    )
    if reopen:
        await repo.update(
            timeline_overrides, timeline_overrides.c.event_key == event_key, is_paid=False
        )
    await reconcile_closed_months(repo, closed, cause_audit_id=audit_id, actor="system_sync")


async def _revise_financial_postings(
    repo, old, new, revision: int, *, reset_review=False, exclude_from_budget=False
) -> None:
    prior = await active_postings(repo, new["id"])
    reimbursement = () if exclude_from_budget else await _revised_reimbursement(repo, old, new)
    if not prior and not reimbursement:
        return
    desired = reimbursement + (
        () if reset_review else await _desired_postings(repo, prior, old, new)
    )
    old_date, new_date = old["tx_date"], new["tx_date"]
    old_month, new_month = month_of(old_date), month_of(new_date)
    if old_date != new_date or new["is_deleted"] or reset_review:
        postings = tuple(reverse_posting(row["id"], as_posting(row)) for row in prior) + desired
    else:
        delta = defaultdict(int)
        for row in prior:
            effect = row["projection_entry_type"] or row["entry_type"]
            delta[effect, row["envelope_id"], row["one_off_goal_id"]] -= row["amount_minor"]
        for posting in desired:
            effect = posting.projection_entry_type or posting.entry_type
            delta[effect, posting.envelope_id, posting.goal_id] += posting.amount_minor
        postings = tuple(
            Posting(
                "adjustment",
                amount,
                envelope_id,
                new_month,
                projection_entry_type=effect,
                goal_id=goal_id,
            )
            for (effect, envelope_id, goal_id), amount in delta.items()
            if amount
        )
    if not postings:
        return
    periods = {old_month, new_month, *(row["year_month"] for row in prior)}
    closed = await lock_reconciliation_periods(repo, periods)
    audit_id = await audit(
        repo,
        actor="system_sync",
        entity_type="raw_transaction",
        entity_id=new["id"],
        action="delete_provider_transaction"
        if new["is_deleted"]
        else "revise_provider_transaction",
        before={
            "expense_minor": old["outcome_minor"],
            "income_minor": old["income_minor"],
            "hold": old["is_hold"],
        },
        after={
            "expense_minor": new["outcome_minor"],
            "income_minor": new["income_minor"],
            "hold": new["is_hold"],
            "closed_periods_checked": list(closed),
        },
        key=f"provider-revision:{new['id']}:{revision}",
    )
    await write_postings(
        repo,
        postings,
        audit_id=audit_id,
        day=new_date,
        raw_tx_id=new["id"],
        reversal_dates={row["id"]: row["effective_date"] or old_date for row in prior},
    )
    await reconcile_closed_months(repo, closed, cause_audit_id=audit_id, actor="system_sync")


async def _flag_applied_income_revision(repo, old, new, revision: int) -> bool:
    changed_fields = (
        "income_minor",
        "is_hold",
        "is_deleted",
        "tx_date",
        "account_to_id",
        "tx_type",
    )
    if not old["income_minor"] or not any(old[field] != new[field] for field in changed_fields):
        return False
    plans = await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
        allocation_plans.c.trigger_raw_tx_ids.contains([old["id"]]),
    )
    if not plans:
        return False
    await audit(
        repo,
        actor="system_sync",
        entity_type="raw_transaction",
        entity_id=new["id"],
        action=RECEIPT_REVISION_ACTION,
        before={"income_minor": old["income_minor"], "date": old["tx_date"].isoformat()},
        after={
            "income_minor": new["income_minor"],
            "date": new["tx_date"].isoformat(),
            "plan_ids": [plan["id"] for plan in plans],
            "is_hold": new["is_hold"],
            "is_deleted": new["is_deleted"],
        },
        key=f"applied-receipt-revision:{new['id']}:{revision}",
    )
    return True


async def _match_shared_reimbursement(
    repo, row, consumed_transactions, consumed_plans, *, reverse: bool
) -> None:
    matches = []
    for plan in await repo.rows(
        allocation_plans,
        allocation_plans.c.status.in_(("applied", "modified_and_applied")),
        allocation_plans.c.created_at < row["created_at"],
        allocation_plans.c.id.not_in(consumed_plans),
    ):
        transfer_summary = plan["transfer_summary"]
        as_of = date.fromisoformat(transfer_summary["as_of"])
        if not as_of <= row["tx_date"] <= as_of + MATCH_WINDOW:
            continue
        for transfer in transfer_summary["transfers"]:
            if (
                transfer["account_from_id"] == row["account_from_id"]
                and transfer["account_to_id"] == row["account_to_id"]
                and transfer["amount_minor"] == row["outcome_minor"] == row["income_minor"]
                and transfer.get("reimbursement_minor", 0)
                and bool(transfer.get("reimbursement_netted")) == reverse
            ):
                matches.append((plan, transfer["reimbursement_minor"]))
    if len(matches) != 1:
        return
    plan, amount = matches[0]
    as_of = date.fromisoformat(plan["transfer_summary"]["as_of"])
    matching_transfers = await repo.rows(
        raw_transactions,
        raw_transactions.c.id != row["id"],
        raw_transactions.c.id.not_in(consumed_transactions),
        raw_transactions.c.tx_date.between(as_of, as_of + MATCH_WINDOW),
        raw_transactions.c.created_at > plan["created_at"],
        raw_transactions.c.tx_type == "transfer",
        raw_transactions.c.account_from_id == row["account_from_id"],
        raw_transactions.c.account_to_id == row["account_to_id"],
        raw_transactions.c.outcome_minor == row["outcome_minor"],
        raw_transactions.c.income_minor == row["income_minor"],
        raw_transactions.c.is_deleted.is_(False),
        raw_transactions.c.is_hold.is_(False),
        raw_transactions.c.missing_in_latest_sync.is_(False),
    )
    if matching_transfers:
        return
    await ensure_states(repo, [month_of(row["tx_date"])])
    await post_settlement(
        repo,
        row,
        key=f"plan-reimbursement:{plan['id']}",
        plan_id=plan["id"],
        maximum_minor=amount,
        actor="system_sync",
    )
    consumed_transactions.add(row["id"])
    consumed_plans.add(plan["id"])


async def _match_reimbursements(
    repo, start, end, changed_ids, *, boundary=None, protected=()
) -> None:
    accounts_by_role = defaultdict(set)
    bindings = await repo.rows(
        account_role_bindings,
        account_role_bindings.c.role.in_(("sinking_funds", "daily_card", "gateway")),
    )
    for binding in bindings:
        accounts_by_role[binding["role"]].add(binding["account_id"])
    if not accounts_by_role["sinking_funds"] or not accounts_by_role["daily_card"]:
        return
    consumed_transactions, consumed_plans = await recorded_reimbursements(repo)
    consumed_transactions.update(await observed_transfer_ids(repo))
    consumed_transactions.update(protected)
    shared = accounts_by_role["sinking_funds"] & accounts_by_role["gateway"]
    daily = accounts_by_role["daily_card"]
    recent = await repo.rows(
        raw_transactions,
        raw_transactions.c.id.not_in(consumed_transactions),
        ~boundary.before(raw_transactions.c) if boundary else true(),
        ~pre_baseline_decision(raw_transactions.c.id) if boundary else true(),
        raw_transactions.c.tx_date.between(start, end),
        raw_transactions.c.tx_type == "transfer",
        or_(
            and_(
                raw_transactions.c.account_from_id.in_(shared),
                raw_transactions.c.account_to_id.in_(daily),
            ),
            and_(
                raw_transactions.c.account_from_id.in_(daily),
                raw_transactions.c.account_to_id.in_(shared),
            ),
        ),
        raw_transactions.c.account_from_id != raw_transactions.c.account_to_id,
        raw_transactions.c.outcome_minor > 0,
        raw_transactions.c.income_minor > 0,
        raw_transactions.c.is_deleted.is_(False),
        raw_transactions.c.is_hold.is_(False),
        raw_transactions.c.missing_in_latest_sync.is_(False),
        or_(raw_transactions.c.ingested_live.is_(True), raw_transactions.c.id.in_(changed_ids)),
        order_by=(
            raw_transactions.c.tx_date,
            raw_transactions.c.created_at,
            raw_transactions.c.zenmoney_tx_id,
        ),
    )
    for row in recent:
        await _match_shared_reimbursement(
            repo,
            row,
            consumed_transactions,
            consumed_plans,
            reverse=row["account_to_id"] in shared,
        )


class SyncService:
    def __init__(self, db, gateway: ZenmoneyGateway) -> None:
        self.db = db
        self.gateway = gateway

    async def discover_accounts(self) -> list[dict]:
        snapshots = await self.gateway.list_accounts()
        result = []
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            for item in sorted(snapshots, key=lambda a: a.external_id):
                local_id = await _save_account(repo, item)
                if not item.is_archived:
                    result.append({"id": local_id, "title": item.title, "currency": item.currency})
        return result

    async def backfill(self, start: date, end: date) -> SyncResult:
        return await self._run(start, end, is_backfill=True)

    async def sync(self, end: date, *, require_full_accounts: bool = False) -> SyncResult:
        return await self._run(
            end - timedelta(days=SYNC_DAYS - 1),
            end,
            is_backfill=False,
            require_full_accounts=require_full_accounts,
        )

    async def _run(
        self, start: date, end: date, *, is_backfill: bool, require_full_accounts: bool = False
    ) -> SyncResult:
        if start > end:
            raise ValueError("Sync start cannot be after end")
        started_at = datetime.now(UTC)
        account_snapshots = await self.gateway.list_accounts()
        categories = await self.gateway.list_categories()
        transactions: dict[str, TransactionSnapshot] = {}
        cursors: set[str] = set()
        cursor = None
        while True:
            page = await self.gateway.list_transactions(start, end, cursor)
            for tx in page.data:
                if not start <= tx.tx_date <= end:
                    raise ValueError("Operation falls outside requested date range")
                if tx.external_id in transactions and transactions[tx.external_id] != tx:
                    raise ValueError("Operation changed during pagination, retry the sync")
                transactions[tx.external_id] = tx
            cursor = page.next_cursor
            if cursor is None:
                break
            if cursor in cursors:
                raise ValueError("Pagination repeated a continuation cursor")
            cursors.add(cursor)

        inserted = revised = missing = 0
        async with self.db.transaction() as repo:
            sync_metadata = await repo.lock_sync()
            last_run = sync_metadata["last_sync_at"]
            if last_run is not None and last_run > started_at:
                if require_full_accounts:
                    raise ValueError("Синхронизация уже обновилась параллельно. Повторите команду")
                return SyncResult(len(account_snapshots), len(categories), 0, 0, 0)
            if require_full_accounts:
                remote_ids = {snapshot.external_id for snapshot in account_snapshots}
                active_ids = set(
                    await repo.session.scalars(
                        select(accounts.c.zenmoney_account_id).where(
                            accounts.c.is_active,
                            ~accounts.c.is_archived,
                        )
                    )
                )
                if not remote_ids or active_ids - remote_ids:
                    raise ValueError(
                        "Zenmoney не вернул все активные счета. Повторите синхронизацию"
                    )
            account_ids = {}
            for snapshot in sorted(account_snapshots, key=lambda entry: entry.external_id):
                account_ids[snapshot.external_id] = await _save_account(repo, snapshot)

            changed = []
            for snapshot in sorted(
                transactions.values(), key=lambda tx: (tx.tx_date, tx.external_id)
            ):
                row, old, revision = await _save_transaction(
                    repo, snapshot, account_ids, is_live=not is_backfill
                )
                if revision:
                    changed.append((row, old, revision))
                    inserted += old is None
                    revised += old is not None

            baseline = await read_baseline(repo)
            boundary = baseline_boundary(baseline) if baseline else None
            for row, old, revision in changed:
                before_baseline = boundary is not None and boundary.excludes(row)
                if boundary is not None and (
                    (
                        old is not None
                        and old["review_status"] == "ignored"
                        and await repo.session.scalar(select(pre_baseline_decision(str(row["id"]))))
                    )
                    or (
                        before_baseline
                        and (old is None or old["review_status"] in ("pending_review", "ignored"))
                    )
                ):
                    if row["review_status"] != "ignored":
                        await ignore_pre_baseline(repo, [row], baseline["id"], actor="system_sync")
                    continue
                applied_receipt_revision = False
                if old is not None:
                    crossed_baseline = before_baseline and not boundary.excludes(old)
                    reset_review = not row["is_deleted"] and (
                        old["is_deleted"]
                        or crossed_baseline
                        or any(
                            old[field] != row[field]
                            for field in ("tx_type", "account_from_id", "account_to_id")
                        )
                        or old["review_status"] == "auto_processed"
                        and (
                            any(
                                old[field] != row[field]
                                for field in (
                                    "payee",
                                    "comment",
                                    "merchant_id",
                                    "zenmoney_category",
                                )
                            )
                            or old["raw_json"].get("_zenmoney_references")
                            != row["raw_json"].get("_zenmoney_references")
                        )
                    )
                    expense = await linked_expense(repo, row["id"])
                    if expense:
                        reset_review = not row["is_deleted"] and (
                            crossed_baseline
                            or row["tx_type"] != "expense"
                            or row["is_hold"]
                            or row["outcome_minor"] <= 0
                            or not (await account_roles(repo, row["account_from_id"])) - {"ignored"}
                        )
                        await _revise_scheduled_expense(
                            repo,
                            expense,
                            old,
                            row,
                            revision,
                            reopen=reset_review or row["is_deleted"],
                        )
                    else:
                        await _revise_financial_postings(
                            repo,
                            old,
                            row,
                            revision,
                            reset_review=reset_review,
                            exclude_from_budget=crossed_baseline,
                        )
                    applied_receipt_revision = await _flag_applied_income_revision(
                        repo, old, row, revision
                    )
                    if reset_review:
                        (row,) = await repo.update(
                            raw_transactions,
                            raw_transactions.c.id == row["id"],
                            review_status="pending_review",
                            income_source_id=None,
                            ingested_live=row["ingested_live"] or not is_backfill,
                        )
                if row["is_deleted"]:
                    await repo.update(
                        raw_transactions,
                        raw_transactions.c.id == row["id"],
                        review_status="ignored",
                    )
                elif before_baseline and row["review_status"] == "pending_review":
                    await ignore_pre_baseline(repo, [row], baseline["id"], actor="system_sync")
                elif (
                    not is_backfill
                    and row["review_status"] == "pending_review"
                    and not applied_receipt_revision
                ):
                    await self._triage(repo, row, revision)

            if not is_backfill:
                missing_rows = await repo.update(
                    raw_transactions,
                    raw_transactions.c.tx_date.between(start, end),
                    raw_transactions.c.is_deleted.is_(False),
                    raw_transactions.c.zenmoney_tx_id.not_in(tuple(transactions)),
                    missing_in_latest_sync=True,
                )
                missing = len(missing_rows)
                protected_transfers = await scan_transfers(repo, end)
                changed_ids = tuple(row["id"] for row, _, _ in changed)
                await _match_reimbursements(
                    repo,
                    start,
                    end,
                    changed_ids,
                    boundary=boundary,
                    protected=protected_transfers,
                )
                await auto_settle_card_returns(repo, end, protected_transfers)
                await record_unexpected_transfers(repo, changed_ids, protected_transfers)
            await repo.update(
                sync_state,
                sync_state.c.id == 1,
                last_sync_at=started_at,
                last_sync_status="ok",
            )
        return SyncResult(len(account_snapshots), len(categories), inserted, revised, missing)

    async def _triage(self, repo, row, revision: int) -> None:
        configured = await repo.rows(system_tx_rules, system_tx_rules.c.is_active.is_(True))
        facts = await transaction_facts(repo, row)
        rules = (
            SystemRule(
                rule["id"],
                rule["rule_type"],
                rule["action"],
                rule["account_id"],
                rule["criteria"],
                rule["priority"],
            )
            for rule in configured
        )
        matched = classify_system(facts, rules)
        key = f"system-operation:{row['id']}:{revision}"
        from_roles, to_roles = facts.from_roles, facts.to_roles
        from_tracked = bool(from_roles - {"ignored"})
        to_tracked = bool(to_roles - {"ignored"})
        if matched and matched.action == "passive_income" and not row["is_hold"] and to_tracked:
            await classify_confirmed(
                repo, row, {}, key=key, action="passive_income", actor="system_sync"
            )
            return
        own_transfer = row["tx_type"] == "transfer" and from_tracked and to_tracked
        if (
            (matched and matched.action in ("internal_transfer", "ignore"))
            or own_transfer
            or ("ignored" in from_roles or "ignored" in to_roles)
            and not (from_tracked or to_tracked)
        ):
            await classify_confirmed(repo, row, {}, key=key, action="ignore", actor="system_sync")
            if own_transfer:
                await repo.update(
                    raw_transactions, raw_transactions.c.id == row["id"], review_status="ignored"
                )
            return
        if to_tracked and not from_tracked and row["income_minor"] > 0:
            source_id = await _match_income_source(repo, row, facts)
            if row["income_source_id"] != source_id:
                await repo.update(
                    raw_transactions,
                    raw_transactions.c.id == row["id"],
                    income_source_id=source_id,
                )
        elif from_tracked and row["outcome_minor"] > 0 and not await expense_matches(repo, row):
            hinted = (
                matched.criteria.get("envelope_id")
                if matched and matched.action == "suggest_expense"
                else None
            )
            await predict_operation(repo, row, hinted, key=key)
