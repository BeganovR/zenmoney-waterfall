from decimal import Decimal

from sqlalchemy import and_, func, select

from app.application.ledger_store import account_roles, audit, existing_action, month_of
from app.application.review_service import classify_confirmed
from app.domain.classifier import (
    ClassificationPipeline,
    HistoryExample,
    MerchantRule,
    Prediction,
    TransactionFacts,
    requires_manual_merchant,
)
from app.infrastructure.db.models import (
    classification_events,
    envelope_period_state,
    envelopes,
    merchant_rules,
    raw_transactions,
)


async def transaction_facts(repo, row) -> TransactionFacts:
    return TransactionFacts(
        tx_type=row["tx_type"],
        tx_date=row["tx_date"],
        amount_minor=max(row["outcome_minor"], row["income_minor"]),
        payee=row["payee"],
        comment=row["comment"],
        account_from_id=row["account_from_id"],
        account_to_id=row["account_to_id"],
        from_roles=await account_roles(repo, row["account_from_id"]),
        to_roles=await account_roles(repo, row["account_to_id"]),
        zenmoney_category=row["zenmoney_category"],
        merchant_id=row["merchant_id"],
        original_payee=row["raw_json"].get("originalPayee"),
    )


async def _historical_examples(repo, row, active_ids: set[int]) -> tuple[HistoryExample, ...]:
    if not row["payee_normalized"]:
        return ()
    latest_decisions = (
        select(classification_events)
        .where(classification_events.c.chosen_action != "prediction")
        .distinct(classification_events.c.raw_tx_id)
        .order_by(classification_events.c.raw_tx_id, classification_events.c.id.desc())
        .subquery()
    )
    query = (
        select(latest_decisions.c.chosen_envelope_id, raw_transactions.c.outcome_minor)
        .join(raw_transactions, raw_transactions.c.id == latest_decisions.c.raw_tx_id)
        .where(
            raw_transactions.c.id != row["id"],
            raw_transactions.c.tx_date <= row["tx_date"],
            raw_transactions.c.is_deleted.is_(False),
            raw_transactions.c.payee_normalized == row["payee_normalized"],
            latest_decisions.c.chosen_action == "expense",
            latest_decisions.c.chosen_envelope_id.in_(active_ids),
        )
        .order_by(raw_transactions.c.tx_date.desc(), raw_transactions.c.id)
        .limit(250)
    )
    return tuple(
        HistoryExample(envelope_id, row["payee_normalized"], amount)
        for envelope_id, amount in await repo.session.execute(query)
    )


async def predict_bill_by_amount(repo, row) -> Prediction | None:
    amount = row["outcome_minor"]
    if row["tx_type"] != "expense" or amount <= 0:
        return None
    definition = envelopes.c
    state = envelope_period_state.c
    plan = func.coalesce(state.plan_snapshot_minor, definition.monthly_plan_minor)
    remaining = plan - func.coalesce(state.spent_minor, 0)
    unpaid = remaining == amount
    query = (
        select(definition.id, unpaid.label("exact_remaining"))
        .select_from(envelopes)
        .outerjoin(
            envelope_period_state,
            and_(
                state.envelope_id == definition.id,
                state.year_month == month_of(row["tx_date"]),
            ),
        )
        .where(
            definition.is_active.is_(True),
            definition.layer == "mandatory",
            remaining >= amount,
            unpaid | (plan == amount * 2),
        )
        .order_by(unpaid.desc(), definition.priority, definition.id)
        .limit(4)
    )
    candidates = list(await repo.session.execute(query))
    if not candidates:
        return None
    first, exact = candidates[0]
    unique = len(candidates) == 1 or exact != candidates[1][1]
    return Prediction(
        first if unique else None,
        "bill_amount",
        (Decimal(".65") if exact else Decimal(".55")) if unique else Decimal(0),
        tuple(envelope_id for envelope_id, _ in candidates[int(unique) :][:3]),
        False,
        True,
    )


async def predict_operation(repo, row, suggested_id: int | None, *, key: str) -> None:
    active_ids = {
        item["id"] for item in await repo.rows(envelopes, envelopes.c.is_active.is_(True))
    }
    if suggested_id in active_ids:
        prediction = Prediction(suggested_id, "system", Decimal(1), (), False, False)
    else:
        configured = await repo.rows(merchant_rules, merchant_rules.c.is_active.is_(True))
        rules = (
            MerchantRule(
                id=rule["id"],
                pattern=rule["pattern"],
                match_type=rule["match_type"],
                target_envelope_id=rule["target_envelope_id"],
                action=rule["action"],
                min_amount_minor=rule["min_amount_minor"],
                max_amount_minor=rule["max_amount_minor"],
                min_day=rule["day_start"],
                max_day=rule["day_end"],
                auto_approve=rule["auto_approve"],
                never_auto_approve=rule["never_auto_approve"],
                confirmed_count=rule["confirmed_count"],
                override_count=rule["override_count"],
                priority=rule["priority"],
            )
            for rule in configured
            if rule["target_envelope_id"] in active_ids
        )
        prediction = ClassificationPipeline().predict(
            await transaction_facts(repo, row),
            rules,
            await _historical_examples(repo, row, active_ids),
            allow_auto=not requires_manual_merchant(
                row["merchant_id"], row["zenmoney_category"], row["raw_json"]
            ),
        )
        if prediction.envelope_id is None and prediction.source in {"none", "zenmoney"}:
            prediction = await predict_bill_by_amount(repo, row) or prediction
    await repo.insert(
        classification_events,
        raw_tx_id=row["id"],
        predicted_envelope_id=prediction.envelope_id,
        prediction_source=prediction.source,
        confidence=prediction.confidence,
        chosen_action="prediction",
    )
    await audit(
        repo,
        actor="system_sync",
        entity_type="raw_transaction",
        entity_id=row["id"],
        action="classify_operation",
        key=f"{key}:prediction",
        after={
            "suggested_envelope_id": prediction.envelope_id,
            "confidence": str(prediction.confidence),
            "alternatives": prediction.alternatives,
            "requires_llm": prediction.requires_llm,
        },
    )
    if prediction.auto_approve and prediction.envelope_id is not None and row["outcome_minor"] > 0:
        await classify_confirmed(
            repo,
            row,
            {prediction.envelope_id: row["outcome_minor"]},
            key=key,
            action="expense",
            actor="system_sync",
        )


class ClassificationService:
    def __init__(self, db) -> None:
        self.db = db

    async def set_auto_approval(self, rule_id: int, enabled: bool, *, idempotency_key: str) -> bool:
        async with self.db.transaction() as repo:
            await repo.lock_sync()
            if await existing_action(repo, idempotency_key):
                return False
            rule = await repo.get(merchant_rules, id=rule_id, is_active=True)
            if (
                rule is None
                or enabled
                and (rule["never_auto_approve"] or rule["confirmed_count"] < 2)
            ):
                raise ValueError("This rule does not support automatic approval")
            await repo.update(merchant_rules, merchant_rules.c.id == rule_id, auto_approve=enabled)
            await audit(
                repo,
                actor="user",
                entity_type="merchant_rule",
                entity_id=rule_id,
                action="set_auto_approval",
                before={"auto_approve": rule["auto_approve"]},
                after={"auto_approve": enabled},
                key=idempotency_key,
            )
            return True
