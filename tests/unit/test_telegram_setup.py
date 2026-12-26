from types import SimpleNamespace

import pytest
from aiogram import Bot

from app.cli import telegram_ids


async def test_lookup_only_lists_private_start_requests(monkeypatch):
    def message(who, text, kind="private"):
        return SimpleNamespace(
            message=SimpleNamespace(
                from_user=SimpleNamespace(id=who, is_bot=False),
                chat=SimpleNamespace(type=kind),
                text=text,
            )
        )

    async def updates(self, **kwargs):
        assert "offset" not in kwargs
        return [
            message(11, "/start"),
            message(22, "/start", "group"),
            message(33, "hello"),
            message(11, "/start"),
        ]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "42:fake_telegram_token")
    monkeypatch.setattr(Bot, "get_updates", updates)
    assert await telegram_ids() == [11]


async def test_invalid_bot_value_is_not_printed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "invalid-example")
    with pytest.raises(ValueError) as error:
        await telegram_ids()
    assert "invalid-example" not in str(error.value)
