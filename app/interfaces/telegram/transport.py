from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Protocol

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.interfaces.telegram.formatting import _CONTROLLER_ICONS, WIDTH, clipped, visible_text


@dataclass(frozen=True, slots=True)
class Button:
    label: str
    callback: str | None = None
    web_app_url: str | None = None

    def __post_init__(self) -> None:
        if self.callback is not None and len(self.callback.encode("utf-8")) > 64:
            raise ValueError("Telegram callback payload exceeds 64 bytes")

    def display_label(self) -> str:
        if self.callback and self.callback.startswith("ctrl:"):
            prefix, _, rest = self.label.partition(" ")
            if prefix in _CONTROLLER_ICONS:
                return f"{prefix} {clipped(rest, 60)}"
        if self.callback and self.callback.startswith(("r:scheduled:", "r:refund_goals:")):
            prefix, _, rest = self.label.partition(" ")
            if prefix in ("📅", "🎯"):
                return f"{prefix} {clipped(rest, WIDTH - 2)}"
        return clipped(self.label, WIDTH)


Keyboard = tuple[tuple[Button, ...], ...]


@dataclass(frozen=True, slots=True)
class SentMessage:
    id: int
    payload: Mapping[str, Any]


class MessageGone(Exception):
    pass


class MessageUnchanged(Exception):
    pass


class MessageCannotDelete(Exception):
    pass


class Transport(Protocol):
    async def send(
        self, chat: int, text: str, keyboard: Keyboard, *, silent: bool = False
    ) -> SentMessage: ...
    async def edit(self, chat: int, message: int, text: str, keyboard: Keyboard) -> SentMessage: ...
    async def pin(self, chat: int, message: int) -> None: ...
    async def pinned_message(self, chat: int) -> int | None: ...
    async def typing(self, chat: int) -> None: ...
    async def delete(self, chat: int, message: int) -> None: ...
    async def answer(self, callback: str, text: str) -> None: ...
    async def download(self, file_id: str) -> bytes: ...


def _markup(keyboard: Keyboard) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=button.display_label(),
                    callback_data=button.callback,
                    web_app=WebAppInfo(url=button.web_app_url) if button.web_app_url else None,
                )
                for button in row
            ]
            for row in keyboard
        ]
    )


def _error(exc: TelegramBadRequest) -> None:
    message = exc.message.lower()
    if "message is not modified" in message:
        raise MessageUnchanged from None
    if "message to edit not found" in message or "message to delete not found" in message:
        raise MessageGone from None
    if "message to pin not found" in message or "message_id_invalid" in message:
        raise MessageGone from None
    raise exc


class AiogramTransport:
    def __init__(self, bot: Bot):
        self.bot = bot

    async def send(
        self, chat: int, text: str, keyboard: Keyboard, *, silent: bool = False
    ) -> SentMessage:
        msg = await self.bot.send_message(
            disable_notification=silent,
            chat_id=chat,
            text=text,
            parse_mode="HTML",
            reply_markup=_markup(keyboard),
        )
        return SentMessage(msg.message_id, msg.model_dump(mode="json", exclude_none=True))

    async def edit(self, chat: int, message: int, text: str, keyboard: Keyboard) -> SentMessage:
        try:
            result = await self.bot.edit_message_text(
                chat_id=chat,
                message_id=message,
                text=text,
                parse_mode="HTML",
                reply_markup=_markup(keyboard),
            )
        except TelegramBadRequest as exc:
            _error(exc)
        if isinstance(result, bool):
            return SentMessage(message, {"message_id": message, "result": result})
        return SentMessage(result.message_id, result.model_dump(mode="json", exclude_none=True))

    async def pin(self, chat: int, message: int) -> None:
        try:
            await self.bot.pin_chat_message(chat, message, disable_notification=True)
        except TelegramBadRequest as exc:
            _error(exc)

    async def delete(self, chat: int, message: int) -> None:
        try:
            await self.bot.delete_message(chat, message)
        except TelegramBadRequest as exc:
            if "message can't be deleted" in exc.message.lower():
                raise MessageCannotDelete from None
            _error(exc)

    async def pinned_message(self, chat: int) -> int | None:
        details = await self.bot.get_chat(chat)
        return details.pinned_message.message_id if details.pinned_message else None

    async def typing(self, chat: int) -> None:
        try:
            await self.bot.send_chat_action(chat, "typing", request_timeout=3)
        except TelegramAPIError:
            pass

    async def answer(self, callback: str, text: str) -> None:
        await self.bot.answer_callback_query(callback, text=clipped(text, 185) or None)

    async def download(self, file_id: str) -> bytes:
        stream = await self.bot.download(file_id, destination=BytesIO())
        assert isinstance(stream, BytesIO)
        return stream.getvalue()


class FakeTelegram:
    def __init__(self):
        self.calls: list[tuple] = []
        self.messages: dict[tuple[int, int], tuple[str, Keyboard]] = {}
        self.html_messages: dict[tuple[int, int], str] = {}
        self.pinned: dict[int, int] = {}
        self.files: dict[str, bytes] = {}
        self.typing_calls: list[int] = []
        self.silent_messages: set[tuple[int, int]] = set()
        self.message_id = 0

    async def send(
        self, chat: int, text: str, keyboard: Keyboard, *, silent: bool = False
    ) -> SentMessage:
        self.message_id += 1
        if silent:
            self.silent_messages.add((chat, self.message_id))
        plain = visible_text(text)
        self.calls.append(("send", chat, self.message_id, plain, keyboard))
        self.messages[chat, self.message_id] = (plain, keyboard)
        self.html_messages[chat, self.message_id] = text
        return SentMessage(self.message_id, {"message_id": self.message_id, "text": plain})

    async def edit(self, chat: int, message: int, text: str, keyboard: Keyboard) -> SentMessage:
        key = chat, message
        if key not in self.messages:
            raise MessageGone
        if self.html_messages[key] == text and self.messages[key][1] == keyboard:
            raise MessageUnchanged
        plain = visible_text(text)
        self.calls.append(("edit", chat, message, plain, keyboard))
        self.messages[key] = (plain, keyboard)
        self.html_messages[key] = text
        return SentMessage(message, {"message_id": message, "text": plain})

    async def pin(self, chat: int, message: int) -> None:
        if (chat, message) not in self.messages:
            raise MessageGone
        self.calls.append(("pin", chat, message))
        self.pinned[chat] = message

    async def delete(self, chat: int, message: int) -> None:
        if (chat, message) not in self.messages:
            raise MessageGone
        self.calls.append(("delete", chat, message))
        del self.messages[chat, message]
        del self.html_messages[chat, message]
        if self.pinned.get(chat) == message:
            del self.pinned[chat]

    async def answer(self, callback: str, text: str) -> None:
        self.calls.append(("answer", callback, text))

    async def pinned_message(self, chat: int) -> int | None:
        return self.pinned.get(chat)

    async def typing(self, chat: int) -> None:
        self.typing_calls.append(chat)

    async def download(self, file_id: str) -> bytes:
        return self.files[file_id]
