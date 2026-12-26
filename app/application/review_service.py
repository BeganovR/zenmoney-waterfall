from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select

from app.application.baseline_service import baseline_boundary, pre_baseline_decision, read_baseline
from app.application.ledger_store import (
    account_roles,
    active_postings,
    as_posting,
    audit,
    ensure_states,
    existing_action,
    month_of,
    net_reimbursement,
    write_postings,
)
from app.application.month_reconciliation import (
    lock_reconciliation_periods,
    reconcile_closed_months,
)
from app.application.reimbursement_matches import (
    MATCH_WINDOW,
    observed_transfer_ids,
    recorded_reimbursements,
)
from app.application.scheduled_expenses import (
    CONFIRM_EXPENSE,
    expense_button_id,
    expense_matches,
    expense_release_postings,
    linked_expense,
)
from app.domain.classifier import requires_manual_merchant
from app.domain.ledger import Posting, is_reimbursable_envelope, reverse_posting, spend_postings
from app.infrastructure.db.models import (
    account_role_bindings,
    allocation_plans,
    audit_log,
    budget_periods,
    classification_events,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transaction_revisions,
    raw_transactions,
    timeline_overrides,
)

_DECISION_LABELS = {
    "expense": "расход",
    "refund": "возврат товара",
    "ignore": "транзит / не в бюджет",
    "income": "доход",
    "passive_income": "пассивный доход",
    "confirm_reimbursement": "возмещение",
    CONFIRM_EXPENSE: "расход по плану",
}


class AlreadyClassifiedError(ValueError):
    def __init__(
        self, category: str | None, actor_name: str | None, actor_user_id: int | None
    ) -> None:
        self.category = category
        self.actor_name = actor_name
        self.actor_user_id = actor_user_id
        if actor_name:
            message = f"Уже разобрал(а) {actor_name}"
            if category:
                message += f" → {category}"
        else:
            message = f"Уже разобрано: {category}" if category else "Операция уже разобрана"
        super().__init__(message)


def decision_actor(actor_name: str | None, actor_user_id: int | None) -> dict[str, str | int]:
    return {
        **({"actor_name": actor_name} if actor_name is not None else {}),
        **({"actor_user_id": actor_user_id} if actor_user_id is not None else {}),
    }


async def classification_result(repo, raw_tx_id: int) -> AlreadyClassifiedError:
    query = (
        select(audit_log.c.action, audit_log.c.after_state)
        .where(
            audit_log.c.entity_type == "raw_transaction",
            audit_log.c.entity_id == str(raw_tx_id),
            audit_log.c.action.in_(_DECISION_LABELS),
        )
        .order_by(audit_log.c.id.desc())
        .limit(1)
    )
    decision = (await repo.session.execute(query)).mappings().one_or_none()
    if decision is None:
        return AlreadyClassifiedError(None, None, None)
    after = decision["after_state"] or {}
    labels = []
    for table, keys in ((envelopes, "parts"), (one_off_goals, "goal_parts")):
        if target_ids := after.get(keys):
            labels.extend(
                await repo.session.scalars(
                    select(table.c.name)
                    .where(table.c.id.in_([int(key) for key in target_ids]))
                    .order_by(table.c.id)
                )
            )
    if source_id := after.get("income_source_id"):
        source = await repo.get(income_sources, id=source_id)
        if source:
            labels.append(source["name"])
    return AlreadyClassifiedError(
        " + ".join(labels) or after.get("event_title") or _DECISION_LABELS[decision["action"]],
        after.get("actor_name"),
        after.get("actor_user_id"),
    )


async def load_raw(
    repo,
    raw_tx_id: int,
    *,
    expected_revision: int | None = None,
    for_update: bool = False,
    require_pending: bool = False,
) -> Mapping[str, Any]:
    query = select(raw_transactions).where(raw_transactions.c.id == raw_tx_id)
    if for_update or require_pending:
        query = query.with_for_update()
    row = (await repo.session.execute(query)).mappings().one_or_none()
    if not row or row["is_deleted"]:
        raise ValueError("Operation is missing or deleted")
    if require_pending and row["review_status"] != "pending_review":
        raise await classification_result(repo, raw_tx_id)
    if expected_revision is not None:
        revision = await repo.session.scalar(
            select(func.max(raw_transaction_revisions.c.revision_no)).where(
                raw_transaction_revisions.c.raw_tx_id == raw_tx_id
            )
        )
        if revision != expected_revision or row["missing_in_latest_sync"]:
            raise ValueError("Operation changed during review")
    return row


async def _learn(repo, row, parts: Mapping[int, int], actor: str) -> None:
    payee = row["payee_normalized"]
    if not payee or actor != "user":
        return
    target = next(iter(parts)) if len(parts) == 1 else None
    manual = requires_manual_merchant(row["merchant_id"], row["zenmoney_category"], row["raw_json"])
    previous = (
        await repo.session.execute(
            select(audit_log.c.actor, audit_log.c.after_state)
            .where(
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.entity_id == str(row["id"]),
                audit_log.c.action.in_(("expense", "refund", "ignore", "income", "passive_income")),
            )
            .order_by(audit_log.c.id.desc())
            .offset(1)
            .limit(1)
        )
    ).one_or_none()
    previous_parts = (
        previous.after_state.get("parts", {}) if previous and previous.actor == "user" else {}
    )
    prior_target = int(next(iter(previous_parts))) if len(previous_parts) == 1 else None
    if target == prior_target:
        return
    matches = await repo.rows(
        merchant_rules,
        merchant_rules.c.pattern == payee,
        merchant_rules.c.match_type == "exact",
        merchant_rules.c.action == "classify",
        merchant_rules.c.is_active.is_(True),
        merchant_rules.c.min_amount_minor.is_(None),
        merchant_rules.c.max_amount_minor.is_(None),
        merchant_rules.c.day_start.is_(None),
        merchant_rules.c.day_end.is_(None),
        order_by=(merchant_rules.c.priority, merchant_rules.c.id),
    )
    existing = next((rule for rule in matches if rule["target_envelope_id"] == target), None)
    for rule in matches:
        if rule["target_envelope_id"] == target:
            continue
        evidence = {}
        if rule["target_envelope_id"] == prior_target:
            evidence["confirmed_count"] = max(0, rule["confirmed_count"] - 1)
        if target is not None:
            evidence["override_count"] = rule["override_count"] + 1
        if evidence:
            if manual:
                evidence["never_auto_approve"] = True
            await repo.update(
                merchant_rules, merchant_rules.c.id == rule["id"], auto_approve=False, **evidence
            )

    if existing:
        restrictions = {"never_auto_approve": True, "auto_approve": False} if manual else {}
        await repo.update(
            merchant_rules,
            merchant_rules.c.id == existing["id"],
            confirmed_count=merchant_rules.c.confirmed_count + 1,
            **restrictions,
        )
    elif target is not None:
        await repo.insert(
            merchant_rules,
            action="classify",
            pattern=payee,
            match_type="exact",
            target_envelope_id=target,
            confirmed_count=1,
            never_auto_approve=manual,
        )


async def _event(repo, row, parts: Mapping[int, int], action: str, note: str | None) -> None:
    prior = await repo.rows(
        classification_events,
        classification_events.c.raw_tx_id == row["id"],
        classification_events.c.chosen_action == "prediction",
        order_by=(classification_events.c.id.desc(),),
    )
    prediction = prior[0] if prior else {}
    chosen = next(iter(parts)) if len(parts) == 1 else None
    await repo.insert(
        classification_events,
        raw_tx_id=row["id"],
        predicted_envelope_id=prediction.get("predicted_envelope_id"),
        prediction_source=prediction.get("prediction_source", "user"),
        confidence=prediction.get("confidence"),
        chosen_envelope_id=chosen,
        chosen_action=action,
        was_override=bool(prediction and chosen != prediction.get("predicted_envelope_id")),
        user_note=note,
    )


async def exact_reimbursement_accrual(repo, transfer, expense) -> int:
    if (
        expense is None
        or expense["review_status"] != "confirmed"
        or expense["account_from_id"] != transfer["account_to_id"]
        or expense["outcome_minor"] != transfer["income_minor"]
        or transfer["outcome_minor"] != transfer["income_minor"]
        or not transfer["tx_date"] - MATCH_WINDOW <= expense["tx_date"] <= transfer["tx_date"]
        or expense["is_deleted"]
        or expense["missing_in_latest_sync"]
    ):
        return 0
    accrued = [
        posting
        for posting in await active_postings(repo, expense["id"])
        if (posting["projection_entry_type"] or posting["entry_type"]) == "reimbursement_accrued"
    ]
    amount = sum(posting["amount_minor"] for posting in accrued)
    if amount <= 0 or amount != transfer["income_minor"]:
        return 0
    entries = ledger_entries.c
    linked_expense = audit_log.c.after_state["expense_raw_tx_id"].astext
    if await repo.session.scalar(
        select(entries.id)
        .select_from(ledger_entries.outerjoin(audit_log, entries.audit_log_id == audit_log.c.id))
        .where(
            func.coalesce(entries.projection_entry_type, entries.entry_type)
            == "reimbursement_settled",
            entries.amount_minor < 0,
            or_(
                linked_expense == str(expense["id"]),
                # Later pooled settlements, including Waterfall, could have paid this expense.
                and_(linked_expense.is_(None), entries.id > min(row["id"] for row in accrued)),
            ),
        )
        .limit(1)
    ):
        return 0
    return amount


async def deferred_card_return(repo, transfer):
    return await existing_action(
        repo,
        f"transfer-controller:defer:{transfer['id']}:{transfer['income_minor']}:"
        f"{transfer['account_to_id']}",
    )


async def confirmed_deferred_expense(repo, transfer, deferred):
    candidates = []
    for raw_id in deferred["after_state"]["expense_ids"]:
        row = await repo.get(raw_transactions, id=raw_id)
        if await exact_reimbursement_accrual(repo, transfer, row):
            candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None


async def eligible_purchases(repo, transfer):
    raw = raw_transactions.c
    candidates = await repo.rows(
        raw_transactions,
        raw.ingested_live,
        raw.review_status == "confirmed",
        raw.account_from_id == transfer["account_to_id"],
        raw.outcome_minor == transfer["income_minor"],
        raw.tx_date.between(transfer["tx_date"] - MATCH_WINDOW, transfer["tx_date"]),
        ~raw.is_hold,
        ~raw.is_deleted,
        ~raw.missing_in_latest_sync,
        order_by=(raw.tx_date.desc(), raw.zenmoney_tx_id),
    )
    return [item for item in candidates if await exact_reimbursement_accrual(repo, transfer, item)]


async def same_day_card_return_expense(repo, transfer):
    raw = raw_transactions.c
    candidates = await repo.rows(
        raw_transactions,
        raw.ingested_live,
        raw.tx_type.in_(("expense", "transfer")),
        raw.account_from_id == transfer["account_to_id"],
        raw.outcome_minor == transfer["income_minor"],
        raw.tx_date.between(transfer["tx_date"] - timedelta(days=1), transfer["tx_date"]),
        raw.review_status.in_(("pending_review", "confirmed")),
        ~raw.is_deleted,
        ~raw.missing_in_latest_sync,
    )
    # Without a recorded deferral, only an unambiguous pair across adjacent days is safe.
    if len(candidates) != 1:
        return None
    expense = candidates[0]
    if await exact_reimbursement_accrual(repo, transfer, expense):
        return expense
    return None


async def exact_card_return_expense(repo, transfer):
    if (
        transfer["tx_type"] != "transfer"
        or transfer["is_hold"]
        or transfer["is_deleted"]
        or transfer["missing_in_latest_sync"]
        or transfer["account_to_id"] == transfer["account_from_id"]
        or not transfer["outcome_minor"] == transfer["income_minor"] > 0
    ):
        return None
    deferred = await deferred_card_return(repo, transfer)
    expense = (
        await confirmed_deferred_expense(repo, transfer, deferred)
        if deferred is not None
        else await same_day_card_return_expense(repo, transfer)
    )
    if expense is None or expense["is_hold"]:
        return None

    claimed, _ = await recorded_reimbursements(repo)
    claimed |= await observed_transfer_ids(repo)
    if transfer["id"] in claimed:
        return None
    if not await account_roles(repo, transfer["account_from_id"]) & {"gateway", "sinking_funds"}:
        return None
    if "daily_card" not in await account_roles(repo, transfer["account_to_id"]):
        return None
    dismissed = await repo.rows(audit_log, audit_log.c.action == "dismiss_unexpected_transfer")
    claimed.update(int(event["entity_id"]) for event in dismissed)
    raw = raw_transactions.c
    binding = account_role_bindings.c
    competitor = await repo.session.scalar(
        select(raw.id)
        .where(
            raw.id.not_in(claimed | {transfer["id"]}),
            raw.ingested_live,
            raw.review_status == "ignored",
            raw.tx_type == "transfer",
            raw.tx_date.between(expense["tx_date"], expense["tx_date"] + MATCH_WINDOW),
            raw.account_from_id.in_(
                select(binding.account_id).where(binding.role.in_(("gateway", "sinking_funds")))
            ),
            raw.account_from_id != raw.account_to_id,
            raw.account_to_id == transfer["account_to_id"],
            raw.outcome_minor == transfer["income_minor"],
            raw.income_minor == transfer["income_minor"],
            ~raw.is_hold,
            ~raw.is_deleted,
            ~raw.missing_in_latest_sync,
        )
        .limit(1)
    )
    return expense if competitor is None else None


async def post_settlement(
    repo,
    row,
    *,
    key: str,
    plan_id: int | None = None,
    maximum_minor: int | None = None,
    planned_amount_minor: int | None = None,
    actor: str = "user",
    actor_name: str | None = None,
    actor_user_id: int | None = None,
    expense_raw_tx_id: int | None = None,
    exact_expense_match: bool = False,
    previous_minor: int | None = None,
) -> int:
    if (
        row["tx_type"] != "transfer"
        or row["is_hold"]
        or row["is_deleted"]
        or row["missing_in_latest_sync"]
        or row["account_from_id"] == row["account_to_id"]
    ):
        raise ValueError("A settled transfer is required")
    baseline = await read_baseline(repo)
    if baseline and (
        baseline_boundary(baseline).excludes(row)
        or await repo.session.scalar(select(pre_baseline_decision(str(row["id"]))))
    ):
        raise ValueError("Перевод был до точки отсчёта бюджета")
    reimbursement_netted = False
    reverse = False
    if plan_id is None:
        from_roles = await account_roles(repo, row["account_from_id"])
        to_roles = await account_roles(repo, row["account_to_id"])
        settlement_roles = {"gateway", "sinking_funds"}
        reverse = "daily_card" in from_roles and bool(to_roles & settlement_roles)
        if not reverse and not (from_roles & settlement_roles and "daily_card" in to_roles):
            raise ValueError("Перевод должен быть между Повседневной картой и Шлюзом или Фондами")
    else:
        plan = await repo.get(allocation_plans, id=plan_id)
        if plan is None or plan["status"] not in {"applied", "modified_and_applied"}:
            raise ValueError("Transfer does not match the applied plan reimbursement")
        reference = row["outcome_minor"] if planned_amount_minor is None else planned_amount_minor
        movement = next(
            (
                item
                for item in plan["transfer_summary"]["transfers"]
                if item["account_from_id"] == row["account_from_id"]
                and item["account_to_id"] == row["account_to_id"]
                and item["amount_minor"] == reference
                and row["outcome_minor"] == row["income_minor"]
                and item.get("reimbursement_minor") == maximum_minor
            ),
            None,
        )
        if maximum_minor is None or maximum_minor <= 0 or movement is None:
            raise ValueError("Transfer does not match the applied plan reimbursement")
        reimbursement_netted = bool(movement.get("reimbursement_netted"))
        if planned_amount_minor is not None:
            difference = row["outcome_minor"] - reference
            coverage = maximum_minor + (-difference if reimbursement_netted else difference)
            maximum_minor = max(0, min(maximum_minor, coverage))
    existing = await existing_action(repo, key)
    if existing:
        if existing["action"] != "confirm_reimbursement" or existing["entity_id"] != str(row["id"]):
            raise ValueError("Idempotency key is in use for a different action")
        return int(existing["after_state"]["settled_minor"])
    prior = await repo.rows(
        audit_log,
        audit_log.c.entity_type == "raw_transaction",
        audit_log.c.entity_id == str(row["id"]),
        audit_log.c.action == "confirm_reimbursement",
    )
    used = sum(item["after_state"]["settled_minor"] for item in prior)
    continuing = previous_minor is not None and plan_id is None and actor == "user"
    if continuing and (
        used != previous_minor
        or any(
            not item["after_state"].get("partial")
            or any(
                item["after_state"].get(field) != row[field]
                for field in ("account_from_id", "account_to_id")
            )
            for item in prior
        )
    ):
        raise ValueError("Зачёт изменился, обновите план")
    if (
        prior
        and not continuing
        and (plan_id is None or any(item["after_state"].get("plan_id") for item in prior))
    ):
        return 0
    applicable = (
        maximum_minor
        if reimbursement_netted and maximum_minor is not None
        else min(row["outcome_minor"], row["income_minor"])
    )
    if continuing:
        applicable = max(0, applicable - used)
    pending = (
        await net_reimbursement(repo)
        if not exact_expense_match and (not prior or continuing)
        else 0
    )
    if plan_id is None and not prior and row["id"] in await observed_transfer_ids(repo):
        return 0
    amount = max(0, min(applicable, -pending if reverse else pending))
    if expense_raw_tx_id is not None and not exact_expense_match:
        if (
            reverse
            or prior
            or plan_id
            or maximum_minor is not None
            or not any(
                candidate["id"] == expense_raw_tx_id
                for candidate in await eligible_purchases(repo, row)
            )
        ):
            raise ValueError("Покупка изменилась или уже возмещена")
        amount = applicable
    elif exact_expense_match:
        if (
            plan_id is not None
            or reverse
            or expense_raw_tx_id is None
            or (maximum_minor is not None and maximum_minor < applicable)
        ):
            raise ValueError("A standalone transfer and matching expense are required")
        expense = await exact_card_return_expense(repo, row)
        if expense is None or expense["id"] != expense_raw_tx_id:
            return 0
        amount = min(applicable, expense["outcome_minor"])
    elif (
        plan_id is None
        and actor == "user"
        and not reverse
        and pending < applicable
        and (maximum_minor is None or maximum_minor >= applicable)
        and (expense := await exact_card_return_expense(repo, row))
    ):
        expense_raw_tx_id = expense["id"]
        amount = min(applicable, expense["outcome_minor"])
    if maximum_minor is not None:
        amount = min(amount, maximum_minor)
    if not amount and plan_id is None:
        return 0
    audit_id = await audit(
        repo,
        actor=actor,
        entity_type="raw_transaction",
        entity_id=row["id"],
        action="confirm_reimbursement",
        after={
            "settled_minor": amount,
            **(
                {"partial": True}
                if plan_id is None and maximum_minor is not None and 0 < amount < applicable
                else {}
            ),
            **({"direction": "card_to_gateway"} if reverse else {}),
            "plan_id": plan_id,
            "account_from_id": row["account_from_id"],
            "account_to_id": row["account_to_id"],
            "reimbursement_netted": reimbursement_netted,
            "transfer_amount_minor": row["outcome_minor"],
            **({"expense_raw_tx_id": expense_raw_tx_id} if expense_raw_tx_id is not None else {}),
            **decision_actor(actor_name, actor_user_id),
        },
        key=key,
    )
    if amount:
        await write_postings(
            repo,
            (
                Posting(
                    "adjustment",
                    amount,
                    projection_entry_type="reimbursement_settled",
                    note="card_to_gateway",
                )
                if reverse
                else Posting("reimbursement_settled", -amount),
            ),
            audit_id=audit_id,
            day=row["tx_date"],
            raw_tx_id=row["id"],
            plan_id=plan_id,
        )
    return amount


class ReviewService:
    def __init__(self, db) -> None:
        self.db = db

    async def already_classified(self, raw_tx_id: int) -> AlreadyClassifiedError | None:
        async with self.db.transaction() as repo:
            row = await repo.get(raw_transactions, id=raw_tx_id)
            if row and not row["is_deleted"] and row["review_status"] != "pending_review":
                return await classification_result(repo, raw_tx_id)
        return None

    async def confirm(
        self,
        raw_tx_id: int,
        parts: Mapping[int, int],
        *,
        idempotency_key: str,
        action: str = "expense",
        user_note: str | None = None,
        expected_revision: int | None = None,
        goal_parts: Mapping[int, int] | None = None,
        require_pending: bool = False,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> bool:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if not require_pending and await existing_action(repo, idempotency_key):
                return False
            row = await load_raw(
                repo,
                raw_tx_id,
                expected_revision=expected_revision,
                for_update=True,
                require_pending=require_pending,
            )
            if require_pending and await existing_action(repo, idempotency_key):
                return False
            await classify_confirmed(
                repo,
                row,
                parts,
                key=idempotency_key,
                action=action,
                note=user_note,
                actor="user",
                goal_parts=goal_parts,
                actor_name=actor_name,
                actor_user_id=actor_user_id,
            )
            return True

    async def undo_last(self, raw_id: int, decision_id: int, actor_user_id: int) -> None:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            row = await load_raw(repo, raw_id, for_update=True)
            log = audit_log.c
            decision = await repo.get(audit_log, id=decision_id)
            latest = await repo.session.scalar(
                select(func.max(log.id)).where(
                    log.actor == "user",
                    log.entity_type == "raw_transaction",
                    log.action.in_(
                        ("expense", "refund", "income", "ignore", "passive_income", "undo_review")
                    ),
                    log.after_state["actor_user_id"].astext == str(actor_user_id),
                )
            )
            if (
                not decision
                or latest != decision_id
                or decision["entity_id"] != str(raw_id)
                or decision["action"] not in ("expense", "refund", "ignore")
                or (decision["before_state"] or {}).get("review_status") != "pending_review"
                or row["review_status"] != decision["after_state"]["review_status"]
                or row["missing_in_latest_sync"]
                or not row["ingested_live"]
            ):
                raise ValueError("Решение изменилось. Откройте /last заново")
            month = month_of(row["tx_date"])
            period = await repo.get(budget_periods, year_month=month)
            entries = await active_postings(repo, raw_id)
            later = await repo.session.scalar(
                select(log.id)
                .where(
                    log.id > decision_id,
                    or_(
                        and_(log.entity_type == "raw_transaction", log.entity_id == str(raw_id)),
                        log.action.in_(
                            ("apply_plan", "confirm_reimbursement", "record_cross_account_advance")
                        ),
                    ),
                )
                .limit(1)
            )
            if (
                later
                or (period and period["status"] != "open")
                or any(item["audit_log_id"] != decision_id for item in entries)
            ):
                raise ValueError("После решения изменился бюджет. Исправьте категорию через /last")
            await ensure_states(repo, [month])
            change = await audit(
                repo,
                actor="user",
                entity_type="raw_transaction",
                entity_id=raw_id,
                action="undo_review",
                before={"decision_id": decision_id},
                after={"actor_user_id": actor_user_id, "review_status": "pending_review"},
                key=f"undo-review:{decision_id}",
            )
            await write_postings(
                repo,
                tuple(reverse_posting(item["id"], as_posting(item)) for item in entries),
                audit_id=change,
                day=row["tx_date"],
                raw_tx_id=raw_id,
            )
            await repo.update(
                raw_transactions,
                raw_transactions.c.id == raw_id,
                review_status="pending_review",
                income_source_id=decision["before_state"].get("income_source_id"),
            )

    async def confirm_scheduled_expense(
        self,
        raw_tx_id: int,
        expense_id: int,
        *,
        idempotency_key: str,
        expected_revision: int | None = None,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> str:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            row = await load_raw(
                repo, raw_tx_id, expected_revision=expected_revision, require_pending=True
            )
            roles = await account_roles(repo, row["account_from_id"])
            matching = [
                event
                for event in await expense_matches(repo, row)
                if expense_button_id(event) == expense_id
            ]
            if len(matching) != 1 or not roles - {"ignored"}:
                raise ValueError("Разовый расход изменился или уже отмечен оплаченным")
            (event,) = matching
            event_key = event["event_key"]
            month = month_of(row["tx_date"])
            release = await expense_release_postings(repo, event_key)
            await ensure_states(repo, [month])
            audit_id = await audit(
                repo,
                actor="user",
                entity_type="raw_transaction",
                entity_id=raw_tx_id,
                action=CONFIRM_EXPENSE,
                before={"review_status": "pending_review", "is_paid": False},
                after={
                    "review_status": "confirmed",
                    "is_paid": True,
                    "event_key": event_key,
                    "event_title": event["title"],
                    "amount_minor": row["outcome_minor"],
                    "released_minor": -sum(item.amount_minor for item in release),
                    **decision_actor(actor_name, actor_user_id),
                },
                key=idempotency_key,
            )
            reimbursement = (
                (Posting("reimbursement_accrued", row["outcome_minor"], year_month=month),)
                if "daily_card" in roles
                else ()
            )
            await write_postings(
                repo,
                (*release, *reimbursement),
                audit_id=audit_id,
                day=row["tx_date"],
                raw_tx_id=raw_tx_id,
            )
            await repo.update(
                timeline_overrides, timeline_overrides.c.event_key == event_key, is_paid=True
            )
            await repo.update(
                raw_transactions, raw_transactions.c.id == raw_tx_id, review_status="confirmed"
            )
            await _event(repo, row, {}, CONFIRM_EXPENSE, event_key)
            return event["title"]

    async def confirm_income(
        self,
        raw_tx_id: int,
        *,
        idempotency_key: str,
        income_source_id: int | None = None,
        expected_revision: int | None = None,
        require_pending: bool = False,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> bool:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if not require_pending and await existing_action(repo, idempotency_key):
                return False
            row = await load_raw(
                repo,
                raw_tx_id,
                expected_revision=expected_revision,
                for_update=True,
                require_pending=require_pending,
            )
            if require_pending and await existing_action(repo, idempotency_key):
                return False
            if income_source_id is not None and not await repo.get(
                income_sources, id=income_source_id, is_active=True
            ):
                raise ValueError("Income source must be active")
            await classify_confirmed(
                repo,
                row,
                {},
                key=idempotency_key,
                action="income",
                actor="user",
                income_source_id=income_source_id,
                actor_name=actor_name,
                actor_user_id=actor_user_id,
            )
            return True

    async def confirm_reimbursement(
        self,
        raw_tx_id: int,
        *,
        idempotency_key: str,
        expected_revision: int | None = None,
        require_pending: bool = False,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> int:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            row = await load_raw(
                repo,
                raw_tx_id,
                expected_revision=expected_revision,
                for_update=True,
                require_pending=require_pending,
            )
            await ensure_states(repo, [month_of(row["tx_date"])])
            if require_pending and not await existing_action(repo, idempotency_key):
                await classify_confirmed(
                    repo,
                    row,
                    {},
                    key=f"{idempotency_key}:transfer",
                    action="ignore",
                    actor="user",
                    actor_name=actor_name,
                    actor_user_id=actor_user_id,
                )
            return await post_settlement(
                repo,
                row,
                key=idempotency_key,
                actor_name=actor_name,
                actor_user_id=actor_user_id,
            )


async def classify_confirmed(
    repo,
    row,
    parts: Mapping[int, int],
    *,
    key: str,
    action: str,
    actor: str,
    note: str | None = None,
    income_source_id: int | None = None,
    goal_parts: Mapping[int, int] | None = None,
    require_pending: bool = False,
    actor_name: str | None = None,
    actor_user_id: int | None = None,
) -> None:
    if require_pending:
        await repo.lock_sync()
        row = await load_raw(repo, row["id"], require_pending=True)
        if await existing_action(repo, key):
            return
    if row["review_status"] == "ignored" and await repo.session.scalar(
        select(pre_baseline_decision(str(row["id"])))
    ):
        raise ValueError("Операция была до точки отсчёта бюджета")
    if row["review_status"] == "confirmed" and await linked_expense(repo, row["id"]):
        raise ValueError("Операция уже привязана к разовому расходу")
    if action not in ("expense", "refund", "ignore", "income", "passive_income"):
        raise ValueError("Unsupported confirmation action")
    if action == "expense" and row["tx_type"] not in ("expense", "transfer"):
        raise ValueError("An expense side is required")
    if action in ("refund", "income", "passive_income"):
        external_transfer = (
            row["tx_type"] == "transfer"
            and not (await account_roles(repo, row["account_from_id"]) - {"ignored"})
            and bool(await account_roles(repo, row["account_to_id"]) - {"ignored"})
        )
        if row["income_minor"] <= 0 or row["tx_type"] != "income" and not external_transfer:
            raise ValueError("An income operation is required")
    if action in ("income", "passive_income") and row["is_hold"]:
        raise ValueError("Income is not settled")
    goal_parts = goal_parts or {}
    amounts = (*parts.values(), *goal_parts.values())
    if action in ("refund", "expense"):
        amount = row["income_minor"] if action == "refund" else row["outcome_minor"]
        if not amounts or any(type(x) is not int or x <= 0 for x in amounts):
            raise ValueError("Every part must be positive whole minor units")
        if sum(amounts) != amount:
            raise ValueError("Parts must sum exactly to the transaction amount")
    elif amounts:
        raise ValueError("This action cannot allocate parts to envelopes or goals")

    month = month_of(row["tx_date"])
    previous = await active_postings(repo, row["id"])
    reversible = [
        entry
        for entry in previous
        if entry["allocation_plan_id"] is None
        and (entry["projection_entry_type"] or entry["entry_type"]) != "reimbursement_settled"
    ]
    if row["income_minor"] > 0:
        plans = await repo.rows(
            allocation_plans,
            allocation_plans.c.status.in_(("applied", "modified_and_applied")),
            allocation_plans.c.trigger_raw_tx_ids.contains([row["id"]]),
        )
        if plans:
            raise ValueError("Income has been used in an applied plan")
    periods = {month, *(entry["year_month"] for entry in reversible)}
    closed = await lock_reconciliation_periods(repo, periods)
    source = row["account_to_id"] if action == "refund" else row["account_from_id"]
    source_roles = await account_roles(repo, source) if amounts else set()
    is_daily_card = "daily_card" in source_roles
    reimbursable = set()
    gateway_paid_daily = set()
    for envelope_id in sorted(parts):
        envelope = await repo.get(envelopes, id=envelope_id, is_active=True)
        if envelope is None:
            raise ValueError("Unknown or inactive expense envelope")
        if is_reimbursable_envelope(envelope["layer"], envelope["account_role"]):
            reimbursable.add(envelope_id)
        if (
            not is_daily_card
            and source_roles & {"gateway", "sinking_funds"}
            and envelope["account_role"] == "daily_card"
        ):
            gateway_paid_daily.add(envelope_id)
    for goal_id in sorted(goal_parts):
        goal = await repo.get(one_off_goals, id=goal_id)
        if goal is None or goal["status"] not in {"active", "funded"}:
            raise ValueError("Разовая цель закрыта или недоступна")

    reversals = [reverse_posting(entry["id"], as_posting(entry)) for entry in reversible]
    new_postings = (
        spend_postings(
            parts,
            reimbursable,
            is_daily_card=is_daily_card,
            gateway_paid_daily_ids=gateway_paid_daily,
            is_refund=action == "refund",
            year_month=month,
            goal_parts=goal_parts,
        )
        if amounts
        else ()
    )
    if action == "passive_income" and row["income_minor"]:
        new_postings = (Posting("passive_income", row["income_minor"], year_month=month),)
    status = "ignored" if action == "ignore" else "confirmed"
    if actor != "user":
        status = "auto_processed"
    elif len(amounts) > 1:
        status = "split"
    audit_id = await audit(
        repo,
        actor=actor,
        entity_type="raw_transaction",
        entity_id=row["id"],
        action=action,
        before={
            "review_status": row["review_status"],
            "income_source_id": row["income_source_id"],
        },
        after={
            "review_status": status,
            "income_source_id": income_source_id,
            "parts": {str(k): v for k, v in parts.items()},
            **({"goal_parts": {str(k): v for k, v in goal_parts.items()}} if goal_parts else {}),
            "closed_periods_checked": list(closed) if reversals or new_postings else [],
            **decision_actor(actor_name, actor_user_id),
        },
        reason=note,
        key=key,
    )
    await write_postings(
        repo,
        (*reversals, *new_postings),
        audit_id=audit_id,
        day=row["tx_date"],
        raw_tx_id=row["id"],
        reversal_dates={
            entry["id"]: entry["effective_date"] or row["tx_date"] for entry in reversible
        },
    )
    if reversals or new_postings:
        await reconcile_closed_months(repo, closed, cause_audit_id=audit_id, actor=actor)
    await repo.update(
        raw_transactions,
        raw_transactions.c.id == row["id"],
        review_status=status,
        income_source_id=income_source_id,
    )
    category_parts = {} if goal_parts else parts
    await _event(repo, row, category_parts, action, note)
    if action == "expense":
        await _learn(repo, row, category_parts, actor)
