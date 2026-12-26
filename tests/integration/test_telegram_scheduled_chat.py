import json
from datetime import timedelta

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, buttons, card, records

from app.application.llm_ports import Completion, ToolCall
from app.infrastructure.db.models import audit_log, timeline_overrides
from app.infrastructure.llm.fake import FakeSTT

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


async def test_event_command_creates_calendar_expense(database, runtime):
    app, transport, _, driver = runtime
    scheduled = app.today() + timedelta(days=5)
    await driver.message(OWNER, "/event 30.02 5000 Ресторан")
    card(transport, "Укажите существующую дату")
    await driver.message(OWNER, f"/event {scheduled:%d.%m} 0 Ресторан")
    card(transport, "Укажите положительную сумму в рублях")
    await driver.message(OWNER, f"/event {scheduled:%d.%m} 5000,50 Ресторан на двоих")
    message_id, _ = card(transport, "Добавлено в календарь")
    assert "Ресторан на двоих · 5 000,50 ₽" in transport.messages[OWNER, message_id][0]
    [created] = await records(database, audit_log, action="create_expense")
    async with database.transaction() as repo:
        event = await repo.get(timeline_overrides, event_key=created["entity_id"])
    assert event["title"] == "Ресторан на двоих"
    assert event["scheduled_date"] == scheduled
    assert event["amount_minor"] == 500_050
    assert not event["is_paid"]


@pytest.mark.parametrize("voice", [False, True])
async def test_ai_creates_calendar_expense_only_on_confirmation(database, runtime, voice):
    app, transport, _, driver = runtime
    scheduled = app.today() + timedelta(days=5)
    prompt = f"Запиши на {scheduled:%d.%m} расход 5000 рублей на ресторан"
    app.assistant.llm.completions.extend(
        (
            Completion(
                calls=(
                    ToolCall(
                        "expense",
                        "propose_scheduled_expense",
                        json.dumps(
                            {
                                "name": "Ресторан",
                                "amount_minor": 500_000,
                                "date": scheduled.isoformat(),
                            }
                        ),
                    ),
                )
            ),
            Completion("Проверьте запланированный расход"),
        )
    )
    if voice:
        app.assistant.stt = FakeSTT(prompt)
        transport.files["calendar-voice"] = b"data"
        await driver.message(OWNER, voice="calendar-voice")
    else:
        await driver.message(OWNER, prompt)
    message_id, keyboard = card(transport, "Проверьте запланированный расход")
    [button] = buttons(keyboard)
    assert button.label == "✓ Добавить в календарь"
    assert "Ресторан · 5 000 ₽" in transport.messages[OWNER, message_id][0]
    assert not await records(database, audit_log, action="create_expense")
    callback = await driver.callback(OWNER, message_id, button.callback)
    assert ("answer", callback, "✓ Добавлено в календарь") in transport.calls
    assert (OWNER, message_id) not in transport.messages
    await driver.callback(OWNER, message_id, button.callback)
    [created] = await records(database, audit_log, action="create_expense")
    async with database.transaction() as repo:
        event = await repo.get(timeline_overrides, event_key=created["entity_id"])
    assert event["title"] == "Ресторан"
    assert event["scheduled_date"] == scheduled
    assert event["amount_minor"] == 500_000
