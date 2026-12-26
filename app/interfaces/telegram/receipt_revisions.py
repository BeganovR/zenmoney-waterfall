from collections.abc import Mapping

from sqlalchemy import String, cast, exists, select

from app.application.review_queries import (
    RECEIPT_REVISION_ACK_ACTION,
    pending_receipt_revision,
    receipt_revision,
)
from app.infrastructure.db.models import audit_log, telegram_messages
from app.infrastructure.db.uow import Database
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.formatting import HtmlText, html_heading, money
from app.interfaces.telegram.transport import Button

RECEIPT_REVISION_FLOW = "receipt_revision"


def revision_card(revision: Mapping, *, acknowledged: bool = False) -> HtmlText:
    before, after = revision["before_state"], revision["after_state"]
    lines = [f"Операция №{revision['entity_id']}"]
    if after["plan_ids"]:
        lines.append("Водопад · " + ", ".join(f"№{plan}" for plan in after["plan_ids"]))
    lines.extend(
        (f"Было · {money(before['income_minor'])}", f"Стало · {money(after['income_minor'])}")
    )
    if before["date"] != after["date"]:
        lines.append(f"Дата · {before['date']} → {after['date']}")
    if after["is_deleted"]:
        lines.append("Удалено в Zenmoney")
    elif after["is_hold"]:
        lines.append("Поступление снова на холде")
    lines.append("✓ Расхождение просмотрено" if acknowledged else "Сверьте план с выпиской")
    return html_heading("Изменился доход из плана", "\n".join(lines))


class ReceiptRevisionUI:
    def __init__(self, db: Database, client: LoggedTelegram, *, cleanup: bool = True):
        self.db = db
        self.client = client
        self.cleanup = cleanup

    async def publish(self, chat: int) -> bool:
        payload = telegram_messages.c.raw_payload
        sent = exists(
            select(1)
            .where(
                telegram_messages.c.chat_id == chat,
                telegram_messages.c.direction == "outbound",
                telegram_messages.c.telegram_message_id.is_not(None),
                payload["delivery"].astext == "confirmed",
                payload["context"]["flow"].astext == RECEIPT_REVISION_FLOW,
                payload["context"]["revision_id"].astext == cast(audit_log.c.id, String),
            )
            .correlate(audit_log)
        )
        query = (
            select(audit_log)
            .where(pending_receipt_revision(), ~sent)
            .order_by(audit_log.c.id)
            .limit(10)
        )
        async with self.db.transaction() as repo:
            result = await repo.session.execute(query)
            revisions = result.mappings().all()
        for revision in revisions:
            plans = revision["after_state"]["plan_ids"]
            await self.client.send(
                chat,
                revision_card(revision),
                ((Button("✓ Просмотрено", f"rr:{revision['id']}"),),),
                kind="review_card",
                raw_tx_id=int(revision["entity_id"]),
                plan_id=min(plans, default=None),
                context={"flow": RECEIPT_REVISION_FLOW, "revision_id": revision["id"]},
            )
        return bool(revisions)

    async def acknowledge(self, chat: int, message: int, revision_id: int, source: Mapping) -> None:
        context = source["raw_payload"].get("context", {})
        raw_tx_id = source["related_raw_tx_id"]
        plan_id = source["related_plan_id"]
        if (
            context.get("flow") != RECEIPT_REVISION_FLOW
            or context.get("revision_id") != revision_id
        ):
            raise ValueError("Кнопка устарела")
        query = select(audit_log).where(
            receipt_revision(),
            audit_log.c.id == revision_id,
            audit_log.c.entity_id == str(raw_tx_id),
        )
        async with self.db.transaction() as repo:
            result = await repo.session.execute(query)
            revision = result.mappings().one_or_none()
            if revision is None or plan_id != min(
                revision["after_state"]["plan_ids"], default=None
            ):
                raise ValueError("Кнопка устарела")
            await repo.ensure(
                audit_log,
                conflict=("idempotency_key",),
                idempotency_key=f"receipt-revision-ack:{revision_id}",
                actor="user",
                entity_type="receipt_revision",
                entity_id=str(revision_id),
                action=RECEIPT_REVISION_ACK_ACTION,
                after_state={
                    "raw_tx_id": raw_tx_id,
                    "plan_ids": revision["after_state"]["plan_ids"],
                },
            )
        await self.client.finish(
            chat,
            message,
            revision_card(revision, acknowledged=True),
            cleanup=self.cleanup,
            kind="review_card",
            raw_tx_id=raw_tx_id,
            plan_id=plan_id,
            context={**context, "flow": "receipt_revision_done"},
        )
