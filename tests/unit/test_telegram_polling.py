import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import GetUpdates
from aiogram.types import Update
from sqlalchemy.exc import OperationalError

from app.bot import poll_updates, register_commands


async def test_polling_registers_the_current_command_menu():
    bot = AsyncMock()
    await register_commands(bot)
    bot.set_my_commands.assert_awaited_once()
    commands = bot.set_my_commands.await_args.args[0]
    assert [item.command for item in commands] == [
        "start",
        "sync",
        "review",
        "plan",
        "envelopes",
        "event",
        "last",
        "close_month",
        "new",
        "help",
        "clean",
    ]


async def test_telegram_offset_does_not_advance_past_a_failed_audit():
    requested_offsets = []
    attempted_updates = []
    delays = []

    class Bot:
        async def __call__(self, request):
            assert isinstance(request, GetUpdates)
            requested_offsets.append(request.offset)
            if request.offset == 44:
                raise asyncio.CancelledError
            return [
                Update(update_id=number)
                for number in range(41, 44)
                if request.offset is None or number >= request.offset
            ]

    class Dispatcher:
        async def feed_update(self, bot, update):
            attempted_updates.append(update.update_id)
            if attempted_updates == [41, 42]:
                raise OperationalError("synthetic query", None, RuntimeError("database offline"))

    async def sleep(delay):
        delays.append(delay)

    with pytest.raises(asyncio.CancelledError):
        await poll_updates(Bot(), Dispatcher(), sleep=sleep)

    assert requested_offsets == [None, 42, 44]
    assert attempted_updates == [41, 42, 42, 43]
    assert delays == [1]
