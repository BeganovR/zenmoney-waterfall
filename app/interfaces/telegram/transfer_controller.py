from collections.abc import Sequence

from sqlalchemy import select

from app.application.transfer_controller import ControllerAlert
from app.infrastructure.db.models import telegram_messages
from app.infrastructure.db.uow import Database
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.formatting import HtmlText, clean, money, short_day
from app.interfaces.telegram.transport import Button, Keyboard, MessageGone, MessageUnchanged

CONTROLLER_FLOW = "transfer_controller"
CONTROLLER_SYNC = "ctrl:sync"
_CONTROLLER_KIND = "review_card"
_CLOSED_FLOW = "transfer_controller_closed"


def controller_card(alert: ControllerAlert) -> tuple[HtmlText, Keyboard]:
    route = f"{clean(alert.origin)} → {clean(alert.destination)}"
    check = (Button("🔄 Проверить сейчас", f"ctrl:check:{alert.id}"),)
    if alert.kind == "mismatch":
        assert alert.plan_id is not None and alert.expected_minor is not None
        assert alert.actual_minor is not None
        expected = money(alert.expected_minor)
        actual = money(alert.actual_minor)
        delta = money(alert.actual_minor - alert.expected_minor, signed=True)
        icon, title = "⚠️", f"Сумма перевода отличается · план №{alert.plan_id}"
        body = f"По плану: {route} · {expected}\nПереведено: {actual} · разница {delta}"
        keyboard = (
            (Button("🔄 Проверить ещё раз", f"ctrl:check:{alert.id}"),),
            (Button("⚖️ Учесть сумму из банка", f"ctrl:accept:{alert.id}"),),
        )
    elif alert.kind == "missing":
        assert alert.plan_id is not None and alert.expected_minor is not None
        icon, title = "⏳", f"Перевод по плану №{alert.plan_id} пока не виден в Zenmoney"
        body = (
            f"{route} · {money(alert.expected_minor)}\n"
            "Если перевод уже сделан, обновите данные в Zenmoney и проверьте снова."
        )
        keyboard = (check,)
    else:
        assert alert.kind == "unexpected" and alert.actual_minor is not None
        icon, title = "", f"Перевод между счетами · {money(alert.actual_minor)}"
        body = f"{route} · {short_day(alert.day)}\n\n"
        keyboard = ()
        if alert.can_settle and alert.direction == "card_to_gateway":
            body += f"На Шлюз осталось вернуть {money(alert.pending_minor)}."
            keyboard = ((Button("✓ Зачесть возврат на Шлюз", f"ctrl:settle:{alert.id}"),),)
        elif alert.can_settle:
            body += (
                "Зачесть перевод как возврат на карту? "
                f"К возврату осталось {money(alert.pending_minor)}."
            )
            label = (
                f"✓ Зачесть {money(alert.pending_minor)} как возврат"
                if alert.pending_minor < alert.actual_minor
                else "✓ Да, это возврат на карту"
            )
            keyboard = ((Button(label, f"ctrl:settle:{alert.id}"),),)
        else:
            body += "На бюджет этот перевод не влияет."
        keyboard += (
            (Button("Скрыть, но проверять дальше", f"ctrl:hide:{alert.id}"),),
            (Button("Это не возмещение", f"ctrl:dismiss:{alert.id}"),),
        )
    prefix = (("icon", icon + " "),) if icon else ()
    return HtmlText((*prefix, ("b", title), ("", "\n" + body))), keyboard


class TransferControllerUI:
    def __init__(self, db: Database, client: LoggedTelegram):
        self.db = db
        self.client = client

    async def publish(self, chat: int, alerts: Sequence[ControllerAlert]) -> bool:
        messages = telegram_messages
        payload = messages.c.raw_payload
        query = (
            select(messages.c.telegram_message_id, payload)
            .where(
                messages.c.chat_id == chat,
                messages.c.message_type == _CONTROLLER_KIND,
                messages.c.telegram_message_id.is_not(None),
                payload["context"]["flow"].astext.in_((CONTROLLER_FLOW, _CLOSED_FLOW)),
                payload["delivery"].astext.in_(("confirmed", "removed")),
            )
            .distinct(messages.c.telegram_message_id)
            .order_by(messages.c.telegram_message_id, messages.c.id.desc())
        )
        async with self.db.transaction() as repo:
            sent = (await repo.session.execute(query)).all()

        active = {_delivery_key(alert): alert for alert in alerts}
        known = set()
        changed = False
        for message_id, delivery in sent:
            context = delivery["context"]
            delivery_key = context.get("delivery_key", str(context["alert_id"]))
            if delivery["delivery"] == "removed" or context["flow"] == _CLOSED_FLOW:
                if active.get(delivery_key) and active[delivery_key].id == context["alert_id"]:
                    known.add(delivery_key)
                continue
            alert = active.get(delivery_key)
            if alert is None or delivery_key in known:
                metadata = {
                    "kind": _CONTROLLER_KIND,
                    "context": {**context, "flow": _CLOSED_FLOW},
                }
                if not await self.client.remove(chat, message_id, **metadata):
                    try:
                        await self.client.edit(chat, message_id, "✓ Сверка завершена", **metadata)
                    except (MessageGone, MessageUnchanged):
                        pass
                changed = True
                continue
            known.add(delivery_key)
            text, keyboard = controller_card(alert)
            request, _, _ = self.client.presentation(text, keyboard)
            if request != delivery["request"]:
                try:
                    await self.client.edit(chat, message_id, text, keyboard, **_metadata(alert))
                except MessageUnchanged:
                    pass
                except MessageGone:
                    await self.client.mark_removed(chat, message_id, **_metadata(alert))
                changed = True
        for alert in (item for key, item in active.items() if key not in known):
            text, keyboard = controller_card(alert)
            await self.client.send(chat, text, keyboard, **_metadata(alert))
            changed = True
        return changed


def _delivery_key(alert: ControllerAlert) -> str:
    if alert.kind == "mismatch" and alert.plan_id is not None and alert.tx_id is not None:
        return f"mismatch:{alert.plan_id}:{alert.tx_id}"
    return str(alert.id)


def _metadata(alert: ControllerAlert) -> dict:
    return {
        "kind": _CONTROLLER_KIND,
        "raw_tx_id": alert.tx_id,
        "plan_id": alert.plan_id,
        "context": {
            "flow": CONTROLLER_FLOW,
            "alert_id": alert.id,
            "delivery_key": _delivery_key(alert),
        },
    }
