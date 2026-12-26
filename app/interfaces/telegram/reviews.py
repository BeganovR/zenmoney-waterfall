import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

from sqlalchemy import String, cast, func, select, true

from app.application.budget_commands import BudgetCommands
from app.application.budget_service import envelope_display_name
from app.application.classification_service import ClassificationService, predict_bill_by_amount
from app.application.ledger_store import account_roles, net_reimbursement
from app.application.review_queries import (
    pending_review_operation,
    tracked_account,
    tracked_operation,
)
from app.application.review_service import ReviewService
from app.application.scheduled_expenses import expense_button_id, expense_matches
from app.domain.classifier import normalize_payee, requires_manual_merchant
from app.domain.money import to_minor
from app.infrastructure.db.models import (
    accounts,
    audit_log,
    classification_events,
    envelopes,
    income_sources,
    ledger_entries,
    merchant_rules,
    one_off_goals,
    raw_transaction_revisions,
    raw_transactions,
    telegram_messages,
)
from app.interfaces.telegram.audit import LoggedTelegram
from app.interfaces.telegram.formatting import (
    _DAILY_NAMES,
    HtmlText,
    clean,
    clipped,
    html_heading,
    money,
    review_card,
    short_day,
)
from app.interfaces.telegram.transport import (
    Button,
    MessageGone,
    MessageUnchanged,
)

_ID = re.compile(r"[1-9][0-9]{0,18}\Z")
_AMOUNT = re.compile(r"[0-9][0-9 \u00a0\u202f]*(?:[,.][0-9]{1,2})?\Z")
_REVIEW_FLOWS = {
    "daily_offer",
    "review",
    "choose",
    "refund",
    "split",
    "income_source",
    "reimbursement",
}
_SHORT_CATEGORY_NAMES = {
    "taxi_carshare": "Такси/карш.",
    "pharmacy": "Аптека",
    "gifts_flowers": "Подарки/цветы",
    "travel": "Отпуск/поездки",
}


def _context(message):
    return message["raw_payload"].get("context", {})


def _review_assistant_card(message) -> bool:
    context = _context(message)
    return (
        message["message_type"] == "ai_reply"
        and context.get("flow") in ("ai_answer", "ai_error")
        and context.get("require_pending", True)
        and all(draft.get("kind") == "classification" for draft in context.get("drafts", ()))
    )


def identifier(value: str) -> int:
    if not _ID.fullmatch(value) or int(value) > 2**63 - 1:
        raise ValueError("Неверный номер")
    return int(value)


def decimal_amount(value: str) -> int:
    if not _AMOUNT.fullmatch(value.strip()):
        raise ValueError("Укажите сумму в рублях")
    return to_minor(re.sub(r"\s+", "", value).replace(",", "."))


def split_amounts[Target](
    prompt: str, names: Mapping[str, Target], *, minimum: int = 2
) -> dict[Target, int]:
    parts = {}
    for entry in prompt.splitlines():
        label, equals, value = entry.partition("=")
        if not equals or (key := normalize_payee(label)) not in names or names[key] in parts:
            raise ValueError("Укажите разные категории и суммы")
        parts[names[key]] = decimal_amount(value)
    if len(parts) < minimum:
        raise ValueError("Нужно минимум две категории")
    return parts


_REMAINDER = r"(?:(?:все|всё)\s+)?(?:остальное|остаток|остальные)"
_SPLIT_VALUE = r"\d+(?: \d{3})*(?:[,.]\d{1,2})?(?:\s*(?:₽|руб\.?|рублей|рубля|рубль))?"


_SPLIT_INTRO = re.compile(
    r"^(?:давай(?:те)?\s+)?(?:раздели(?:м|ть)?|разбей(?:те)?|разобь[её]м)\b", re.IGNORECASE
)


def _split_names(items):
    aliases = {}
    for eid, item in items.items():
        names = [
            item["name"],
            envelope_display_name(item["slug"], item["name"]),
            _DAILY_NAMES.get(item["slug"]),
        ]
        if item["slug"] == "household":
            names += ["быт", "дом", "бытом"]
        if item["slug"] == "groceries":
            names += ["продуктами", "продуктов"]
        if item["slug"] == "cafes":
            names += ["рестораны"]
        for name in filter(None, names):
            aliases.setdefault(normalize_payee(name), set()).add(eid)
    return aliases


def _requested_categories(content, items):
    aliases = _split_names(items)
    normalized = normalize_payee(content)
    return [
        name
        for eid, item in items.items()
        if (name := _DAILY_NAMES.get(item["slug"]))
        and any(
            eid in ids and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized)
            for alias, ids in aliases.items()
        )
    ]


def split_draft(content, items, previous, total):
    aliases = _split_names(items)
    changes = {}
    for line in re.split(r"[;\n]+|,(?!\d)", content):
        line = normalize_payee(line).strip(" .")
        if not line:
            continue
        prefix = re.fullmatch(rf"{_REMAINDER}\s+(?:(?:в|на)\s+)?(.+)", line)
        suffix = re.fullmatch(
            rf"(.+?)(?:\s*[:=–—]\s*|\s+-\s+|\s+)({_REMAINDER}|{_SPLIT_VALUE})", line
        )
        if prefix:
            label = prefix[1]
            amount = None
        elif suffix:
            label = suffix[1]
            amount = None
            if suffix[2][0].isdigit():
                amount = decimal_amount(re.match(r"^[\d ,.]+", suffix[2])[0])
                if amount <= 0:
                    raise ValueError("Суммы должны быть больше нуля.")
        else:
            raise ValueError("Напишите, например: Кафе 339, Быт 271, остальное продукты.")
        keys = aliases.get(label, set())
        if len(keys) != 1:
            raise ValueError(f"Уточните категорию «{clipped(label, 32)}».")
        eid = next(iter(keys))
        if eid in changes:
            raise ValueError("Укажите каждую категорию один раз.")
        changes[eid] = amount
    if not changes:
        raise ValueError("Укажите категории и суммы.")
    if len(changes) == 1 and previous:
        merged = {part["id"]: part["amount"] for part in previous if part["id"] in items}
        merged.update(changes)
        changes = merged
    if list(changes.values()).count(None) > 1:
        raise ValueError("Остаток можно отнести только в одну категорию.")
    left = total - sum(v for v in changes.values() if v is not None)
    if left < 0:
        raise ValueError(f"Суммы больше чека на {money(-left)}. Исправьте их.")
    if not left and None in changes.values():
        raise ValueError("Для остатка не осталось денег. Исправьте суммы.")
    return [
        {"id": eid, "amount": value, "minor": left if value is None else value}
        for eid, value in changes.items()
    ]


def _button(
    action: str,
    raw_id: int,
    label: str,
    arg: int | None = None,
    *,
    revision: int = 0,
) -> Button:
    return Button(clipped(label, 32), f"r:{action}:{raw_id}:{revision}:{arg or 0}")


def _category_label(item: Mapping) -> str:
    slug = item["slug"]
    title = _SHORT_CATEGORY_NAMES.get(slug) or _DAILY_NAMES.get(slug)
    title = title or envelope_display_name(slug, item["name"])
    return clipped(title, 14)


class ReviewUI:
    def __init__(self, db, client: LoggedTelegram, *, cleanup: bool):
        self.db = db
        self.client = client
        self.cleanup = cleanup
        self.review = ReviewService(db)
        self.classification = ClassificationService(db)
        self.deferred: dict[int, list[int]] = {}

    async def _read(self, raw_id: int):
        async with self.db.transaction() as repo:
            row = await repo.get(raw_transactions, id=raw_id)
            if row is None or row["is_deleted"]:
                raise ValueError("Операция недоступна")
            items = await repo.rows(
                envelopes,
                envelopes.c.is_active.is_(True),
                order_by=(envelopes.c.priority, envelopes.c.id),
            )
            prediction_query = (
                select(classification_events)
                .where(
                    classification_events.c.raw_tx_id == raw_id,
                    classification_events.c.chosen_action == "prediction",
                )
                .order_by(classification_events.c.id.desc())
                .limit(1)
            )
            latest = (await repo.session.execute(prediction_query)).mappings().one_or_none()
            predictions = await repo.rows(
                audit_log,
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.entity_id == str(raw_id),
                audit_log.c.action == "classify_operation",
                order_by=(audit_log.c.id.desc(),),
            )
            source = (await account_roles(repo, row["account_from_id"])) - {"ignored"}
            target = (await account_roles(repo, row["account_to_id"])) - {"ignored"}
            incoming = row["tx_type"] == "income" or (
                row["tx_type"] == "transfer" and row["income_minor"] > 0 and target and not source
            )
            account_id = row["account_to_id"] if incoming else row["account_from_id"]
            account = await repo.get(accounts, id=account_id) if account_id else None
            row = {
                **row,
                "account_title": account["title"] if account else None,
                "scheduled_expenses": (
                    await expense_matches(repo, row)
                    if row["review_status"] == "pending_review"
                    else []
                ),
                "bill_amount_prediction": (
                    await predict_bill_by_amount(repo, row)
                    if row["review_status"] == "pending_review"
                    and (
                        latest is None
                        or latest["prediction_source"] in {"none", "zenmoney", "bill_amount"}
                    )
                    else None
                ),
            }
            reimbursement = (
                row["tx_type"] == "transfer"
                and "sinking_funds" in source
                and "daily_card" in target
                and not row["is_hold"]
                and await net_reimbursement(repo) > 0
            )
            revision = await repo.session.scalar(
                select(func.max(raw_transaction_revisions.c.revision_no)).where(
                    raw_transaction_revisions.c.raw_tx_id == raw_id
                )
            )
        return (
            row,
            {item["id"]: item for item in items},
            latest,
            predictions,
            bool(incoming),
            reimbursement,
            revision or 0,
        )

    async def reimbursement_effect(self, raw_id: int) -> int:
        effect = func.coalesce(
            ledger_entries.c.projection_entry_type,
            ledger_entries.c.entry_type,
        )
        async with self.db.transaction() as repo:
            query = select(func.coalesce(func.sum(ledger_entries.c.amount_minor), 0)).where(
                ledger_entries.c.raw_tx_id == raw_id,
                effect.in_(("reimbursement_accrued", "reimbursement_settled")),
            )
            return int(await repo.session.scalar(query))

    async def reimbursement_confirmation(self, raw_id: int, before: int, caption: str) -> str:
        if await self.reimbursement_effect(raw_id) == before:
            return caption
        async with self.db.transaction() as repo:
            remaining = await net_reimbursement(repo)
        if remaining == 0:
            return f"{caption} · взаиморасчёт закрыт"
        target = "на карту" if remaining > 0 else "на Шлюз"
        return f"{caption} · вернуть {money(abs(remaining))} {target}"

    async def pending(self, chat: int) -> list[int]:
        async with self.db.transaction() as repo:
            query = (
                select(raw_transactions.c.id)
                .where(pending_review_operation())
                .order_by(
                    raw_transactions.c.tx_date,
                    raw_transactions.c.created_at,
                    raw_transactions.c.zenmoney_tx_id,
                )
            )
            return list(await repo.session.scalars(query))

    def _queue_order(self, chat: int, pending: list[int]) -> list[int]:
        deferred = self.deferred.get(chat, [])
        if not deferred:
            return pending
        pending_ids = set(pending)
        self.deferred[chat] = [raw_id for raw_id in deferred if raw_id in pending_ids]
        positions = {raw_id: index for index, raw_id in enumerate(self.deferred[chat])}
        return sorted(pending, key=lambda raw_id: positions.get(raw_id, -1))

    async def review_cards(self, chat: int):
        message = telegram_messages.c
        query = (
            select(
                telegram_messages,
                func.min(message.created_at)
                .over(partition_by=message.telegram_message_id)
                .label("first_sent"),
            )
            .distinct(message.telegram_message_id)
            .where(
                message.chat_id == chat,
                message.message_type.in_(("review_card", "ai_reply")),
                message.related_raw_tx_id.is_not(None),
                message.direction.in_(("outbound", "edited")),
                message.telegram_message_id.is_not(None),
                message.raw_payload["delivery"].astext.in_(("confirmed", "removed")),
            )
            .order_by(message.telegram_message_id, message.id.desc())
        )
        async with self.db.transaction() as repo:
            rows = (await repo.session.execute(query)).mappings().all()
        return [
            row
            for row in rows
            if not row["raw_payload"].get("removed")
            and (
                _context(row).get("flow") in _REVIEW_FLOWS
                or _context(row).get("queue_offer")
                or _review_assistant_card(row)
            )
        ]

    @staticmethod
    def _queue_card(row) -> bool:
        context = _context(row)
        return not context.get("reassign") and (
            context.get("queue") or context.get("flow") == "review"
        )

    async def active_review(self, chat: int):
        return next(
            (
                row
                for row in await self.review_cards(chat)
                if self._queue_card(row) and not (self.cleanup and _context(row).get("queue_offer"))
            ),
            None,
        )

    async def refresh_queue(self, chat: int, today: date, *, reset: bool = False) -> bool:
        if reset:
            self.deferred.pop(chat, None)
        pending = await self.pending(chat)
        active = None
        reusable = None
        rotated = None
        changed = False
        for row in await self.review_cards(chat):
            raw_id = row["related_raw_tx_id"]
            # Telegram's 48-hour deletion window starts at send time, not the last edit.
            if self.cleanup and row["first_sent"] < datetime.now(UTC) - timedelta(hours=40):
                if self._queue_card(row) and raw_id in pending:
                    rotated = raw_id
                await self.hide_card(chat, row["telegram_message_id"], raw_id)
                changed = True
                continue
            if _context(row).get("reassign") or _context(row).get("flow") == "reimbursement":
                continue
            if raw_id in pending and (
                _review_assistant_card(row)
                or (_context(row).get("flow") == "daily_offer" and not self._queue_card(row))
            ):
                continue
            if (
                active is None
                and self._queue_card(row)
                and (
                    raw_id in pending
                    or _context(row).get("queue_offer")
                    and not reset
                    and not self.cleanup
                )
            ):
                active = row
                continue
            if reusable is None and self._queue_card(row):
                reusable = row
                continue
            if raw_id is not None:
                await self.hide_card(chat, row["telegram_message_id"], raw_id)
                changed = True
        if active and _context(active).get("queue_offer"):
            return changed
        if reusable and (active or not pending):
            await self.hide_card(
                chat, reusable["telegram_message_id"], reusable["related_raw_tx_id"]
            )
            changed = True
        if not pending:
            return changed
        raw_id = (
            active["related_raw_tx_id"]
            if active and not reset
            else rotated or self._queue_order(chat, pending)[0]
        )
        position = (pending.index(raw_id) + 1, len(pending))
        card = active or reusable
        message_id = card["telegram_message_id"] if card else None
        saved_request = None
        if active and not reset and raw_id == active["related_raw_tx_id"]:
            context = _context(active)
            if context.get("flow") == "review":
                saved_request = active["raw_payload"].get("request")
            else:
                *_, revision = await self._read(raw_id)
                if context.get("revision") == revision:
                    return changed
        return (
            bool(
                await self.show(
                    chat,
                    raw_id,
                    today,
                    message_id=message_id,
                    position=position,
                    saved_request=saved_request,
                    silent=rotated is not None,
                )
            )
            or changed
        )

    async def newest(self) -> int | None:
        async with self.db.transaction() as repo:
            return await repo.session.scalar(
                select(raw_transactions.c.id)
                .where(pending_review_operation())
                .order_by(
                    raw_transactions.c.tx_date.desc(),
                    raw_transactions.c.created_at.desc(),
                    raw_transactions.c.zenmoney_tx_id,
                )
                .limit(1)
            )

    async def show_last(self, chat: int, *, include_actor: bool = False) -> None:
        decision = (
            select(
                audit_log.c.id.label("decision_id"),
                audit_log.c.before_state,
                audit_log.c.action,
                audit_log.c.after_state,
                audit_log.c.created_at,
            )
            .where(
                audit_log.c.entity_type == "raw_transaction",
                audit_log.c.entity_id == cast(raw_transactions.c.id, String),
                audit_log.c.action.in_(("expense", "refund", "ignore", "income", "passive_income")),
            )
            .order_by(audit_log.c.id.desc())
            .limit(1)
            .lateral()
        )
        query = (
            select(
                raw_transactions,
                income_sources.c.name.label("income_source"),
                tracked_account(raw_transactions.c.account_to_id).label("incoming"),
                decision,
            )
            .select_from(raw_transactions.outerjoin(decision, true()).outerjoin(income_sources))
            .where(tracked_operation(), raw_transactions.c.review_status != "pending_review")
            .order_by(
                func.coalesce(decision.c.created_at, raw_transactions.c.created_at).desc(),
                raw_transactions.c.id.desc(),
            )
            .limit(5)
        )
        async with self.db.transaction() as repo:
            recent = (await repo.session.execute(query)).mappings().all()
            names = {
                str(row["id"]): envelope_display_name(row["slug"], row["name"])
                for row in await repo.rows(envelopes)
            }
            goals = {str(row["id"]): row["name"] for row in await repo.rows(one_off_goals)}
        if not recent:
            await self.client.send(chat, "Разобранных операций пока нет")
            return
        lines = []
        keyboard = []
        own_seen = False
        for row in recent:
            title = clean(row["payee"] or row["comment"] or "") or "Операция"
            decision = row["after_state"] or {}
            category = " / ".join(
                (
                    *(names.get(key, "Категория") for key in decision.get("parts", {})),
                    *(
                        f"Цель: {goals.get(key, 'Разовая цель')}"
                        for key in decision.get("goal_parts", {})
                    ),
                )
            )
            if not category:
                category = {
                    "income": row["income_source"] or "Другой доход",
                    "passive_income": "Проценты / кэшбэк",
                    "ignore": "Не учитывается",
                }.get(row["action"], "Разобрано")
            if include_actor and (actor_name := clean(decision.get("actor_name") or "")):
                category += f" · {actor_name}"
            amount = row["income_minor"] if row["incoming"] else -row["outcome_minor"]
            lines.append(
                f"{short_day(row['tx_date'])} · {title} · {money(amount, signed=True)}\n{category}"
            )
            keyboard.append((Button(f"Изменить · {clipped(title, 23)}", f"last:{row['id']}"),))
            if not own_seen and decision.get("actor_user_id") == chat:
                own_seen = True
                if (
                    row["action"] in ("expense", "refund", "ignore")
                    and (row["before_state"] or {}).get("review_status") == "pending_review"
                ):
                    keyboard.append(
                        (Button("Вернуть на разбор", f"undo:{row['id']}:{row['decision_id']}"),)
                    )
        await self.client.send(
            chat,
            html_heading("Последние операции", "\n\n".join(lines)),
            tuple(keyboard),
            context={"flow": "last"},
        )

    async def pending_subject(
        self, chat: int, explicit: int | None
    ) -> tuple[int, int | None] | None:
        query = select(raw_transactions.c.id)
        if explicit is not None:
            query = query.where(
                raw_transactions.c.id == explicit,
                raw_transactions.c.review_status == "pending_review",
                tracked_operation(),
            )
        else:
            query = query.where(pending_review_operation())
        async with self.db.transaction() as repo:
            matches = list(await repo.session.scalars(query.limit(2)))
            if len(matches) != 1:
                return None
            raw_id = matches[0]
        active = await self.active_review(chat)
        card = (
            active["telegram_message_id"]
            if active and active["related_raw_tx_id"] == raw_id
            else None
        )
        return raw_id, card

    async def show(
        self,
        chat: int,
        raw_id: int,
        today: date,
        *,
        reassign: bool = False,
        message_id: int | None = None,
        position: tuple[int, int] | None = None,
        saved_request: Mapping | None = None,
        silent: bool = False,
    ) -> int | None:
        if reassign:
            async with self.db.transaction() as repo:
                if not await repo.session.scalar(
                    select(raw_transactions.c.id).where(
                        raw_transactions.c.id == raw_id, tracked_operation()
                    )
                ):
                    raise ValueError("Операция недоступна для разбора")
        row, items, latest, history, incoming, reimbursement, revision = await self._read(raw_id)
        if not reassign and row["review_status"] != "pending_review" and not reimbursement:
            return None

        def button(action: str, raw: int, label: str, arg: int | None = None) -> Button:
            return _button(action, raw, label, arg, revision=revision)

        predicted = latest["predicted_envelope_id"] if latest else None
        when_funds = ((button("settle", raw_id, "✓ Возмещение"),),) if reimbursement else ()
        if incoming:
            income_buttons = ()
            if not row["is_hold"]:
                income_buttons = (button("income", raw_id, "Доход → Водопад"),)
                if source_id := row["income_source_id"]:
                    async with self.db.transaction() as repo:
                        source = await repo.get(income_sources, id=source_id, is_active=True)
                    if source is not None:
                        income_buttons = (
                            button("income", raw_id, f"✓ Доход: {source['name']}", source_id),
                            button("source", raw_id, "Другой источник"),
                        )
            goal_buttons = (
                ((Button("🎯 В цель", f"r:refund_goals:{raw_id}:{revision}:0"),),)
                if not reassign and await self._goals()
                else ()
            )
            keyboard = (
                income_buttons,
                *goal_buttons,
                (button("refund", raw_id, "Возврат товара"),),
                (button("ignore", raw_id, "Не учитывать"),),
            )
        else:
            by_amount = row["bill_amount_prediction"]
            amount_source = latest is not None and latest["prediction_source"] == "bill_amount"
            proposal = history[0] if history else None
            plausibles = (proposal["after_state"] or {}).get("alternatives", []) if proposal else []
            if amount_source:
                predicted = None
                if proposal is None or proposal["actor"] != "ai_proposal":
                    plausibles = []
            if by_amount is not None:
                predicted = by_amount.envelope_id
                plausibles = (*plausibles, *by_amount.alternatives)
            choices = list(
                dict.fromkeys(key for key in plausibles if key in items and key != predicted)
            )[:2]
            planned = ()
            if not reassign:
                labels = []
                for item in row["scheduled_expenses"][:3]:
                    amount = money(item["amount_minor"])
                    prefix = "📅 По плану: "
                    suffix = f" ({amount})"
                    title = clipped(item["title"], 35 - len(prefix) - len(suffix))
                    callback = f"r:scheduled:{raw_id}:{revision}:{expense_button_id(item)}"
                    labels.append((Button(prefix + title + suffix, callback),))
                planned = tuple(labels)
            keyboard = (
                *planned,
                (
                    button(
                        "expense",
                        raw_id,
                        f"✓ {envelope_display_name(items[predicted]['slug'], items[predicted]['name'])}",
                        predicted,
                    ),
                )
                if predicted in items
                else (),
                tuple(
                    button("expense", raw_id, _category_label(items[key]), key) for key in choices
                ),
                (button("other", raw_id, "Выбрать категорию"),),
                (
                    button("split", raw_id, "Разделить сумму"),
                    button("ignore", raw_id, "Не учитывать"),
                ),
            )
        keyboard = (*when_funds, *(section for section in keyboard if section))
        if position and position[1] > 1:
            keyboard += ((button("skip", raw_id, "Пропустить пока"),),)
        display_row = {**row, "tx_type": "income" if incoming else row["tx_type"]}
        rendered = review_card(display_row, today=today)
        if position and position[1] > 1:
            heading, *body = rendered.parts
            rendered = HtmlText(
                ((heading[0], f"{heading[1]} ({position[0]} из {position[1]})"), *body)
            )
        context = {
            "flow": "review",
            "revision": revision,
            "reassign": reassign,
            "prediction_id": latest["id"] if latest else 0,
            "queue": position is not None,
            "position": position,
        }
        metadata = {"kind": "review_card", "raw_tx_id": raw_id, "context": context}
        if message_id is not None:
            if (
                saved_request is not None
                and self.client.presentation(rendered, keyboard)[0] == saved_request
            ):
                return None
            try:
                return await self.client.edit(chat, message_id, rendered, keyboard, **metadata)
            except MessageUnchanged:
                return message_id
            except MessageGone:
                await self.client.mark_removed(chat, message_id, **metadata)
        return await self.client.send(chat, rendered, keyboard, silent=silent, **metadata)

    async def show_settlement(self, chat: int, raw_id: int, today: date) -> None:
        row, _, _, _, _, reimburse, revision = await self._read(raw_id)
        if not reimburse:
            raise ValueError("По этому переводу нечего возмещать")
        await self.client.send(
            chat,
            review_card(row, today=today),
            ((_button("settle", raw_id, "✓ Возмещение", revision=revision),),),
            kind="review_card",
            raw_tx_id=raw_id,
            context={"flow": "reimbursement", "revision": revision},
        )

    async def _goals(self):
        async with self.db.transaction() as repo:
            return await repo.rows(
                one_off_goals,
                one_off_goals.c.status.in_(("active", "funded")),
                order_by=(
                    one_off_goals.c.target_month,
                    one_off_goals.c.priority,
                    one_off_goals.c.id,
                ),
            )

    async def _choose(
        self,
        chat: int,
        message_id: int,
        raw_id: int,
        row,
        items,
        context,
        today: date,
        *,
        refund: bool,
        section: str | None = None,
    ) -> None:
        action = "refund_to" if refund else "expense"
        goal_action = "goal_refund" if refund else "goal_expense"
        revision = context["revision"]
        back = _button("back", raw_id, "← Назад", revision=revision)

        def layer_rows(layer: str):
            buttons = [
                _button(
                    action,
                    raw_id,
                    _category_label(item),
                    key,
                    revision=revision,
                )
                for key, item in items.items()
                if item["layer"] == layer
            ]
            return [tuple(buttons[i : i + 2]) for i in range(0, len(buttons), 2)]

        sections = {
            "sinking_fund": ("funds", "Фонды · копилки"),
            "mandatory": ("bills", "Обязательные · счета"),
        }
        groups = ()
        if section in (None, "goals"):
            goals = tuple(
                (
                    _button(
                        goal_action, raw_id, f"Цель: {goal['name']}", goal["id"], revision=revision
                    ),
                )
                for goal in await self._goals()
            )
        if section == "goals":
            if not goals:
                raise ValueError("Нет доступных разовых целей")
            heading = "В какую цель записать поступление?"
            keyboard = (*goals, (back,))
        elif section:
            heading = sections[section][1]
            keyboard = (*layer_rows(section), (back,))
        else:
            heading = "Категория возврата" if refund else "Выберите категорию"
            groups = (("", "\nПовседневные · карта" + ("\nРазовые цели" if goals else "")),)
            navigation = []
            for layer, (target, label) in sections.items():
                count = sum(item["layer"] == layer for item in items.values())
                if count:
                    navigation.append(
                        (_button(target, raw_id, f"{label} ({count})", revision=revision),)
                    )
            keyboard = (*layer_rows("daily"), *goals, *navigation, (back,))
        rendered = review_card(
            {**row, "tx_type": "income" if refund else row["tx_type"]},
            today=today,
            title=heading,
        )
        await self.client.edit(
            chat,
            message_id,
            HtmlText((*rendered.parts, *groups)),
            keyboard,
            kind="review_card",
            raw_tx_id=raw_id,
            context={
                **context,
                "flow": "refund" if refund else "choose",
                "section": section,
                "queue": not context.get("reassign"),
            },
        )

    async def _auto_rule(self, raw, target: int):
        async with self.db.transaction() as repo:
            if requires_manual_merchant(
                raw["merchant_id"], raw["zenmoney_category"], raw["raw_json"]
            ):
                return None
            rules = await repo.rows(
                merchant_rules,
                merchant_rules.c.target_envelope_id == target,
                merchant_rules.c.pattern == raw["payee_normalized"],
                merchant_rules.c.match_type == "exact",
                merchant_rules.c.action == "classify",
                merchant_rules.c.is_active.is_(True),
                merchant_rules.c.never_auto_approve.is_(False),
                merchant_rules.c.auto_approve.is_(False),
                merchant_rules.c.confirmed_count >= 2,
                merchant_rules.c.min_amount_minor.is_(None),
                merchant_rules.c.max_amount_minor.is_(None),
                merchant_rules.c.day_start.is_(None),
                merchant_rules.c.day_end.is_(None),
                order_by=(merchant_rules.c.priority, merchant_rules.c.id),
            )
            return rules[0]["id"] if rules else None

    async def finish(
        self,
        chat: int,
        message_id: int,
        raw_id: int,
        *,
        revise: bool,
        auto_rule: int | None = None,
    ) -> None:
        if self.cleanup:
            await self.hide_card(chat, message_id, raw_id)
            return
        keyboard = ((_button("reassign", raw_id, "Изменить категорию"),),) if revise else ()
        if auto_rule is not None:
            keyboard = (*keyboard, (_button("auto", raw_id, "Авто для этого места", auto_rule),))
        try:
            await self.client.edit(
                chat,
                message_id,
                html_heading(f"✓ Разобрано · #{raw_id}"),
                keyboard,
                kind="review_card",
                raw_tx_id=raw_id,
                context={"flow": "review_done"},
            )
        except (MessageGone, MessageUnchanged):
            pass

    async def hide_card(self, chat: int, message_id: int, raw_id: int) -> None:
        await self.client.finish(
            chat,
            message_id,
            html_heading("Telegram не разрешил удалить старую карточку. Удалите её вручную."),
            cleanup=True,
            kind="review_card",
            raw_tx_id=raw_id,
            context={"flow": "review_done"},
        )

    async def advance_queue(self, chat: int, message_id: int, raw_id: int, today: date) -> bool:
        pending = await self.pending(chat)
        for following in self._queue_order(chat, pending):
            if await self.show(
                chat,
                following,
                today,
                message_id=message_id,
                position=(pending.index(following) + 1, len(pending)),
            ):
                return True
        await self.finish(chat, message_id, raw_id, revise=True)
        return False

    async def finish_review(
        self,
        chat: int,
        message_id: int,
        raw_id: int,
        *,
        original: int | None = None,
        auto_rule: int | None = None,
        queue_day: date | None = None,
        category: str | None = None,
    ) -> None:
        if queue_day is not None:
            if self.cleanup:
                await self.hide_review_cards(chat, raw_id, keep=message_id)
            if auto_rule is not None and not self.cleanup:
                try:
                    await self.client.edit(
                        chat,
                        message_id,
                        html_heading(f"✓ Разобрано · {category}"),
                        (
                            (
                                _button("auto", raw_id, "Авто для этого места", auto_rule),
                                _button("next", raw_id, "Дальше →"),
                            ),
                        ),
                        kind="review_card",
                        raw_tx_id=raw_id,
                        context={"flow": "review_done", "queue": True, "queue_offer": True},
                    )
                except MessageGone:
                    await self.client.mark_removed(
                        chat, message_id, kind="review_card", raw_tx_id=raw_id
                    )
                else:
                    return
            await self.advance_queue(chat, message_id, raw_id, queue_day)
            return
        await self.finish(chat, message_id, raw_id, revise=True, auto_rule=auto_rule)
        if not self.cleanup:
            if original and original != message_id:
                await self.finish(chat, original, raw_id, revise=True)
            return
        await self.hide_review_cards(chat, raw_id, keep=message_id)

    async def hide_review_cards(
        self, chat: int, raw_id: int, *, keep: int | None = None, keep_queue: bool = False
    ) -> None:
        for row in await self.review_cards(chat):
            target = row["telegram_message_id"]
            if (
                row["related_raw_tx_id"] == raw_id
                and target != keep
                and not (keep_queue and self._queue_card(row))
            ):
                await self.hide_card(chat, target, raw_id)

    async def _check_context(self, source, raw_id: int, row, revision: int, *, action: str) -> dict:
        if source is None or source["related_raw_tx_id"] != raw_id:
            raise ValueError("Откройте карточку операции")
        context = source["raw_payload"].get("context", {})
        if action in ("reassign", "auto", "hide", "next") and context.get("flow") == "review_done":
            return context
        if (
            row["review_status"] != "pending_review"
            and not context.get("reassign")
            and not (action == "settle" and context.get("flow") == "reimbursement")
        ):
            if error := await self.review.already_classified(raw_id):
                raise error
            raise ValueError("Операция уже разобрана")
        if revision != context.get("revision"):
            raise ValueError("Операция изменилась. Откройте её снова")
        return context

    async def purchase_offer(
        self, row, items, revision, target, today, *, queue=False, custom=None, editing=False
    ):
        if target not in items or items[target]["layer"] != "daily":
            return None
        quote = await BudgetCommands(self.db, lambda: today).preview_purchase(row, target)
        if not quote:
            return None
        raw_id = row["id"]
        deficit = quote["deficit_minor"]
        left = deficit
        parts = []
        lines = [
            f"{clean(row['payee'] or 'Покупка')} · {money(quote['amount'])}",
            f"Категория: {clean(items[target]['name'])}",
            f"Остаток до покупки: {money(quote['amount'] - deficit)}",
            f"Не хватает: {money(deficit)}",
            "",
        ]
        sources = sorted(
            quote["sources"], key=lambda x: items[x["id"]]["slug"] != "taxi_card_legacy"
        )
        if custom is not None and not set(custom) <= {x["id"] for x in sources}:
            raise ValueError("Остатки изменились. Нажмите «Пересчитать».")
        for donor in sources:
            eid = donor["id"]
            available = donor["available_minor"]
            slug = items[eid]["slug"]
            if custom is not None:
                value = custom.get(eid, 0)
            elif slug in ("taxi_card_legacy", "leisure", "cafes"):
                value = min(available, left)
            else:
                value = 0
            if value < 0 or value > available or value > left:
                raise ValueError("Проверьте суммы: нельзя превысить остаток категории или дефицит.")
            if value:
                parts.append({"source_id": eid, "amount_minor": value})
                left -= value
                lines.append(
                    f"{clean(donor['name'])}: {money(value)} · останется {money(available - value)}"
                )
        if custom is not None and not parts:
            raise ValueError("Укажите сумму больше нуля")
        if not parts or editing:
            lines += [
                "Ответьте на карточку, по одной строке на категорию. Например:",
                f"{clean(sources[0]['name'])} = {money(min(deficit, sources[0]['available_minor']), currency=False)}",
                "Доступно:",
            ]
            lines.extend(f"{clean(x['name'])} · {money(x['available_minor'])}" for x in sources)
        lines += [
            "",
            f"Останется покрыть: {money(left)}" if left else "Дефицит будет покрыт полностью.",
            "Без банковского перевода.",
        ]

        def button(action, label, arg=target):
            return (_button(action, raw_id, label, arg, revision=revision),)

        keyboard = []
        if parts and not editing:
            token = (
                int(
                    sha256(str((target, parts, quote)).encode()).hexdigest()[:12],
                    16,
                )
                or 1
            )
            keyboard.append(button("cover", f"Записать и покрыть {money(deficit - left)}", token))
            keyboard.append(button("editcover", "Изменить суммы"))
        keyboard.extend(
            [
                button("plain", "Записать без покрытия"),
                button("reprice", "Пересчитать"),
                button("back", "← Назад") if queue else button("hide", "Закрыть"),
            ]
        )
        ctx = {
            "flow": "daily_offer",
            "queue": queue,
            "revision": revision,
            "quote": quote,
            "parts": parts,
        }
        return "\n".join(lines), tuple(keyboard), ctx

    async def edit_purchase(self, chat, message_id, raw_id, offer):
        text, keyboard, ctx = offer
        await self.client.edit(
            chat, message_id, text, keyboard, kind="review_card", raw_tx_id=raw_id, context=ctx
        )

    async def edit_split(self, chat, message_id, row, items, context, content=None):
        raw_id = row["id"]
        revision = context["revision"]
        total = row["outcome_minor"]
        title = f"{money(total)} · {clipped(row['payee'] or 'Покупка', 40)}"
        lines = [title, ""]
        keyboard = []
        parts = []
        draft = context.get("split_draft", []) if content else []
        if content and _SPLIT_INTRO.match(content) and not re.search(r"\d", content):
            selected = _requested_categories(content, items)
            if selected:
                lines.append(" · ".join(selected))
            lines += [
                "Укажите суммы прямо в чате. Одну можно оставить на остаток.",
                "Например: кафе 300, быт 100, остальное продукты.",
            ]
        elif content:
            try:
                parts = split_draft(content, items, draft, total)
                draft = parts
            except ValueError as exc:
                lines.append(str(exc))
        else:
            lines += [
                "Просто напишите в чат, например:",
                "Кафе 300, быт 100, остальное продукты",
                "",
                "Проверите суммы перед записью.",
            ]
        if parts:
            for part in parts:
                item = items[part["id"]]
                name = _DAILY_NAMES.get(item["slug"]) or item["name"]
                lines.append(
                    f"{name} · {money(part['minor'])}"
                    + (" (остаток)" if part["amount"] is None else "")
                )
            left = total - sum(part["minor"] for part in parts)
            if left:
                lines += [
                    "",
                    f"Осталось распределить: {money(left)}",
                    "Напишите ещё сумму или «остальное продукты».",
                ]
            elif len(parts) < 2:
                lines.append("Нужно минимум две категории.")
            else:
                token = int(sha256(str(parts).encode()).hexdigest()[:12], 16) or 1
                keyboard.append(
                    (
                        _button(
                            "saveparts",
                            raw_id,
                            f"✓ Записать {money(total)}",
                            token,
                            revision=revision,
                        ),
                    )
                )
                lines += ["", "Для исправления напишите только изменённую строку."]
        if draft:
            keyboard.append((_button("split", raw_id, "Начать заново", revision=revision),))
        keyboard.append((_button("back", raw_id, "← Назад", revision=revision),))
        try:
            await self.client.edit(
                chat,
                message_id,
                html_heading(
                    "Как разделить сумму?" if not parts else "Разделение чека", "\n".join(lines)
                ),
                tuple(keyboard),
                kind="review_card",
                raw_tx_id=raw_id,
                context={
                    **context,
                    "flow": "split",
                    "queue": not context.get("reassign"),
                    "split_draft": draft,
                },
            )
        except MessageUnchanged:
            pass

    async def split_message(self, chat, content, source, *, implicit):
        current = await self.client.audit.context(chat, source["telegram_message_id"])
        if not current or current["id"] != source["id"]:
            raise ValueError("Карточка изменилась. Проверьте текущий чек.")
        raw_id = source["related_raw_tx_id"]
        row, items, _, _, incoming, _, revision = await self._read(raw_id)
        ctx = await self._check_context(source, raw_id, row, revision, action="reply")
        if incoming or ctx.get("flow") != "split":
            raise ValueError("Откройте разделение чека.")
        if implicit:
            first = normalize_payee(content.splitlines()[0])
            starts_with_category = any(
                first.startswith((name + " ", name + "=", name + ":"))
                for name in _split_names(items)
            )
            if not (
                starts_with_category
                or re.match(_REMAINDER + r"\s", first)
                or _SPLIT_INTRO.match(first)
            ):
                return False
            if (
                starts_with_category
                and not re.search(r"\d|осталь|остат", first)
                and len(content.splitlines()) == 1
            ):
                return False
        await self.edit_split(chat, source["telegram_message_id"], row, items, ctx, content)
        return True

    async def callback(
        self,
        chat: int,
        message_id: int,
        action: str,
        raw_id: int,
        arg: int | None,
        source,
        today: date,
        *,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> tuple[str, str]:
        row, items, _, _, incoming, reimbursement, revision = await self._read(raw_id)
        context = await self._check_context(source, raw_id, row, revision, action=action)
        key = f"telegram:review:{chat}:{message_id}:{raw_id}:{action}:{arg}"
        if action == "reassign":
            await self.show(chat, raw_id, today, reassign=True)
            return "reassign", ""
        if action == "hide" and self.cleanup:
            await self.hide_card(chat, message_id, raw_id)
            return "hide", ""
        if action == "next" and context.get("queue_offer"):
            moved = await self.advance_queue(chat, message_id, raw_id, today)
            return "next", "" if moved else "✓ Всё разобрано"
        if action == "auto":
            if arg is None:
                raise ValueError("Правило не найдено")
            async with self.db.transaction() as repo:
                rule = await repo.get(merchant_rules, id=arg)
            if rule is None or await self._auto_rule(row, rule["target_envelope_id"]) != arg:
                raise ValueError("Это правило нельзя включить")
            await self.classification.set_auto_approval(arg, True, idempotency_key=key)
            if context.get("queue_offer"):
                await self.advance_queue(chat, message_id, raw_id, today)
            elif self.cleanup:
                await self.hide_card(chat, message_id, raw_id)
            else:
                await self.client.edit(
                    chat,
                    message_id,
                    html_heading("✓ Автоподтверждение включено"),
                    kind="review_card",
                    raw_tx_id=raw_id,
                    context={"flow": "review_done"},
                )
            return "auto", "Автоподтверждение включено"
        if action == "skip":
            deferred = self.deferred.setdefault(chat, [])
            if raw_id in deferred:
                deferred.remove(raw_id)
            deferred.append(raw_id)
            pending = await self.pending(chat)
            if len(pending) < 2:
                return "skip", ""
            following = self._queue_order(chat, pending)[0]
            await self.show(
                chat,
                following,
                today,
                message_id=message_id,
                position=(pending.index(following) + 1, len(pending)),
            )
            return "skip", ""
        if action == "back":
            if context.get("section") not in (None, "goals"):
                await self._choose(
                    chat, message_id, raw_id, row, items, context, today, refund=incoming
                )
            else:
                pending = await self.pending(chat)
                position = (pending.index(raw_id) + 1, len(pending)) if raw_id in pending else None
                await self.show(
                    chat,
                    raw_id,
                    today,
                    reassign=bool(context.get("reassign")),
                    message_id=message_id,
                    position=position,
                )
            return "back", ""
        if action == "refund_goals":
            if not incoming or context.get("reassign"):
                raise ValueError("Действие не подходит операции")
            await self._choose(
                chat, message_id, raw_id, row, items, context, today, refund=True, section="goals"
            )
            return action, ""
        if action in ("other", "refund", "funds", "bills"):
            section = {"funds": "sinking_fund", "bills": "mandatory"}.get(action)
            if section is None and (action == "refund") != incoming:
                raise ValueError("Действие не подходит операции")
            await self._choose(
                chat,
                message_id,
                raw_id,
                row,
                items,
                context,
                today,
                refund=incoming,
                section=section,
            )
            return action, ""
        if (
            (action == "source" or action == "income" and arg is None)
            and incoming
            and not row["is_hold"]
        ):
            async with self.db.transaction() as repo:
                sources = await repo.rows(
                    income_sources,
                    income_sources.c.is_active.is_(True),
                    order_by=(income_sources.c.expected_day, income_sources.c.id),
                )
            await self.client.edit(
                chat,
                message_id,
                review_card({**row, "tx_type": "income"}, today=today, title="Источник дохода"),
                tuple(
                    (_button("income_as", raw_id, item["name"], item["id"], revision=revision),)
                    for item in sources
                )
                + (
                    (
                        _button("income_other", raw_id, "Другой доход", revision=revision),
                        _button("back", raw_id, "← Назад", revision=revision),
                    ),
                ),
                kind="review_card",
                raw_tx_id=raw_id,
                context={**context, "flow": "income_source", "queue": not context.get("reassign")},
            )
            return "source", ""
        if action == "split":
            if incoming:
                raise ValueError("Выберите категорию возврата")
            await self.edit_split(chat, message_id, row, items, context)
            return "split", ""
        auto_rule = None
        category = None
        decision = {
            "expected_revision": revision,
            "require_pending": not context.get("reassign"),
            "actor_name": actor_name,
            "actor_user_id": actor_user_id,
        }
        if (
            action in ("cover", "plain", "editcover", "reprice")
            and context.get("flow") != "daily_offer"
        ):
            raise ValueError("Откройте актуальную карточку")
        if (
            action in ("expense", "editcover", "reprice")
            and not incoming
            and not context.get("reassign")
        ):
            offer = await self.purchase_offer(
                row,
                items,
                revision,
                arg,
                today,
                queue=self._queue_card(source),
                editing=action == "editcover",
            )
            if offer:
                await self.edit_purchase(chat, message_id, raw_id, offer)
                return "daily_offer", ""
            if action != "expense":
                await self.show(chat, raw_id, today, message_id=message_id)
                return "review", "Расчёт обновлён"
        if action == "plain":
            action = "expense"
        if action == "saveparts" and not incoming and context.get("flow") == "split":
            parts = {part["id"]: part["minor"] for part in context["split_draft"]}
            if len(parts) < 2 or not parts.keys() <= items.keys():
                raise ValueError("Проверьте категории заново.")
            await self.review.confirm(
                raw_id, parts, idempotency_key=key, action="expense", **decision
            )
            category = "Чек разделён"
            action = "expense"
        elif action == "cover":
            quote = context["quote"]
            await BudgetCommands(self.db, lambda: today).confirm_purchase(
                raw_id,
                revision,
                quote,
                context["parts"],
                key=key,
                actor_name=actor_name,
                actor_user_id=actor_user_id,
            )
            category = items[quote["target"]]["name"]
            action = "expense"
        elif action in ("income", "income_as", "income_other") and incoming:
            if action == "income" and arg != row["income_source_id"]:
                raise ValueError("Источник изменился. Откройте операцию снова")
            await self.review.confirm_income(
                raw_id,
                idempotency_key=key,
                income_source_id=arg if action != "income_other" else None,
                **decision,
            )
        elif action == "settle" and reimbursement:
            category = "Возмещение"
            if context.get("flow") == "reimbursement" and row["review_status"] != "pending_review":
                decision["require_pending"] = False
            await self.review.confirm_reimbursement(
                raw_id,
                idempotency_key=key,
                **decision,
            )
        elif action == "scheduled" and not incoming and arg is not None:
            category = await self.review.confirm_scheduled_expense(
                raw_id,
                arg,
                idempotency_key=key,
                expected_revision=revision,
                actor_name=actor_name,
                actor_user_id=actor_user_id,
            )
        elif action == "ignore":
            category = "Не учитывается"
            await self.review.confirm(raw_id, {}, idempotency_key=key, action="ignore", **decision)
        elif (
            action in ("expense", "refund_to")
            and arg in items
            and (action == "refund_to") == incoming
        ):
            category = envelope_display_name(items[arg]["slug"], items[arg]["name"])
            choice = "refund" if incoming else "expense"
            amount = row["income_minor"] if incoming else row["outcome_minor"]
            await self.review.confirm(
                raw_id,
                {arg: amount},
                idempotency_key=key,
                action=choice,
                **decision,
            )
            if not incoming and not self.cleanup:
                auto_rule = await self._auto_rule(row, arg)
        elif (
            action in ("goal_expense", "goal_refund")
            and arg is not None
            and (action == "goal_refund") == incoming
        ):
            category = next(
                (goal["name"] for goal in await self._goals() if goal["id"] == arg), None
            )
            await self.review.confirm(
                raw_id,
                {},
                goal_parts={arg: row["income_minor"] if incoming else row["outcome_minor"]},
                idempotency_key=key,
                action="refund" if incoming else "expense",
                **decision,
            )
        else:
            raise ValueError("Действие не подходит операции")
        await self.finish_review(
            chat,
            message_id,
            raw_id,
            original=context.get("original"),
            auto_rule=auto_rule,
            queue_day=today if self._queue_card(source) else None,
            category=category,
        )
        return action, f"✓ {clean(category)}" if category else ""

    async def reply(
        self,
        chat: int,
        content: str,
        source,
        assistant,
        today: date,
        *,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
    ) -> str | None:
        raw_id = source["related_raw_tx_id"]
        row, items, _, _, incoming, _, revision = await self._read(raw_id)
        context = await self._check_context(source, raw_id, row, revision, action="reply")
        if context.get("flow") == "daily_offer":
            quote = context["quote"]
            names = {normalize_payee(x["name"]): x["id"] for x in quote["sources"]}
            if len(names) != len(quote["sources"]):
                raise ValueError("Названия совпадают. Выберите категории в Mini App.")
            custom = split_amounts(content, names, minimum=1)
            offer = await self.purchase_offer(
                row,
                items,
                revision,
                quote["target"],
                today,
                queue=self._queue_card(source),
                custom=custom,
            )
            if not offer:
                raise ValueError("Остатки изменились. Нажмите «Пересчитать».")
            await self.edit_purchase(chat, source["telegram_message_id"], raw_id, offer)
            return "daily_offer"
        aliases = {
            normalize_payee(label): ("envelope", envelope["id"])
            for envelope in items.values()
            for label in (
                envelope["name"],
                envelope_display_name(envelope["slug"], envelope["name"]),
                envelope["slug"],
            )
        }
        for envelope in items.values():
            if short := _DAILY_NAMES.get(envelope["slug"]):
                aliases[normalize_payee(short)] = ("envelope", envelope["id"])
            if envelope["slug"] == "taxi_carshare":
                for label in ("такси", "каршеринг", "такси + каршеринг"):
                    aliases[label] = ("envelope", envelope["id"])
            if envelope["slug"] == "barbershop":
                for label in ("стрижка", "барбер", "парикмахерская"):
                    aliases[label] = ("envelope", envelope["id"])
        for goal in await self._goals():
            for label in (f"Цель: {goal['name']}", goal["slug"], goal["name"]):
                aliases.setdefault(normalize_payee(label), ("goal", goal["id"]))
        answer_hash = sha256(content.encode()).hexdigest()
        key = f"telegram:review_reply:{chat}:{source['telegram_message_id']}:{raw_id}:{answer_hash}"
        cleaned = normalize_payee(content)
        parts = None
        if cleaned in aliases:
            if context.get("flow") == "split":
                raise ValueError("Нужно минимум две категории")
            parts = {aliases[cleaned]: row["income_minor"] if incoming else row["outcome_minor"]}
        elif "=" in content:
            parts = split_amounts(content, aliases)
        if parts is None:
            if assistant is None:
                if context.get("flow") == "split":
                    raise ValueError("Укажите категории и суммы")
                return None
            return "assistant"
        envelope_parts = {
            item_id: amount for (kind, item_id), amount in parts.items() if kind == "envelope"
        }
        goal_parts = {
            item_id: amount for (kind, item_id), amount in parts.items() if kind == "goal"
        }
        await self.review.confirm(
            raw_id,
            envelope_parts,
            goal_parts=goal_parts,
            idempotency_key=key,
            action="refund" if incoming else "expense",
            user_note=clean(content)[:2000],
            expected_revision=revision,
            require_pending=not context.get("reassign"),
            actor_name=actor_name,
            actor_user_id=actor_user_id,
        )
        auto_rule = (
            await self._auto_rule(row, next(iter(envelope_parts)))
            if not self.cleanup and not incoming and len(parts) == 1 and envelope_parts
            else None
        )
        await self.finish_review(
            chat,
            source["telegram_message_id"],
            raw_id,
            original=context.get("original"),
            auto_rule=auto_rule,
            queue_day=today if self._queue_card(source) else None,
            category=items[next(iter(envelope_parts))]["name"] if auto_rule is not None else None,
        )
        return "confirmed"
