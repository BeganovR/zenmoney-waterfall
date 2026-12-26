from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import test_telegram_e2e
from test_telegram_e2e import MARINA, OWNER, records, transaction

from app.application.ledger_store import ensure_states, month_of
from app.application.transfer_controller import ControllerAlert
from app.infrastructure.db.models import allocation_plans, raw_transactions, telegram_messages
from app.interfaces.telegram.transport import MessageCannotDelete

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


def alert_card(transport, chat_id, action, alert_id):
    callback = f"ctrl:{action}:{alert_id}"
    return next(
        (message_id, text)
        for (chat, message_id), (text, keyboard) in transport.messages.items()
        if chat == chat_id
        and any(button.callback == callback for row in keyboard for button in row)
    )


async def shared_app(runtime):
    app, transport, _, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    app.clock = lambda: datetime(2026, 12, 4, 10, tzinfo=UTC)
    driver.dispatcher = app.dispatcher()
    await driver.message(OWNER, "/start")
    await driver.message(MARINA, "/start")
    return app, transport, driver


async def insert_plan(database, day):
    month = month_of(day)
    async with database.transaction() as repo:
        await ensure_states(repo, (month,))
        plan = await repo.insert(
            allocation_plans,
            year_month=month,
            total_income_minor=200_001,
            window_end_date=day,
            transfer_summary={"as_of": day.isoformat(), "retained": [], "transfers": []},
        )
    return plan["id"]


async def test_mismatch_card_shows_kopeck_and_accepts_once_in_both_chats(
    database, runtime, monkeypatch
):
    app, transport, driver = await shared_app(runtime)
    plan_id = await insert_plan(database, app.today())
    runtime[2].items.append(transaction("controller-transfer", app.today(), 200_000))
    await app.sync(app.today())
    raw = (await records(database, raw_transactions, zenmoney_tx_id="controller-transfer"))[0]
    active = [
        ControllerAlert(
            id=501,
            kind="mismatch",
            plan_id=plan_id,
            tx_id=raw["id"],
            origin="Шлюз",
            destination="Карта",
            expected_minor=200_001,
            actual_minor=200_000,
            day=app.today(),
            can_settle=False,
        )
    ]
    monkeypatch.setattr(app.transfer_controller, "alerts", AsyncMock(side_effect=lambda _: active))

    async def accept(alert_id, day):
        assert (alert_id, day) == (504, app.today())
        active.clear()

    apply = AsyncMock(side_effect=accept)
    monkeypatch.setattr(app.transfer_controller, "accept", apply)
    for _ in range(2):
        await app.dispatch_pending()
    messages = []
    for chat in (OWNER, MARINA):
        message, text = alert_card(transport, chat, "accept", 501)
        assert text.startswith("⚠️ Сумма перевода отличается")
        assert "Шлюз → Карта · 2 000,01 ₽" in text
        assert "Переведено: 2 000 ₽ · разница −0,01 ₽" in text
        keyboard = transport.messages[chat, message][1]
        assert keyboard[1][0].label == "⚖️ Учесть сумму из банка"
        messages.append(message)
    delivered = await records(
        database, telegram_messages, direction="outbound", message_type="review_card"
    )
    assert (
        sum(
            item["raw_payload"]["context"].get("flow") == "transfer_controller"
            for item in delivered
        )
        == 2
    )

    active[0] = replace(active[0], id=504, actual_minor=199_999)
    await app.dispatch_pending()
    for chat, previous_message in zip((OWNER, MARINA), messages, strict=True):
        message, text = alert_card(transport, chat, "accept", 504)
        assert message == previous_message
        assert "Переведено: 1 999,99 ₽ · разница −0,02 ₽" in text

    acknowledgement = await driver.callback(OWNER, messages[0], "ctrl:accept:504")
    assert ("answer", acknowledgement, "✓ Бюджет скорректирован") in transport.calls
    assert (OWNER, messages[0]) not in transport.messages
    assert (MARINA, messages[1]) not in transport.messages
    await driver.callback(MARINA, messages[1], "ctrl:accept:504")
    apply.assert_awaited_once_with(504, app.today())


async def test_missing_transfer_check_forces_sync_and_retracts_reminders(
    database, runtime, monkeypatch
):
    app, transport, driver = await shared_app(runtime)
    plan_id = await insert_plan(database, app.today())
    active = [
        ControllerAlert(
            id=502,
            kind="missing",
            plan_id=plan_id,
            tx_id=None,
            origin="Шлюз",
            destination="Карта",
            expected_minor=200_000,
            actual_minor=None,
            day=app.today(),
            can_settle=False,
        )
    ]
    monkeypatch.setattr(app.transfer_controller, "alerts", AsyncMock(side_effect=lambda _: active))
    sync = AsyncMock()
    monkeypatch.setattr(app, "sync", sync)

    async def verify(day):
        assert day == app.today()
        sync.assert_awaited_once_with(day)
        active.clear()

    monkeypatch.setattr(app.transfer_controller, "verify", verify)
    await app.dispatch_pending()
    first, message = alert_card(transport, OWNER, "check", 502)
    second, _ = alert_card(transport, MARINA, "check", 502)
    assert "⏳ Перевод по плану" in message and "пока не виден в Zenmoney" in message
    delete = transport.delete

    async def delete_if_recent(chat, message_id):
        if (chat, message_id) == (MARINA, second):
            raise MessageCannotDelete
        await delete(chat, message_id)

    monkeypatch.setattr(transport, "delete", delete_if_recent)
    reply = await driver.callback(OWNER, first, "ctrl:check:502")
    assert ("answer", reply, "✓ Сверка обновлена") in transport.calls
    assert (OWNER, first) not in transport.messages
    assert transport.messages[MARINA, second] == ("✓ Сверка завершена", ())


@pytest.mark.parametrize("can_settle", [False, True])
async def test_unexpected_transfer_has_shared_dismiss_or_settle(runtime, monkeypatch, can_settle):
    app, transport, driver = await shared_app(runtime)
    active = [
        ControllerAlert(
            id=503,
            kind="unexpected",
            plan_id=None,
            tx_id=None,
            origin="Фонды",
            destination="Карта",
            expected_minor=None,
            actual_minor=100_050,
            day=app.today(),
            can_settle=can_settle,
            pending_minor=100_000 if can_settle else 0,
        )
    ]
    monkeypatch.setattr(app.transfer_controller, "alerts", AsyncMock(side_effect=lambda _: active))

    async def finish(alert_id, day):
        assert (alert_id, day) == (503, app.today())
        active.clear()

    action = "settle" if can_settle else "dismiss"
    selected = AsyncMock(side_effect=finish)
    monkeypatch.setattr(app.transfer_controller, action, selected)
    await app.dispatch_pending()
    first, message = alert_card(transport, OWNER, action, 503)
    second, _ = alert_card(transport, MARINA, action, 503)
    assert "Перевод между счетами · 1 000,50 ₽" in message
    assert "Фонды → Карта · 4 дек" in message
    keyboard = transport.messages[OWNER, first][1]
    assert ("К возврату осталось 1 000 ₽" in message) == can_settle
    assert ("На бюджет этот перевод не влияет" in message) == (not can_settle)
    assert keyboard[-2][0].callback == "ctrl:hide:503"
    assert keyboard[-1][0].label == "Это не возмещение"
    if can_settle:
        assert keyboard[0][0].label == "✓ Зачесть 1 000 ₽ как возврат"
    assert any(b.callback == "ctrl:settle:503" for row in keyboard for b in row) == can_settle
    await driver.callback(OWNER, first, f"ctrl:{action}:503")
    assert (OWNER, first) not in transport.messages
    assert (MARINA, second) not in transport.messages
    selected.assert_awaited_once_with(503, app.today())


@pytest.mark.parametrize("error", [None, TimeoutError])
async def test_dashboard_balance_button_forces_sync(runtime, monkeypatch, error):
    app, transport, driver = await shared_app(runtime)
    app.mini_app_url = "https://waterfall.example/mini-app"
    original_sync = app.sync

    async def sync_after_ack(day):
        assert transport.calls[-1][0] == "answer"
        assert transport.calls[-1][-1] == "Синхронизирую с Zenmoney…"
        if error:
            raise error
        return await original_sync(day)

    sync = AsyncMock(side_effect=sync_after_ack)
    verify = AsyncMock()
    monkeypatch.setattr(app, "sync", sync)
    monkeypatch.setattr(app.transfer_controller, "verify", verify)
    pin = transport.pinned[OWNER]
    await app.refresh_dashboard(OWNER)
    _, keyboard = transport.messages[OWNER, pin]
    assert keyboard[0][0].web_app_url == app.mini_app_url
    assert keyboard[1][0].callback == "ctrl:sync"
    reply = await driver.callback(OWNER, pin, "ctrl:sync")
    assert ("answer", reply, "Синхронизирую с Zenmoney…") in transport.calls
    sync.assert_awaited_once_with(app.today())
    status = "Синхронизация недоступна. Попробуйте позже" if error else "✓ Сверка обновлена"
    assert not any(
        chat == OWNER and msg == status for (chat, _), (msg, _) in transport.messages.items()
    )
    if error:
        assert ("answer", reply, status) in transport.calls
        verify.assert_not_awaited()
    else:
        verify.assert_awaited_once_with(app.today())
