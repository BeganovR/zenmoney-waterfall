from dataclasses import replace

import pytest
import test_telegram_e2e
from test_telegram_e2e import OWNER, buttons, card, records, transaction

from app.infrastructure.db.models import raw_transactions
from app.interfaces.telegram.formatting import html_heading

pytestmark = pytest.mark.integration
runtime = test_telegram_e2e.runtime


async def test_queue_cycles_in_place_and_advances_without_a_second_open_card(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [
        transaction(f"queue-{index}", app.today(), index * 100, payee=f"Магазин {index}")
        for index in range(1, 4)
    ]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 1 ₽ (1 из 3)")
    async with database.transaction() as repo:
        duplicate_raw = await repo.get(raw_transactions, zenmoney_tx_id="queue-2")
    duplicate = await app.reviews.show(OWNER, duplicate_raw["id"], app.today())
    await app.dispatch_pending()
    assert (OWNER, duplicate) not in transport.messages

    def press(choices, label):
        return next(button.callback for button in buttons(choices) if button.label == label)

    await driver.callback(OWNER, message, press(keyboard, "Пропустить пока"))
    second, keyboard = card(transport, "Списание · 2 ₽ (2 из 3)")
    assert second == message
    await app.dispatch_pending()
    assert sum(text.startswith("Списание ·") for text, _ in transport.messages.values()) == 1
    acknowledged = await driver.callback(OWNER, second, press(keyboard, "Не учитывать"))
    assert ("answer", acknowledged, "✓ Не учитывается") in transport.calls
    third, keyboard = card(transport, "Списание · 3 ₽ (2 из 2)")
    assert third == message
    assert sum(text.startswith("Списание ·") for text, _ in transport.messages.values()) == 1
    await driver.callback(OWNER, third, press(keyboard, "Не учитывать"))
    last, keyboard = card(transport, "Списание · 1 ₽")
    assert last == message
    assert "Пропустить пока" not in {button.label for button in buttons(keyboard)}
    await driver.callback(OWNER, last, press(keyboard, "Не учитывать"))
    assert not any(text.startswith("Списание ·") for text, _ in transport.messages.values())
    assert not await app.reviews.review_cards(OWNER)
    rows = await records(database, raw_transactions)
    assert {row["review_status"] for row in rows} == {"ignored"}


async def test_dispatch_replaces_legacy_card_text_and_buttons_in_place(runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("legacy-card", app.today(), 54_321, payee="Погашение кредита")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 543,21 ₽")
    text = transport.messages[OWNER, message][0]
    active = await app.reviews.active_review(OWNER)
    metadata = {
        "kind": "review_card",
        "raw_tx_id": active["related_raw_tx_id"],
        "context": active["raw_payload"]["context"],
    }
    assert "Счёт:" in text
    heading, body = text.split("\n", 1)
    legacy_keyboard = tuple(
        tuple(
            replace(button, label="Транзит / не в бюджет")
            if button.label == "Не учитывать"
            else button
            for button in row
        )
        for row in keyboard
    )
    outdated_cards = (
        (html_heading(heading, body), legacy_keyboard),
        (html_heading(heading, body.split("\nСчёт:", 1)[0]), keyboard),
    )
    for content, outdated_keyboard in outdated_cards:
        await app.client.edit(OWNER, message, content, outdated_keyboard, **metadata)
        start = len(transport.calls)
        await app.dispatch_pending()
        assert transport.messages[OWNER, message] == (text, keyboard)
        assert ("edit", OWNER, message, text, keyboard) in transport.calls[start:]
        assert all(call[0] not in {"send", "delete"} for call in transport.calls[start:])
    start = len(transport.calls)
    await app.dispatch_pending()
    assert not any(call[0:3] == ("edit", OWNER, message) for call in transport.calls[start:])


async def test_queue_cleans_resolved_assistant_prompts_but_keeps_goal_draft(database, runtime):
    app, transport, gateway, driver = runtime
    gateway.items = [transaction("queue-assistant", app.today(), 1500, payee="Магазин")]
    await driver.message(OWNER, "/sync")
    await app.dispatch_pending()
    message, keyboard = card(transport, "Списание · 15 ₽")
    async with database.transaction() as repo:
        raw_id = (await repo.get(raw_transactions, zenmoney_tx_id="queue-assistant"))["id"]

    async def assistant_card(kind):
        return await app.client.send(
            OWNER,
            "Черновик помощника",
            kind="ai_reply",
            raw_tx_id=raw_id,
            context={"flow": "ai_answer", "drafts": [{"kind": kind}]},
        )

    classification = await assistant_card("classification")
    goal = await assistant_card("goal")
    await app.dispatch_pending()
    assert (OWNER, classification) in transport.messages
    choice = next(button.callback for button in buttons(keyboard) if button.label == "Не учитывать")
    await driver.callback(OWNER, message, choice)
    assert (OWNER, message) not in transport.messages
    assert (OWNER, classification) not in transport.messages
    assert (OWNER, goal) in transport.messages
