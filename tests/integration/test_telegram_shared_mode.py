import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import test_telegram_e2e
from test_telegram_e2e import MARINA, OWNER, buttons, records, transaction

from app.application.ledger_store import ensure_states
from app.infrastructure.db.models import (
    allocation_plans,
    audit_log,
    ledger_entries,
    raw_transactions,
    telegram_chats,
    telegram_messages,
)
from app.interfaces.telegram.transport import MessageCannotDelete

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime
OTHER = 40003


def chat_card(transport, chat, action):
    return next(
        (message_id, item.callback)
        for (chat_id, message_id), (_, keyboard) in transport.messages.items()
        if chat_id == chat
        for item in buttons(keyboard)
        if item.label == action
    )


async def test_shared_dashboard_and_late_review_callback_use_first_decision(database, runtime):
    app, transport, gateway, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    app.user_names = {OWNER: "Иван", MARINA: "Анна"}
    app.clock = lambda: datetime(2026, 12, 2, 12, tzinfo=UTC)
    driver.dispatcher = app.dispatcher()
    await driver.message(OWNER, "/start")
    await driver.message(MARINA, "/start")
    await driver.message(OTHER, "/start")
    pins = dict(transport.pinned)
    assert set(pins) == {OWNER, MARINA}
    assert len(set(pins.values())) == 2
    async with database.transaction() as repo:
        assert (await repo.get(telegram_chats, chat_id=MARINA))["display_name"] == "Анна"
        assert not await repo.get(telegram_chats, chat_id=OTHER)

    gateway.items = [
        transaction("shared-first", app.today(), 39_900, payee="Первая"),
        transaction("shared-second", app.today(), 45_000, payee="Вторая"),
    ]
    await app.sync(app.today())
    await app.dispatch_pending()
    raw = (await records(database, raw_transactions, zenmoney_tx_id="shared-first"))[0]
    for chat_id, pin in pins.items():
        assert "Разобрать операций в чате: 2" in transport.messages[chat_id, pin][0]
        card_id, choose = chat_card(transport, chat_id, "Выбрать категорию")
        await driver.callback(chat_id, card_id, choose)
    first_card, first_choice = chat_card(transport, MARINA, "Продукты")
    second_card, second_choice = chat_card(transport, OWNER, "Кафе")
    assert f":{raw['id']}:" in first_choice and f":{raw['id']}:" in second_choice
    queue_cards = {MARINA: first_card, OWNER: second_card}
    checkpoint = len(transport.calls)

    first_id, second_id = await asyncio.gather(
        driver.callback(MARINA, first_card, first_choice),
        driver.callback(OWNER, second_card, second_choice),
    )
    decisions = await records(database, audit_log, entity_id=str(raw["id"]), action="expense")
    assert len(decisions) == 1
    actor = decisions[0]["after_state"]["actor_user_id"]
    name, category, winner, loser = {
        MARINA: ("Анна", "Продукты", first_id, second_id),
        OWNER: ("Иван", "Кафе", second_id, first_id),
    }[actor]
    feedback = "Продукты" if actor == MARINA else "Кафе и рестораны"
    assert ("answer", winner, f"✓ {feedback}") in transport.calls
    assert any(
        call[:2] == ("answer", loser) and name in call[2] and category in call[2]
        for call in transport.calls
    )
    assert dict(transport.pinned) == pins
    for chat_id, pin in pins.items():
        assert "Разобрать операций в чате: 1" in transport.messages[chat_id, pin][0]
        next_card, _ = chat_card(transport, chat_id, "Выбрать категорию")
        assert next_card == queue_cards[chat_id]
        assert "Вторая" in transport.messages[chat_id, next_card][0]
    assert all(call[0] not in {"delete", "send"} for call in transport.calls[checkpoint:])
    journal = await records(database, ledger_entries, raw_tx_id=raw["id"])
    assert len(journal) == 1 and journal[0]["entry_type"] == "expense"
    await driver.message(OWNER, "/last")
    assert any(
        f"{category} · {name}" in text
        for (chat, _), (text, _) in transport.messages.items()
        if chat == OWNER
    )
    message_id, ignore = chat_card(transport, OWNER, "Не учитывать")
    await driver.callback(OWNER, message_id, ignore)
    for chat_id, message_id in queue_cards.items():
        assert (chat_id, message_id) not in transport.messages


async def test_clean_keeps_pin_and_active_review(database, runtime):
    app, transport, gateway, driver = runtime
    await driver.message(OWNER, "/start")
    pin = transport.pinned[OWNER]
    gateway.items = [transaction("please-keep", app.today(), 1000, payee="Оставить")]
    await app.sync(app.today())
    await app.dispatch_pending()
    active, _ = chat_card(transport, OWNER, "Выбрать категорию")
    raw = (await records(database, raw_transactions, zenmoney_tx_id="please-keep"))[0]
    legacy_duplicate = await app.client.send(
        OWNER, "Старый дубль", kind="review_card", raw_tx_id=raw["id"], context={"flow": "review"}
    )
    completed = await app.client.send(
        OWNER, "✓ Закрыт месяц 2026-11", context={"flow": "month_closed"}
    )
    legacy_closed = await app.client.send(OWNER, "✓ Закрыт месяц 2026-10")
    legacy_review = await app.client.send(OWNER, "✓ Разобрано · #12")
    await driver.message(OWNER, "/help")
    await driver.message(OWNER, "/clean")
    assert transport.pinned[OWNER] == pin
    assert (OWNER, active) in transport.messages
    assert (OWNER, legacy_duplicate) not in transport.messages
    assert (OWNER, completed) not in transport.messages
    assert (OWNER, legacy_closed) not in transport.messages
    assert (OWNER, legacy_review) not in transport.messages
    events = await records(database, telegram_messages, telegram_message_id=legacy_closed)
    assert [event["raw_payload"]["delivery"] for event in events] == ["confirmed", "removed"]
    assert not any(text.startswith("Справка") for text, _ in transport.messages.values())


async def test_clean_records_old_message_and_does_not_retry(database, runtime, monkeypatch):
    app, transport, _, driver = runtime
    stale = await app.client.send(OWNER, "✓ Разобрано · #12")
    fresh = await app.client.send(OWNER, "✓ Разобрано · #13")
    delete = transport.delete
    refused = []

    async def delete_message(chat, message_id):
        if message_id == stale:
            refused.append(message_id)
            raise MessageCannotDelete
        await delete(chat, message_id)

    monkeypatch.setattr(transport, "delete", delete_message)
    await driver.message(OWNER, "/clean")
    assert (OWNER, stale) in transport.messages
    assert (OWNER, fresh) not in transport.messages
    assert any("старше 48 часов" in body for body, _ in transport.messages.values())
    assert (await records(database, telegram_messages, telegram_message_id=stale))[-1][
        "raw_payload"
    ]["delete_refused"]
    await driver.message(OWNER, "/clean")
    assert refused == [stale]


async def test_apply_plan_removes_both_cards_and_refreshes_both_pins(database, runtime):
    app, transport, gateway, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    driver.dispatcher = app.dispatcher()
    await driver.message(OWNER, "/start")
    await driver.message(MARINA, "/start")
    assert set(transport.pinned) == {OWNER, MARINA}
    gateway.items = [transaction("shared-income", app.today(), 5_000_000, incoming=True)]
    await app.sync(app.today())
    await app.dispatch_pending()
    income_card, select_income = chat_card(transport, OWNER, "Доход → Водопад")
    await driver.callback(OWNER, income_card, select_income)
    income_card, confirm_income = chat_card(transport, OWNER, "Другой доход")
    await driver.callback(OWNER, income_card, confirm_income)
    await app.dispatch_pending()
    owner_plan, apply = chat_card(transport, OWNER, "✓ Перевёл и применил")
    other_plan, _ = chat_card(transport, MARINA, "✓ Перевёл и применил")
    pins = dict(transport.pinned)
    checkpoint = len(transport.calls)

    await driver.callback(OWNER, owner_plan, apply)

    assert (OWNER, owner_plan) not in transport.messages
    assert (MARINA, other_plan) not in transport.messages
    assert (await records(database, allocation_plans))[0]["status"] == "applied"
    assert len(await records(database, audit_log, action="apply_plan")) == 1
    assert transport.pinned == pins
    for chat, pin in pins.items():
        assert any(call[:3] == ("edit", chat, pin) for call in transport.calls[checkpoint:])
    assert transport.messages[OWNER, pins[OWNER]] == transport.messages[MARINA, pins[MARINA]]


async def test_month_close_removes_and_records_both_cards(database, runtime):
    app, transport, _, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    app.clock = lambda: datetime(2026, 12, 2, 12, tzinfo=UTC)
    driver.dispatcher = app.dispatcher()
    async with database.transaction() as repo:
        await ensure_states(repo, ("2026-11",))
    await driver.message(OWNER, "/close_month")
    await driver.message(MARINA, "/close_month")
    primary, confirm = chat_card(transport, OWNER, "✓ Закрыть месяц")
    secondary, _ = chat_card(transport, MARINA, "✓ Закрыть месяц")
    await driver.callback(OWNER, primary, confirm)
    for chat_id, message_id in ((OWNER, primary), (MARINA, secondary)):
        assert (chat_id, message_id) not in transport.messages
        rows = await records(database, telegram_messages, telegram_message_id=message_id)
        assert rows[-1]["raw_payload"] == {
            "delivery": "removed",
            "removed": True,
            "context": {"flow": "month_closed", "month": "2026-11"},
        }
    await driver.message(OWNER, "/clean")
    assert len(await records(database, audit_log, action="close_month")) == 1


async def test_slow_answer_keeps_other_chat_responsive(runtime, monkeypatch):
    app, transport, _, driver = runtime
    app.background_answers = True
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    driver.dispatcher = app.dispatcher()
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app.assistant, "answer", slow)
    try:
        async with asyncio.timeout(10):
            await driver.message(OWNER, "Сколько осталось до зарплаты?")
            await started.wait()
            await driver.message(MARINA, "/start")
            assert MARINA in transport.pinned
            assert OWNER in app.answers
    finally:
        await app.stop_enrichment()
    assert not app.answers


async def test_old_queue_rotates_before_telegram_delete_deadline(database, runtime):
    app, transport, gateway, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    driver.dispatcher = app.dispatcher()
    for chat in (OWNER, MARINA):
        await driver.message(chat, "/start")
    gateway.items = [transaction("purchase", app.today(), 750000, payee="Здоровье")]
    await app.sync(app.today())
    await app.dispatch_pending()
    pins = dict(transport.pinned)
    for chat in pins:
        row = await app.reviews.active_review(chat)
        message = row["telegram_message_id"]
        async with database.transaction() as repo:
            await repo.update(
                telegram_messages,
                telegram_messages.c.chat_id == chat,
                telegram_messages.c.telegram_message_id == message,
                created_at=datetime.now(UTC) - timedelta(hours=41),
            )
        await app.client.edit(
            chat,
            message,
            "Изменено только что",
            kind="review_card",
            raw_tx_id=row["related_raw_tx_id"],
            context={"flow": "review", "queue": True},
        )
        await app.reviews.refresh_queue(chat, app.today())
        assert (chat, message) not in transport.messages
        assert (await app.reviews.active_review(chat))["telegram_message_id"] != message
    await app.dispatch_pending()
    current, ignore = chat_card(transport, OWNER, "Не учитывать")
    await driver.callback(OWNER, current, ignore)
    assert transport.pinned == pins
    assert len(transport.silent_messages) == 2
    for chat in pins:
        assert not await app.reviews.review_cards(chat)
    assert not any("✓ Разобрано" in body for body, _ in transport.messages.values())


async def test_due_bill_is_personal_once_and_ack_only_removes_message(runtime):
    app, transport, _, driver = runtime
    app.reminder_user_id = OWNER
    app.clock = lambda: datetime(2026, 12, 1, 5, 59, tzinfo=UTC)
    await driver.message(OWNER, "/start")
    await app._bill_reminder(OWNER)
    app.clock = lambda: datetime(2026, 12, 1, 6, tzinfo=UTC)
    await app._bill_reminder(MARINA)
    assert not any("срок оплаты" in text for text, _ in transport.messages.values())
    await app.dispatch_pending()
    mid, ack = chat_card(transport, OWNER, "Понятно")
    assert "Подписки" in transport.messages[OWNER, mid][0]
    assert "700" in transport.messages[OWNER, mid][0]
    before = await app.budget_read.timeline()
    await driver.callback(OWNER, mid, ack)
    assert (OWNER, mid) not in transport.messages
    app.next_bill_check = None
    await app.dispatch_pending()
    assert not any("срок оплаты" in text for text, _ in transport.messages.values())
    assert (await app.budget_read.timeline())["windows"] == before["windows"]
