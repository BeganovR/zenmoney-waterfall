import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import test_telegram_e2e
from test_telegram_e2e import MARINA, OWNER, buttons, card, records, transaction

from app.application.llm_ports import Completion, ToolCall
from app.infrastructure.db.models import (
    audit_log,
    envelopes,
    ledger_entries,
    one_off_goals,
    raw_transactions,
)
from app.interfaces.telegram.transport import MessageCannotDelete
from tests.budget_fixtures import DAILY, SHARED

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


def action(keyboard, label):
    return next(button.callback for button in buttons(keyboard) if button.label == label)


def assert_compact_keyboard(keyboard):
    assert all(1 <= len(row) <= 2 for row in keyboard)
    assert all(sum(len(button.label) for button in row) <= 28 for row in keyboard if len(row) == 2)


async def test_choose_goal_and_refund_from_telegram_without_open_cards_left(database, runtime):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 8, 9, tzinfo=UTC)
    (goal,) = await records(database, one_off_goals, slug="sample_gifts")
    await driver.message(OWNER, "/start")
    pin = transport.pinned[OWNER]
    gateway.items = [transaction("gift", app.today(), 600_000, payee="Магазин подарков")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    purchase, keyboard = card(transport, "Списание · 6 000 ₽")
    assert f"Счёт: Счёт {DAILY[-8:]}" in transport.messages[OWNER, purchase][0]
    assert_compact_keyboard(keyboard)
    assert [button.label for button in keyboard[-1]] == ["Разделить сумму", "Не учитывать"]
    await driver.callback(OWNER, purchase, action(keyboard, "Разделить сумму"))
    split, split_buttons = card(transport, "Как разделить сумму?")
    assert split == purchase
    await driver.callback(OWNER, split, action(split_buttons, "← Назад"))
    _, keyboard = card(transport, "Списание · 6 000 ₽")
    await driver.callback(OWNER, purchase, action(keyboard, "Выбрать категорию"))
    picker, choices = card(transport, "Выберите категорию")
    assert picker == purchase
    labels = [button.label for button in buttons(choices)]
    mandatory = await records(database, envelopes, layer="mandatory", is_active=True)
    mandatory_button = f"Обязательные · счета ({len(mandatory)})"
    assert "Повседневные · карта" in transport.messages[OWNER, picker][0]
    assert "Разовые цели" in transport.messages[OWNER, picker][0]
    assert labels == [
        "Продукты",
        "Кафе",
        "Обеды",
        "Для дома",
        "Досуг",
        "Такси/карш.",
        "Цель: Подарки друзьям",
        "Фонды · копилки (5)",
        mandatory_button,
        "← Назад",
    ]
    assert_compact_keyboard(choices)
    assert [len(row) for row in choices] == [2, 2, 2, 1, 1, 1, 1]
    assert "6 000 ₽ · Магазин подарков · сегодня" in transport.messages[OWNER, picker][0]
    await driver.callback(OWNER, picker, action(choices, "Фонды · копилки (5)"))
    funds, options = card(transport, "Фонды")
    assert funds == purchase
    assert "6 000 ₽ · Магазин подарков · сегодня" in transport.messages[OWNER, funds][0]
    assert_compact_keyboard(options)
    assert [button.label for button in buttons(options)] == [
        "Аптека",
        "Одежда и уход",
        "Подарки/цветы",
        "Техника и дом",
        "Отпуск/поездки",
        "← Назад",
    ]
    await driver.callback(OWNER, funds, action(options, "← Назад"))
    picker, choices = card(transport, "Выберите категорию")
    await driver.callback(OWNER, picker, action(choices, mandatory_button))
    bills, options = card(transport, "Обязательные · счета")
    assert bills == purchase
    assert "6 000 ₽ · Магазин подарков · сегодня" in transport.messages[OWNER, bills][0]
    assert_compact_keyboard(options)
    assert "Подписки" in [button.label for button in buttons(options)]
    assert {int(button.callback.rsplit(":", 1)[-1]) for button in buttons(options)[:-1]} == {
        item["id"] for item in mandatory
    }
    await driver.callback(OWNER, bills, action(options, "← Назад"))
    picker, choices = card(transport, "Выберите категорию")
    await driver.callback(OWNER, picker, action(choices, "Цель: Подарки друзьям"))
    assert all((OWNER, message) not in transport.messages for message in (purchase, split, picker))
    raw = (await records(database, raw_transactions, zenmoney_tx_id="gift"))[0]
    entries = await records(database, ledger_entries, raw_tx_id=raw["id"])
    assert {(entry["entry_type"], entry["amount_minor"]) for entry in entries} == {
        ("expense", 600_000),
        ("reimbursement_accrued", 600_000),
    }
    assert all(
        entry["one_off_goal_id"] == goal["id"] and entry["envelope_id"] is None for entry in entries
    )

    gateway.items.append(transaction("gift-refund", app.today(), 100_000, incoming=True))
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    refund, keyboard = card(transport, "Поступление · +1 000 ₽")
    assert f"Счёт: Счёт {SHARED[-8:]}" in transport.messages[OWNER, refund][0]
    assert [button.label for button in keyboard[-1]] == ["Не учитывать"]
    await driver.callback(OWNER, refund, action(keyboard, "Возврат товара"))
    picker, choices = card(transport, "Категория возврата")
    assert picker == refund
    assert_compact_keyboard(choices)
    await driver.callback(OWNER, picker, action(choices, "Цель: Подарки друзьям"))
    raw = (await records(database, raw_transactions, zenmoney_tx_id="gift-refund"))[0]
    (entry,) = await records(database, ledger_entries, raw_tx_id=raw["id"])
    assert (entry["entry_type"], entry["amount_minor"], entry["one_off_goal_id"]) == (
        "refund",
        -100_000,
        goal["id"],
    )
    assert all((OWNER, message) not in transport.messages for message in (refund, picker))
    await driver.message(OWNER, "/last")
    assert any("Цель: Подарки друзьям" in body for body, _ in transport.messages.values())
    await driver.message(OWNER, "/start")
    assert transport.pinned[OWNER] == pin
    assert sum(call[0] == "pin" for call in transport.calls) == 1


async def test_incoming_card_can_refund_funded_goal_without_assistant(database, runtime):
    app, transport, gateway, driver = runtime
    app.clock = lambda: datetime(2026, 12, 8, 9, tzinfo=UTC)
    (goal,) = await records(database, one_off_goals, slug="sample_gifts")
    async with database.transaction() as repo:
        await repo.update(one_off_goals, one_off_goals.c.id == goal["id"], status="funded")
        await repo.insert(
            one_off_goals,
            slug="old_gift",
            name="Закрытый подарок",
            target_month="2026-12",
            target_amount_minor=100_000,
            status="completed",
        )
    await driver.message(OWNER, "/start")
    pin = transport.pinned[OWNER]
    gateway.items = [
        replace(
            transaction("contribution", app.today(), 325_000, incoming=True),
            income_account_id=DAILY,
        )
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()

    async def unexpected_llm(*args, **kwargs):
        pytest.fail("Возврат в цель с карточки должен работать без помощника")

    app.assistant.llm.complete = unexpected_llm
    message, keyboard = card(transport, "Поступление · +3 250 ₽")
    await driver.callback(OWNER, message, action(keyboard, "🎯 В цель"))
    picker, options = card(transport, "В какую цель записать поступление?")
    assert picker == message
    assert [button.label for button in buttons(options)] == [
        "Цель: Подарки друзьям",
        "← Назад",
    ]
    await driver.callback(OWNER, picker, action(options, "← Назад"))
    message, keyboard = card(transport, "Поступление · +3 250 ₽")
    await driver.callback(OWNER, message, action(keyboard, "🎯 В цель"))
    picker, options = card(transport, "В какую цель записать поступление?")
    callback = await driver.callback(OWNER, picker, action(options, "Цель: Подарки друзьям"))

    (raw,) = await records(database, raw_transactions, zenmoney_tx_id="contribution")
    assert raw["review_status"] == "confirmed"
    (decision,) = await records(
        database,
        audit_log,
        entity_type="raw_transaction",
        entity_id=str(raw["id"]),
        action="refund",
    )
    assert decision["after_state"]["goal_parts"] == {str(goal["id"]): 325_000}
    entries = await records(database, ledger_entries, raw_tx_id=raw["id"])
    assert {
        (
            entry["projection_entry_type"] or entry["entry_type"],
            entry["amount_minor"],
            entry["one_off_goal_id"],
        )
        for entry in entries
    } == {
        ("refund", -325_000, goal["id"]),
        ("reimbursement_accrued", -325_000, goal["id"]),
    }
    (toast,) = [call[-1] for call in transport.calls if call[:2] == ("answer", callback)]
    assert "Подарки друзьям" in toast
    assert "вернуть 3 250 ₽ на Шлюз" in toast
    assert (OWNER, picker) not in transport.messages
    assert "Ещё 3 250 ₽ для Шлюза/целей" in transport.messages[OWNER, pin][0]


@pytest.mark.parametrize("incoming", [False, True])
async def test_ai_reply_can_draft_goal_classification_and_cleans_cards(database, runtime, incoming):
    app, transport, gateway, driver = runtime
    app.allowed_user_ids = frozenset({OWNER, MARINA})
    driver.dispatcher = app.dispatcher()
    app.clock = lambda: datetime(2026, 12, 8, 9, tzinfo=UTC)
    (goal,) = await records(database, one_off_goals, slug="sample_gifts")
    amount = 325_000 if incoming else 600_000
    gateway.items = [
        transaction("gift-assistant", app.today(), amount, incoming=incoming, payee="Подарки")
    ]
    if incoming:
        gateway.items[0] = replace(gateway.items[0], income_account_id=DAILY)
    await driver.message(MARINA, "/start")
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    prefix = "Поступление · +3 250 ₽" if incoming else "Списание · 6 000 ₽"
    partner_card = next(
        message_id
        for (chat, message_id), (text, _) in transport.messages.items()
        if chat == MARINA and text.startswith(prefix)
    )
    purchase, keyboard = card(transport, prefix)
    if incoming:
        chooser = purchase
        request = "Запиши в цель Подарки друзьям"
    else:
        await driver.callback(OWNER, purchase, action(keyboard, "Выбрать категорию"))
        chooser, _ = card(transport, "Выберите категорию")
        request = "Отнеси покупку к цели на подарки друзьям"
    (raw,) = await records(database, raw_transactions, zenmoney_tx_id="gift-assistant")
    app.assistant.llm.completions.extend(
        (
            Completion(
                calls=(
                    ToolCall(
                        "goal-spend",
                        "propose_tx_classification",
                        json.dumps(
                            {
                                "raw_tx_id": raw["id"],
                                "one_off_goal_slug": "sample_gifts",
                                "envelope_slug": None,
                                "split_items": None,
                            }
                        ),
                    ),
                )
            ),
            Completion("Проверьте назначение"),
        )
    )
    await driver.message(OWNER, request, reply=chooser)
    draft, keyboard = card(transport, "Проверьте назначение")
    caption = "3 250 ₽" if incoming else "6 000 ₽"
    assert f"Цель: Подарки друзьям · {caption}" in transport.messages[OWNER, draft][0]
    assert not await records(database, ledger_entries, raw_tx_id=raw["id"])
    await driver.callback(OWNER, draft, action(keyboard, "✓ Подтвердить категорию"))
    assert all((OWNER, message) not in transport.messages for message in (purchase, chooser, draft))
    assert (MARINA, partner_card) not in transport.messages
    entries = await records(
        database, ledger_entries, raw_tx_id=raw["id"], one_off_goal_id=goal["id"]
    )
    assert len(entries) == 2
    assert any(
        entry["entry_type"] == ("refund" if incoming else "expense")
        and entry["amount_minor"] == (-amount if incoming else amount)
        for entry in entries
    )


async def test_old_review_card_is_collapsed_if_telegram_disallows_deleting(runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("old-review", app.today(), 500_000)]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 5 000 ₽")

    async def refuse_delete(chat, target):
        assert (chat, target) == (OWNER, message)
        raise MessageCannotDelete

    transport.delete = refuse_delete
    await driver.callback(OWNER, message, action(keyboard, "Не учитывать"))
    body, keyboard = transport.messages[OWNER, message]
    assert "Удалите её вручную" in body and "Разобрано" not in body
    assert not keyboard


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Кафе", {"cafes": 150_000}),
        ("Такси", {"taxi_carshare": 150_000}),
        ("Каршеринг", {"taxi_carshare": 150_000}),
        ("Такси/каршеринг", {"taxi_carshare": 150_000}),
        ("такси + каршеринг", {"taxi_carshare": 150_000}),
        (
            "Кафе = 500\nТакси = 600\nПродукты = 400",
            {"cafes": 50_000, "taxi_carshare": 60_000, "groceries": 40_000},
        ),
        (
            "Кафе = 500\nТакси/каршеринг = 1000",
            {"cafes": 50_000, "taxi_carshare": 100_000},
        ),
    ],
)
async def test_reply_classifies_dashboard_aliases_without_llm(database, runtime, reply, expected):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("alias-review", app.today(), 150_000)]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    purchase, keyboard = card(transport, "Списание · 1 500 ₽")

    async def unexpected_llm(*args, **kwargs):
        pytest.fail("Известное короткое имя должно обрабатываться локально")

    app.assistant.llm.complete = unexpected_llm
    if len(expected) > 1:
        await driver.callback(OWNER, purchase, action(keyboard, "Разделить сумму"))
        source, _ = card(transport, "Как разделить сумму?")
    else:
        source = purchase
    await driver.message(OWNER, reply, reply=source)
    raw = (await records(database, raw_transactions, zenmoney_tx_id="alias-review"))[0]
    entries = await records(database, ledger_entries, raw_tx_id=raw["id"], entry_type="expense")
    slugs = {item["id"]: item["slug"] for item in await records(database, envelopes)}
    assert {slugs[entry["envelope_id"]]: entry["amount_minor"] for entry in entries} == expected
    assert all((OWNER, message) not in transport.messages for message in (purchase, source))
