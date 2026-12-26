from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, Update
from sqlalchemy import select

from app.application.redaction import is_secret_field, redact_text
from app.infrastructure.db.models import telegram_callbacks, telegram_messages
from app.interfaces.telegram.formatting import HtmlText, render_message
from app.interfaces.telegram.transport import (
    Keyboard,
    MessageCannotDelete,
    MessageGone,
    MessageUnchanged,
    Transport,
)


class TelegramAudit:
    def __init__(self, db, secrets: tuple[str, ...] = ()):
        self.db = db
        self.secrets = tuple(sorted({item for item in secrets if item}, key=len, reverse=True))

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return redact_text(value, self.secrets)
        if isinstance(value, Mapping):
            return {
                self.redact(key): "[скрыто]" if is_secret_field(key) else self.redact(part)
                for key, part in value.items()
            }
        if isinstance(value, (tuple, list)):
            return [self.redact(part) for part in value]
        return value

    async def context(self, chat: int, message_id: int | None, *, include_removed: bool = False):
        if message_id is None:
            return None
        async with self.db.transaction() as repo:
            result = await repo.session.execute(
                select(telegram_messages)
                .where(
                    telegram_messages.c.chat_id == chat,
                    telegram_messages.c.telegram_message_id == message_id,
                    telegram_messages.c.direction.in_(("outbound", "edited")),
                    telegram_messages.c.raw_payload["delivery"].astext.in_(
                        ("confirmed",) if include_removed else ("confirmed", "removed")
                    ),
                )
                .order_by(telegram_messages.c.id.desc())
                .limit(1)
            )
            row = result.mappings().one_or_none()
            if row is not None:
                payload = row["raw_payload"]
                if payload["delivery"] == "confirmed" and (
                    include_removed or not payload.get("removed")
                ):
                    return row
            return None

    async def previous_keyboard(self, chat: int, message_id: int, callback: str):
        messages = telegram_messages
        async with self.db.transaction() as repo:
            result = await repo.session.execute(
                select(messages)
                .where(
                    messages.c.chat_id == chat,
                    messages.c.telegram_message_id == message_id,
                    messages.c.direction.in_(("outbound", "edited")),
                    messages.c.raw_payload["delivery"].astext == "confirmed",
                    messages.c.raw_payload["request"]["keyboard"].contains(
                        [[{"callback": callback}]]
                    ),
                )
                .order_by(messages.c.id.desc())
                .limit(1)
            )
            return result.mappings().one_or_none()

    async def record_message(
        self,
        *,
        direction: str,
        chat: int,
        message_type: str,
        text: str | None,
        message_id: int | None = None,
        reply_to: int | None = None,
        raw_tx_id: int | None = None,
        plan_id: int | None = None,
        payload: dict | None = None,
    ) -> int:
        async with self.db.transaction() as repo:
            update_id = (payload or {}).get("update_id")
            if direction == "inbound" and type(update_id) is int:
                existing = await repo.session.scalar(
                    select(telegram_messages.c.id)
                    .where(
                        telegram_messages.c.direction == direction,
                        telegram_messages.c.chat_id == chat,
                        telegram_messages.c.telegram_message_id == message_id,
                        telegram_messages.c.raw_payload["update_id"].astext == str(update_id),
                    )
                    .order_by(telegram_messages.c.id)
                    .limit(1)
                )
                if existing is not None:
                    return existing
            row = await repo.insert(
                telegram_messages,
                direction=direction,
                chat_id=chat,
                telegram_message_id=message_id,
                reply_to_message_id=reply_to,
                message_type=message_type,
                text_content=self.redact(text),
                related_raw_tx_id=raw_tx_id,
                related_plan_id=plan_id,
                raw_payload=self.redact(payload or {}),
            )
            return row["id"]

    async def record_callback(
        self,
        callback: CallbackQuery,
        *,
        chat: int,
        message_id: int | None,
        context,
        payload: dict,
        allowed: bool,
    ) -> bool:
        async with self.db.transaction() as repo:
            row = await repo.ensure(
                telegram_callbacks,
                conflict=("callback_query_id",),
                callback_query_id=callback.id,
                chat_id=chat,
                message_id=message_id,
                callback_data=self.redact(callback.data or ""),
                raw_payload=self.redact(payload),
                related_raw_tx_id=context["related_raw_tx_id"] if context else None,
                related_plan_id=context["related_plan_id"] if context else None,
                handled_result=None if allowed else "ignored",
            )
            return row["handled_result"] is None

    async def callback_result(self, callback_id: str, result: str) -> None:
        async with self.db.transaction() as repo:
            await repo.update(
                telegram_callbacks,
                telegram_callbacks.c.callback_query_id == callback_id,
                handled_result=self.redact(result),
            )

    async def transcript(self, inbound_id: int, transcript: str) -> None:
        async with self.db.transaction() as repo:
            await repo.update(
                telegram_messages,
                telegram_messages.c.id == inbound_id,
                voice_transcript=self.redact(transcript),
            )


@dataclass(frozen=True, slots=True)
class AuditedUpdate:
    context: Mapping | None = None
    inbound_id: int | None = None


class AuditMiddleware(BaseMiddleware):
    def __init__(self, audit: TelegramAudit, allowed_user_ids: frozenset[int]):
        self.audit = audit
        self.allowed_user_ids = allowed_user_ids

    async def __call__(
        self,
        handler: Callable[[Update, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        callback = event.callback_query
        message = next(
            (
                item
                for item in (
                    event.message,
                    event.edited_message,
                    event.channel_post,
                    event.edited_channel_post,
                    event.business_message,
                    event.edited_business_message,
                )
                if item is not None
            ),
            None,
        )
        payload = event.model_dump(mode="json", exclude_none=True)
        if callback:
            origin = callback.message
            chat = origin.chat.id if origin is not None else callback.from_user.id
            message_id = origin.message_id if origin is not None else None
            allowed = (
                callback.from_user.id in self.allowed_user_ids
                and origin is not None
                and origin.chat.type == "private"
                and chat == callback.from_user.id
            )
            context = await self.audit.context(chat, message_id, include_removed=True)
            if allowed and message_id is not None and (callback.data or "").startswith("r:"):
                keyboard = (
                    context["raw_payload"].get("request", {}).get("keyboard", []) if context else []
                )
                if not any(
                    button["callback"] == callback.data for row in keyboard for button in row
                ):
                    context = await self.audit.previous_keyboard(chat, message_id, callback.data)
            if (
                not await self.audit.record_callback(
                    callback,
                    chat=chat,
                    message_id=message_id,
                    context=context,
                    payload=payload,
                    allowed=allowed,
                )
                or not allowed
            ):
                return None
            data["audited"] = AuditedUpdate(context=context)
            result = await handler(event, data)
            await self.audit.callback_result(
                callback.id, result if isinstance(result, str) else "unhandled"
            )
            return result
        if isinstance(message, Message):
            reply_to = message.reply_to_message.message_id if message.reply_to_message else None
            context = await self.audit.context(message.chat.id, reply_to)
            inbound_id = await self.audit.record_message(
                direction="inbound",
                chat=message.chat.id,
                message_type="voice" if message.voice else "text",
                text=message.text or message.caption,
                message_id=message.message_id,
                reply_to=reply_to,
                raw_tx_id=context["related_raw_tx_id"] if context else None,
                plan_id=context["related_plan_id"] if context else None,
                payload=payload,
            )
            if (
                (
                    message.pinned_message is not None
                    or (message.from_user is not None and message.from_user.id == message.chat.id)
                )
                and message.chat.type == "private"
                and message.chat.id in self.allowed_user_ids
                and event.message is not None
            ):
                data["audited"] = AuditedUpdate(context=context, inbound_id=inbound_id)
                return await handler(event, data)
        return None


class LoggedTelegram:
    def __init__(self, transport: Transport, audit: TelegramAudit):
        self.transport = transport
        self.audit = audit

    def presentation(self, content: str | HtmlText, keyboard: Keyboard):
        text, plain = render_message(content, redact=self.audit.redact)
        if not plain.strip():
            text = plain = "—"
        keyboard = tuple(
            tuple(
                replace(
                    button,
                    label=replace(button, label=self.audit.redact(button.label)).display_label()
                    or "—",
                )
                for button in row
            )
            for row in keyboard
        )
        request = {
            "text": text,
            "keyboard": [[asdict(button) for button in row] for row in keyboard],
        }
        return request, plain, keyboard

    async def _deliver(
        self,
        direction: str,
        chat: int,
        content: str | HtmlText,
        keyboard: Keyboard,
        *,
        message_id: int | None = None,
        silent: bool = False,
        kind: str = "text",
        raw_tx_id: int | None = None,
        plan_id: int | None = None,
        context: dict | None = None,
    ) -> int:
        request, plain, keyboard = self.presentation(content, keyboard)
        text = request["text"]
        payload = {
            "request": request,
            "context": context or {},
        }
        audit_id = await self.audit.record_message(
            direction=direction,
            chat=chat,
            message_id=message_id,
            message_type=kind,
            text=plain,
            raw_tx_id=raw_tx_id,
            plan_id=plan_id,
            payload={**payload, "delivery": "attempted"},
        )
        try:
            sent = (
                await self.transport.send(chat, text, keyboard, silent=silent)
                if message_id is None
                else await self.transport.edit(chat, message_id, text, keyboard)
            )
        except MessageUnchanged:
            async with self.audit.db.transaction() as repo:
                await repo.update(
                    telegram_messages,
                    telegram_messages.c.id == audit_id,
                    raw_payload=self.audit.redact(
                        {
                            **payload,
                            "delivery": "confirmed",
                            "unchanged": True,
                        }
                    ),
                )
            raise
        except Exception as exc:
            async with self.audit.db.transaction() as repo:
                await repo.update(
                    telegram_messages,
                    telegram_messages.c.id == audit_id,
                    raw_payload=self.audit.redact({**payload, "delivery": type(exc).__name__}),
                )
            raise
        async with self.audit.db.transaction() as repo:
            await repo.update(
                telegram_messages,
                telegram_messages.c.id == audit_id,
                telegram_message_id=sent.id,
                raw_payload=self.audit.redact(
                    {**payload, "delivery": "confirmed", "response": sent.payload}
                ),
            )
        return sent.id

    async def send(
        self, chat: int, content: str | HtmlText, keyboard: Keyboard = (), **context
    ) -> int:
        return await self._deliver("outbound", chat, content, keyboard, **context)

    async def edit(
        self,
        chat: int,
        message_id: int,
        content: str | HtmlText,
        keyboard: Keyboard = (),
        **context,
    ) -> int:
        return await self._deliver(
            "edited", chat, content, keyboard, message_id=message_id, **context
        )

    async def finish(
        self, chat: int, message_id: int, content: str | HtmlText, *, cleanup: bool, **context
    ) -> None:
        if cleanup and await self.remove(chat, message_id, **context):
            return
        try:
            await self.edit(chat, message_id, content, **context)
        except MessageUnchanged:
            pass
        except MessageGone:
            await self.mark_removed(chat, message_id, **context)
            return
        if cleanup:
            await self.mark_removed(chat, message_id, delete_refused=True, **context)

    async def remove(self, chat: int, message_id: int, **context) -> bool:
        try:
            await self.transport.delete(chat, message_id)
        except MessageCannotDelete:
            await self.mark_removed(chat, message_id, delete_refused=True, **context)
            return False
        except MessageGone:
            pass
        await self.mark_removed(chat, message_id, **context)
        return True

    async def mark_removed(
        self,
        chat: int,
        message_id: int,
        *,
        kind: str = "text",
        raw_tx_id: int | None = None,
        plan_id: int | None = None,
        context: dict | None = None,
        delete_refused: bool = False,
    ) -> None:
        delivered = await self.audit.context(chat, message_id, include_removed=True)
        await self.audit.record_message(
            direction="edited",
            chat=chat,
            message_id=message_id,
            message_type=delivered["message_type"] if delivered else kind,
            text=None,
            raw_tx_id=delivered["related_raw_tx_id"] if delivered else raw_tx_id,
            plan_id=delivered["related_plan_id"] if delivered else plan_id,
            payload={
                "delivery": "removed",
                "removed": True,
                **({"delete_refused": True, "deleted_from_chat": False} if delete_refused else {}),
                "context": context or {},
            },
        )
